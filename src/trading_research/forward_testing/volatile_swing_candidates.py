"""volatile_swing daily candidates, stage 3 (docs/volatile-swing-plan.md Step 6A.2, amendment A1).

Evaluates exactly one closed session for the volatile-stock swing strategy, persists every evaluation (any
status) to the append-only `strategy_signals` table and returns the universe summary and the ranked ELIGIBLE
signals. Read-only: no broker, runtime, scheduler or model module is imported or touched, and no order or
intent is created. Research output only; not financial advice.

It reuses, not copies, the backtest's pieces: the operator's asset export picks the candidate symbols
(`candidate_symbols`), `screen_universe` screens the session exactly as the backtest does, and
`replay_universe` (the one place the backtest drives the scanner) evaluates the screened symbols, so the
signals for a session equal the backtest's signals for it. `order_candidates` ranks the ELIGIBLE ones.

Data: one snapshot pair per session, via `acquire_snapshot` with the SIP feed: the split-adjusted snapshot
drives history, ATR and signals, and its unadjusted companion (`<name>.raw.json` beside it) is the only
basis of the screen's $10 close and dollar-volume rules, as in the backtest. The split adjustment applies
every split known at fetch time, which can postdate the session. History runs
`SNAPSHOT_HISTORY_SESSIONS` sessions back (the universe screen's 220-session minimum plus the 60-bar
ATR window) before the generic warm-up. Each snapshot file is written once; a rerun with the same path reads
both and touches no credential or network. A first fetch makes one request per candidate symbol, about 0.35 s
apart (thousands of symbols: tens of minutes), and nothing is written until it finishes.

A session is recorded once per scanner configuration. A rerun must reproduce exactly the evaluations already
stored (it then adds nothing); any difference in the evaluated symbols, their signals or the inputs they read
raises `StrategySignalConflictError` and writes nothing. The records bind the snapshot hash, the screening
profile hash and an input hash over the bars and earnings dates each evaluation read.

The gate: the strategy's controls (`StrategyConfig.research_controls`) must be at `STAGE_3` or later and in
mode `shadow` or `paper`. Only the operator moves either, by a reviewed edit of `config/strategies.yaml`.
"""
from __future__ import annotations

from collections import Counter
from collections.abc import Mapping
from datetime import date, datetime, timezone
from pathlib import Path

from ..analysis.screener import load_screening_config
from ..backtesting.alpaca_history import (
    DEFAULT_WARMUP_SESSIONS,
    AlpacaHistoricalDataProvider,
    warmup_start,
)
from ..backtesting.models import BacktestError
from ..backtesting.screening_profile import profile_hash
from ..backtesting.signal_replay import ReplayEvaluation
from ..backtesting.strategy_backtest_runner import DATA_SOURCES, acquire_snapshot
from ..backtesting.volatile_swing_report import (
    PRICE_BASIS_ADJUSTMENT,
    load_bars,
    price_basis_snapshot_path,
    replay_universe,
)
from ..backtesting.volatile_swing_step7 import BENCHMARK, candidate_symbols, early_end_exempt_symbols
from ..backtesting.volatile_universe import ATR_WINDOW_BARS, load_asset_meta, screen_universe
from ..evaluation.market_calendar import regular_session_close
from ..hashing import hash_config
from ..storage.strategy_signals_repositories import (
    StrategySignalConflictError,
    insert_strategy_signal,
    list_strategy_signals,
)
from ..storage.transactions import transaction
from ..strategies.config import ACTIVATION_STAGES, load_strategy_config
from ..strategies.contracts import (
    StrategySignal,
    derive_strategy_evaluation_id,
    derive_strategy_signal_content_id,
)
from ..strategies.controls import STRATEGY_MODE_PAPER, STRATEGY_MODE_SHADOW
from ..strategies.earnings_dates import load_earnings_dates, load_upcoming_report_dates, merge_report_dates
from ..strategies.earnings_surprise import EarningsSurpriseError
from ..strategies.volatile_swing import STRATEGY_ID, earnings_window_evidence, order_candidates
from .candidates import MINIMUM_ACTIVATION_STAGE, build_signal_record, evaluation_input_hash

CANDIDATE_MODES = (STRATEGY_MODE_SHADOW, STRATEGY_MODE_PAPER)
# The paper book for this strategy has its own database, so these signals never reach the generic
# candidate/shadow/paper-cycle commands that read the research database.
DEFAULT_DB_PATH = Path(__file__).resolve().parents[3] / "data" / "volatile-swing-paper.sqlite3"
UNIVERSE_MIN_HISTORY_SESSIONS = 220  # the universe screen's `min_history` default (plan 4.1 rule 4)
# Sessions the snapshot must hold before `as_of`: the screen's minimum history plus the ATR window.
SNAPSHOT_HISTORY_SESSIONS = UNIVERSE_MIN_HISTORY_SESSIONS + ATR_WINDOW_BARS

BASE_CAVEATS = (
    "Research output only; not financial advice. No order or order intent is created or submitted.",
    "Unvalidated strategy: Step 6 is built without the out-of-sample gate under plan amendment A1 "
    "(Alpaca paper only). In sample, setup A lost money and setup B never reached 100 trades "
    "(docs/volatile-swing-plan.md section 5.1).",
    "Signals are ranked, not capped: the paper book's open-slot, sizing and cash limits decide which are taken.",
)


def _snapshot_start(as_of: date) -> date:
    """`start` for `acquire_snapshot`: its own warm-up then supplies the rest of the history."""
    return warmup_start(as_of, SNAPSHOT_HISTORY_SESSIONS - DEFAULT_WARMUP_SESSIONS)


def _require_gate(config) -> str:
    """Raise unless volatile_swing may produce candidates; returns its mode."""
    controls = config.research_controls_for(STRATEGY_ID)
    for label, stage in (("activation_stage", config.activation_stage), (f"{STRATEGY_ID} stage", controls.activation_stage)):
        if ACTIVATION_STAGES.index(stage) < ACTIVATION_STAGES.index(MINIMUM_ACTIVATION_STAGE):
            raise BacktestError(
                f"{label} is {stage}; volatile_swing candidates need {MINIMUM_ACTIVATION_STAGE} or later. "
                "Only the operator moves the stage, by a reviewed change to config/strategies.yaml."
            )
    if controls.mode not in CANDIDATE_MODES:
        raise BacktestError(
            f"strategy_controls.{STRATEGY_ID}.mode is {controls.mode}; candidates need shadow or paper. "
            "Only the operator changes the mode, by a reviewed change to config/strategies.yaml."
        )
    return controls.mode


def _setup_of(signal: StrategySignal) -> str | None:
    return next((code[6:] for code in signal.reason_codes if code.startswith("setup:")), None)


def _signal_exit_of(signal: StrategySignal) -> str | None:
    return next((code[12:] for code in signal.reason_codes if code.startswith("signal_exit:")), None)


def _ranked_entry(rank: int, signal: StrategySignal) -> dict:
    exit_level = signal.factor_values.get("exit_level")
    return {
        "rank": rank, "symbol": signal.symbol, "setup": _setup_of(signal),
        "strategy_evaluation_id": derive_strategy_evaluation_id(signal),
        "signal_content_id": derive_strategy_signal_content_id(signal),
        "signal_strength": signal.signal_strength,
        "entry_reference": str(signal.entry_reference), "limit_reference": str(signal.limit_reference),
        "initial_stop_reference": str(signal.initial_stop_reference),
        "expected_holding_period": signal.expected_holding_period,
        "signal_exit": _signal_exit_of(signal), "exit_level": exit_level,
        "reason_codes": list(signal.reason_codes), "factors": dict(sorted(signal.factor_values.items())),
    }


def run_volatile_swing_candidates(
    *, as_of: date, snapshot_path: Path | str | None, assets_csv: Path | str, earnings_csv: Path | str, conn,
    data_source: str = "alpaca", strategy_config_path: Path | str | None = None,
    screening_config_path: Path | str | None = None, env: Mapping[str, str] | None = None,
    now: datetime | None = None, feed: str = "sip", upcoming_earnings_csv: Path | str | None = None,
) -> dict:
    """`upcoming_earnings_csv` is the operator's calendar of scheduled report dates
    (`earnings_dates.load_upcoming_report_dates`). The earnings guard needs a report after the holding
    window, which filed history alone can never show for the current session: without the calendar every
    otherwise eligible signal is blocked with `earnings_not_covered` (fail closed)."""
    if data_source not in DATA_SOURCES:
        raise BacktestError(f"unknown data source {data_source!r}; expected one of {DATA_SOURCES}")
    config = load_strategy_config(strategy_config_path)
    mode = _require_gate(config)
    settings = config.volatile_swing
    if settings is None:
        raise BacktestError("strategy config has no volatile_swing section")
    if not settings.enabled:
        raise BacktestError("strategy 'volatile_swing' is disabled in the strategy configuration")
    screening_config = load_screening_config(screening_config_path)
    clock = now or datetime.now(timezone.utc)
    try:
        session_close = regular_session_close(as_of)
    except Exception as exc:
        raise BacktestError(f"{as_of} is not a trading session: {exc}") from exc
    if session_close > clock:
        raise BacktestError(f"session {as_of} has not closed yet (closes {session_close.isoformat()})")

    # Local inputs first, so a bad file fails before any fetch.
    asset_meta = load_asset_meta(assets_csv)
    earnings, covered = load_earnings_dates(earnings_csv)
    upcoming: dict[str, tuple[date, ...]] = {}
    if upcoming_earnings_csv is not None:
        try:
            upcoming = load_upcoming_report_dates(upcoming_earnings_csv, as_of=as_of, decided_at=clock)
        except EarningsSurpriseError as exc:
            raise BacktestError(f"upcoming-earnings calendar refused: {exc}") from exc
        # Coverage still needs filed history before the session: `covered` stays the filed CSV's set.
        earnings = merge_report_dates(earnings, upcoming)
    names = candidate_symbols(asset_meta)
    if not names:
        raise BacktestError(f"no common-stock candidates in the asset export {assets_csv}")

    snapshot_args: dict = dict(
        data_source=data_source, symbols=tuple(sorted({*names, BENCHMARK})), start=_snapshot_start(as_of),
        end=as_of, env=env, now=clock, delisted=early_end_exempt_symbols(asset_meta), feed=feed,
    )
    snapshot = acquire_snapshot(snapshot_path=snapshot_path, adjustment="split", **snapshot_args)
    # The split adjustment applies every split known when the data is fetched, which can be after `as_of`;
    # the universe screen's price and dollar-volume rules therefore read the unadjusted companion, exactly as
    # the backtest does (`volatile_universe` "Price basis").
    price_snapshot = acquire_snapshot(
        snapshot_path=price_basis_snapshot_path(snapshot_path), adjustment=PRICE_BASIS_ADJUSTMENT, **snapshot_args,
    )
    provider = AlpacaHistoricalDataProvider(snapshot)
    # A fixed lookback, so the result does not depend on how much history the snapshot file holds.
    lookback_start = warmup_start(_snapshot_start(as_of))
    bars = load_bars(provider, {*names, BENCHMARK}, start=lookback_start, end=as_of)
    if BENCHMARK not in bars:
        raise BacktestError(f"no bars for benchmark {BENCHMARK}")
    stock_bars = {symbol: found for symbol, found in bars.items() if symbol != BENCHMARK}
    price_bars = load_bars(AlpacaHistoricalDataProvider(price_snapshot), names, start=lookback_start, end=as_of)
    screened = screen_universe([as_of], stock_bars, asset_meta, price_bars_by_symbol=price_bars)
    universe_today = screened[as_of]

    evaluations: list[ReplayEvaluation] = []
    _, replay = replay_universe(
        settings, as_of, as_of, universe=screened, earnings=earnings, covered=covered, provider=provider,
        benchmark=BENCHMARK, screening_config=screening_config, on_evaluation=evaluations.append,
    )

    profile = profile_hash(screening_config)
    records = []
    if replay is not None:
        relative_strength_hash = hash_config(replay.relative_strength_definition)
        for evaluation in evaluations:
            symbol = evaluation.signal.symbol
            input_hash = hash_config({
                "bars": evaluation_input_hash(provider, symbol=symbol, benchmark=BENCHMARK, session=evaluation.session),
                "earnings_covered": symbol in covered,
                "earnings": earnings_window_evidence(evaluation.session, earnings.get(symbol, ()), settings.maximum_holding_days),
            })
            records.append(build_signal_record(
                evaluation, data_provider=snapshot.provider, snapshot_hash=snapshot.content_hash,
                screening_profile_hash=profile, relative_strength_hash=relative_strength_hash, input_hash=input_hash,
            ))

    recorded_at = clock.isoformat()
    added = 0
    with transaction(conn):
        configuration_hash = replay.configuration_hash if replay is not None else None
        stored = {
            row["record_hash"] for row in list_strategy_signals(conn, strategy_id=STRATEGY_ID, session_date=as_of.isoformat())
            if configuration_hash is None or row["configuration_hash"] == configuration_hash
        }
        if stored and stored != {record.record_hash for record in records}:
            raise StrategySignalConflictError(
                f"{STRATEGY_ID} session {as_of} is already recorded with different evaluations; a session is "
                "recorded once per configuration, so rerun it with the same snapshot and inputs"
            )
        for record in records:
            added += insert_strategy_signal(conn, record, recorded_at=recorded_at)

    signals = replay.signals if replay is not None else ()
    ranked = order_candidates(signals, len(signals))
    exclusions = Counter(reason for reasons in universe_today.exclusions.values() for reason in reasons)
    return {
        "as_of": as_of.isoformat(), "strategy_id": STRATEGY_ID, "mode": mode,
        "activation_stage": config.activation_stage,
        "strategy_version": replay.strategy_version if replay is not None else None,
        "strategy_config_hash": replay.configuration_hash if replay is not None else None,
        "enabled_setups": list(settings.enabled_setups),
        "data": {
            "provider": snapshot.provider, "price_adjustment": snapshot.adjustment,
            "snapshot_hash": snapshot.content_hash, "fetch_start": snapshot.fetch_start.isoformat(),
            "snapshot_end": snapshot.end.isoformat(),
            "screen_price_snapshot_hash": price_snapshot.content_hash,
            "screen_price_adjustment": price_snapshot.adjustment,
        },
        "screening_profile_hash": profile, "benchmark": BENCHMARK,
        "universe": {
            "candidate_symbols": len(names),
            "symbols_without_history": sum(1 for symbol in names if symbol not in stock_bars),
            "passed_screen_rules_1_to_4": len(universe_today.ranks),
            "size": len(universe_today.eligible), "symbols": list(universe_today.eligible),
            "exclusion_counts": dict(sorted(exclusions.items())),
        },
        "earnings": {
            "symbols_covered": len(covered), "upcoming_calendar": upcoming_earnings_csv is not None,
            "symbols_with_upcoming_dates": len(upcoming),
        },
        "evaluations": len(evaluations),
        "status_counts": replay.status_counts if replay is not None else {},
        "reason_code_counts": replay.reason_code_counts if replay is not None else {},
        "recorded": added, "already_recorded": len(records) - added,
        "eligible_signals": [_ranked_entry(rank, signal) for rank, signal in enumerate(ranked, start=1)],
        "caveats": [
            *BASE_CAVEATS,
            "The backtest screening profile applies to every evaluation exactly as in the backtest "
            f"(profile {profile[:12]}): max_share_price {screening_config.max_share_price} and "
            f"max_realized_volatility {screening_config.max_realized_volatility} from the screening "
            "configuration fail a symbol with screener_gate_failed:<gate>, which can leave the universe narrower "
            "than the plan's price >= $10 screen alone.",
            "Production-only screening gates are recorded as NOT_EVALUATED.",
            *(() if upcoming_earnings_csv is not None else (
                "No upcoming-earnings calendar was given: filed reports cannot show a report after the holding "
                "window, so every otherwise eligible signal is blocked with earnings_not_covered. Pass "
                "--upcoming-earnings-csv to produce entries.",
            )),
        ],
    }
