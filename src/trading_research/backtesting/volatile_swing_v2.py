"""volatile-swing v2 in-sample sweep, freeze and run-once holdout (docs/volatile-swing-v2-research-plan.md R4-R6).

Research only: no broker, model call or scheduler, and nothing here fetches data from the network (snapshots
are read with the Step 5 loader, which never fetches an Alpaca snapshot). The operator runs every command;
the runbook lists them. Not financial advice.

Snapshot loading, the committed-file check and the run-once ledger are `volatile_swing_step7`'s, the last
behind the `volatile_swing_v2` strategy key.

* `run_sweep`: the registered variants (`research_trials`) in sample only, through a provider clamped to the
  in-sample end. Each variant gets its own screening profile, a matched random-entry control (and, for
  `sector_reversal`, the raw-loser control), base and stress costs, diagnostics and the development gate,
  and one trial-ledger line (`in_sample`; `diagnostic` for the negative-control variants).
* Every variant, the negative control included, runs the v2 measurement settings: 10% drawdown breaker
  that does not latch, and slippage on clamped limit fills.
* Each sweep row also carries the R2 sensitivity run: the same variant with the earnings guard widened by
  `GUARD_WIDENING_SESSIONS` on each side. It is reported beside the gate and never enters it.
* `run_setup_b_diagnostic`: the v1 Setup B funnel and entry-order comparison in sample (plan R1, for the C3
  decision). Not a registered variant: no gate, winner, ledger line or freeze. Setup A is covered by the
  sweep's negative controls.
* `frozen_template`: per candidate, the highest in-sample Sharpe among the variants that pass the gate. It
  is written only by a sweep that ran all eight candidate variants from committed code.
* Combined book: when both candidates have a winner they are one book with one 6-position limit and one
  equity (one risk budget). `SLOT_ORDER_RULE` gives the slot order; each signal keeps its variant's
  entry order.
* `run_holdout`: one run from the committed frozen file. Each candidate is reserved in the ledger before
  the run, so a candidate that has been run is refused, whatever variant a later freeze names.
"""
from __future__ import annotations

import argparse
import dataclasses
import hashlib
import json
import subprocess
import sys
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

from ..analysis.screener import ScreeningConfig, ScreeningConfigError, load_screening_config
from ..evaluation.market_calendar import add_trading_days
from ..hashing import hash_config
from ..strategies.backtest_adapter import (
    DEFAULT_QUANTITY_HINT,
    run_strategy_backtest,
    strategy_signal_to_entry_signal,
)
from ..strategies.config import (
    SectorReversalConfig,
    StrategyConfigError,
    TrendPullbackConfig,
    VolatileSwingConfig,
    load_sector_reversal_config,
    load_trend_pullback_config,
    load_volatile_swing_config,
)
from ..strategies.contracts import StrategySignal
from ..strategies.earnings_dates import load_earnings_dates
from ..strategies.earnings_surprise import EarningsSurpriseError
from ..strategies.sector_reversal import (
    RANK_RAW,
    SectorReversalStrategy,
    sector_reversal_backtest_configuration,
    sector_reversal_control_config,
    sector_reversal_cross_sections,
    sector_reversal_eligible_predicate,
    sector_reversal_exit_flags,
)
from ..strategies.sector_reversal import rank_signals as rank_sector_signals
from ..strategies.strategy_metrics import compute_strategy_metrics
from ..strategies.trend_pullback import (
    TrendPullbackStrategy,
    trend_pullback_backtest_configuration,
    trend_pullback_control_config,
    trend_qualified_predicate,
)
from ..strategies.trend_pullback import rank_signals as rank_trend_signals
from .alpaca_history import AlpacaHistoricalDataProvider, warmup_start
from .configuration import BacktestConfiguration
from .data_provider import FixtureHistoricalDataProvider
from .engine import run_backtest
from .models import SIGNAL_EXIT_FLAGGED_SESSION, BacktestError, EntrySignal, HistoricalBar, SignalExitRule
from .research_diagnostics import (
    DEVELOPMENT_MAX_TOP_STOCK_SHARE,
    DEVELOPMENT_MIN_POSITIVE_YEARS,
    DEVELOPMENT_YEARS,
    STRESS_SLIPPAGE_BPS,
    cost_stress,
    diagnostics_block,
    engine_stage_rows,
    evaluate_development_gate,
    funnel_counts,
    listing_status,
    scanner_stage_rows,
    universe_stage_rows,
)
from .research_trials import (
    DEFAULT_TRIALS_PATH,
    REGISTERED_VARIANTS,
    VariantSpec,
    append_trial,
    require_registered,
)
from .screening_profile import profile_hash
from .sector_data import SECTOR_BASIS, load_sector_csv
from .signal_replay import replay_signals
from .strategy_backtest_runner import _jsonable
from .volatile_swing_baselines import (
    GATE_MAX_DRAWDOWN,
    GATE_MIN_TRADES,
    _entry_spec,
    _pick_key,
    daily_returns,
    derive_run_seed,
    equity_curve,
    evaluate_gate,
    grid_configuration,
    missing_position_bar_count,
    percentile,
    random_entry_baseline,
    sharpe_ratio,
    spy_buy_and_hold,
    summarize_backtest,
    survivorship_coverage,
)
from .volatile_swing_report import (
    DEFAULT_RANDOM_RUNS,
    DEFAULT_RANDOM_SEED,
    _diagnostics_markdown,
    _gate_dict,
    _in_window,
    _session_signal_counts,
    _trading_sessions,
    price_floor_basis,
    run_configuration,
)
from .volatile_swing_step7 import (
    BENCHMARK,
    DEFAULT_UNIVERSE_OPTIONS,
    IN_SAMPLE_END,
    IN_SAMPLE_START,
    OOS_START,
    Step7Error,
    WindowedProvider,
    commit_oos_run,
    committed_revision,
    early_end_exempt_symbols,
    file_sha256,
    load_snapshot_pair,
    reserve_oos_runs,
    write_json,
)
from .volatile_universe import AssetMeta, UniverseSessionResult, load_asset_meta, screen_universe

STRATEGY_KEY = "volatile_swing_v2"
SWEEP_SCHEMA = "volatile-swing-v2-sweep/v1"
FROZEN_SCHEMA = "volatile-swing-v2-frozen-parameters/v1"
HOLDOUT_START = OOS_START

SUMMARY_JSON_NAME = "volatile-swing-v2-sweep.json"
SUMMARY_MARKDOWN_NAME = "volatile-swing-v2-sweep.md"
TEMPLATE_NAME = "volatile-swing-v2-frozen.template.json"
HOLDOUT_JSON_NAME = "volatile-swing-v2-holdout-report.json"
HOLDOUT_MARKDOWN_NAME = "volatile-swing-v2-holdout-report.md"
SETUP_B_JSON_NAME = "volatile-swing-v2-setup-b-diagnostic.json"
SETUP_B_MARKDOWN_NAME = "volatile-swing-v2-setup-b-diagnostic.md"
DEFAULT_REPORT_DIR = "reports/volatile-swing-v2"

GUARD_WIDENING_SESSIONS = 2  # plan R2
# The v1 base configuration's Setup B grid point.
SETUP_B_DIAGNOSTIC_ID = "B_frac0.20_midpoint"

# Also the combined book's slot order.
CANDIDATES = ("trend_pullback", "sector_reversal")
CANDIDATE_VARIANTS = tuple(v for v, spec in REGISTERED_VARIANTS.items() if spec.strategy_id in CANDIDATES)
SLOT_ORDER_RULE = (
    "After each session: every trend_pullback signal in its own rank order (lowest RSI(2), then symbol), then "
    "every sector_reversal signal in its own (weakest relative return, then symbol). One position limit and "
    "one equity; a signal for a symbol already held is rejected."
)

REPO_ROOT = Path(__file__).resolve().parents[3]
# The directories whose content must be the same at the holdout as at the sweep.
CODE_PATHS = ("src", "scripts")
SCREENING_PATHS = {
    "v1": REPO_ROOT / "config" / "screening.yaml",
    "v2": REPO_ROOT / "config" / "screening.volatile_swing_v2.yaml",
}

MAX_DRAWDOWN_FRACTION = Decimal("0.10")  # v2 plan section 4
TOP_ATR_FRACTION: Decimal = DEFAULT_UNIVERSE_OPTIONS["top_fraction"]
SHARED_RULES: Mapping[str, Any] = {
    "atr_period": 14, "atr_stop_multiple": Decimal("3"), "maximum_holding_days": 5,
    "risk_fraction": Decimal("0.0075"), "max_open_positions": 6, "max_symbol_equity_fraction": Decimal("0.10"),
    "slippage_bps": Decimal("10"), "stop_slippage_multiplier": Decimal("2"),
}
# Registry parameter name -> strategy configuration field.
PARAMETER_FIELDS: Mapping[str, Mapping[str, str]] = {
    "trend_pullback": {
        "rsi2_entry": "rsi2_entry", "trend_sma": "trend_sma_days", "fast_sma": "fast_sma_days",
        "exit_sma": "exit_sma_days",
    },
    "sector_reversal": {
        "lookback": "lookback_days", "min_peers": "min_peers", "bottom_fraction": "bottom_fraction",
        "trend_sma": "trend_sma_days",
    },
    "volatile_swing": {"rsi2_entry": "setup_a_rsi2_entry", "exit_sma": "setup_a_exit_sma_days"},
}
BINDING_KEYS = (
    "snapshot_hash", "price_snapshot_hash", "assets_csv_sha256", "earnings_csv_sha256", "sector_csv_sha256",
    "symbols_sha256",
)
# Recorded in the frozen file; a file that states another gate is refused.
GATE_DOCUMENT: Mapping[str, Any] = {
    "development": {
        "source": "docs/volatile-swing-v2-research-plan.md section 7",
        "min_trades": GATE_MIN_TRADES, "positive_expectancy": True, "years": list(DEVELOPMENT_YEARS),
        "min_positive_expectancy_years": DEVELOPMENT_MIN_POSITIVE_YEARS,
        "stress_slippage_bps": str(STRESS_SLIPPAGE_BPS), "sharpe_above": ["random_entry_p95"],
        "max_top_stock_share": str(DEVELOPMENT_MAX_TOP_STOCK_SHARE), "max_drawdown": str(GATE_MAX_DRAWDOWN),
        "stale_position_marks": 0,
    },
    "holdout": {
        "source": "docs/volatile-swing-plan.md section 6",
        "min_trades": GATE_MIN_TRADES, "positive_expectancy": True,
        "sharpe_above": ["SPY", "random_entry_p95"], "max_drawdown": str(GATE_MAX_DRAWDOWN),
        "stale_position_marks": 0,
    },
}
CAVEATS = (
    "Research output only; not financial advice.",
    f"Sectors are two-digit SIC groups: {SECTOR_BASIS}.",
    "Earnings dates are actual SEC filing dates (an approximation of the dates scheduled at the time).",
    "The development window has already been inspected: it is robustness evidence, not proof.",
    "Random-entry controls apply neither the earnings guard nor the screening profile.",
    f"The widened-guard figures block {GUARD_WIDENING_SESSIONS} more sessions each side of the holding window; "
    "they are a sensitivity check and never enter a gate.",
    "Every variant, the negative control included, runs a 10% drawdown breaker that does not latch and pays "
    "slippage on clamped limit fills, so control figures differ from the v1 sweep's.",
)


# ---- small helpers ------------------------------------------------------------------------------

def _dec(value: Any) -> Decimal | None:
    if value is None:
        return None
    try:
        result = Decimal(str(value))
    except InvalidOperation:
        return None
    return result if result.is_finite() else None


def _iso_pair(window: tuple[date, date]) -> list[str]:
    return [window[0].isoformat(), window[1].isoformat()]


def _digest(value: Any) -> str:
    text = json.dumps(_jsonable(value), sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _is_hex(value: Any, lengths: tuple[int, ...]) -> bool:
    return isinstance(value, str) and len(value) in lengths and all(c in "0123456789abcdef" for c in value)


# ---- code identity ------------------------------------------------------------------------------

def _git(root: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", str(root), *args], capture_output=True, text=True, check=False, timeout=60)


def code_state(code_root: Path) -> tuple[str | None, bool]:
    """(HEAD commit, whether `CODE_PATHS` have no uncommitted change). (None, False) outside a repository."""
    head = _git(code_root, "rev-parse", "HEAD")
    if head.returncode != 0:
        return None, False
    status = _git(code_root, "status", "--porcelain", "--", *CODE_PATHS)
    return head.stdout.strip(), status.returncode == 0 and not status.stdout.strip()


def require_code_unchanged(code_root: Path, code_commit: str) -> None:
    head, clean = code_state(code_root)
    if head is None or not clean:
        raise Step7Error("CODE_NOT_COMMITTED", f"commit every change under {CODE_PATHS} before the holdout")
    if _git(code_root, "diff", "--quiet", code_commit, "HEAD", "--", *CODE_PATHS).returncode != 0:
        raise Step7Error(
            "CODE_CHANGED", f"the code under {CODE_PATHS} differs from the frozen commit {code_commit}",
        )


# ---- variants -----------------------------------------------------------------------------------

def variant_strategy_config(
    variant_id: str, strategy_config_path: Path | str | None = None,
) -> TrendPullbackConfig | SectorReversalConfig | VolatileSwingConfig:
    """The strategy configuration of a registered variant. Refused when the configuration file does not
    hold the pre-registered parameters and shared rules."""
    spec = require_registered(variant_id)
    base: Any
    config: Any
    if spec.strategy_id == "trend_pullback":
        base = load_trend_pullback_config(strategy_config_path)
        config = replace(base, atr_screen=spec.atr_screen, entry_order=spec.entry_order)
    elif spec.strategy_id == "sector_reversal":
        base = load_sector_reversal_config(strategy_config_path)
        config = replace(base, atr_screen=spec.atr_screen, entry_order=spec.entry_order)
    else:
        base = load_volatile_swing_config(strategy_config_path)
        config = grid_configuration(
            base, f"A_rsi{spec.parameters['rsi2_entry']}_sma{spec.parameters['exit_sma']}",
        )
    if not base.enabled:
        raise BacktestError(f"strategy {spec.strategy_id!r} is disabled in the strategy configuration")
    expected: dict[str, Any] = dict(SHARED_RULES)
    for name, attribute in PARAMETER_FIELDS[spec.strategy_id].items():
        expected[attribute] = Decimal(spec.parameters[name])
    differing = sorted(name for name, value in expected.items() if getattr(config, name) != value)
    if differing:
        raise Step7Error(
            "UNREGISTERED_PARAMETERS",
            f"{variant_id}: the strategy configuration differs from the pre-registered values of {differing}",
        )
    return config


def _engine_rules(spec: VariantSpec) -> dict[str, Any]:
    return {
        "entry_order": spec.entry_order, "entry_slippage_on_clamped_limit": True, "drawdown_latch": False,
        "max_drawdown_fraction": MAX_DRAWDOWN_FRACTION,
    }


def variant_config_sha256(
    variant_id: str, config: Any, screening: ScreeningConfig, initial_cash: Decimal,
) -> str:
    """SHA-256 of everything that defines a variant's result except the data."""
    spec = require_registered(variant_id)
    fields = {f.name: getattr(config, f.name) for f in dataclasses.fields(config) if f.name != "configuration_hash"}
    return hash_config({
        "variant_id": variant_id, "parameters": dict(spec.parameters), "atr_screen": spec.atr_screen,
        "screening_profile": spec.screening_profile, "screening_profile_hash": profile_hash(screening),
        "strategy": fields, "engine": _engine_rules(spec), "initial_cash": Decimal(str(initial_cash)),
        "universe": {**DEFAULT_UNIVERSE_OPTIONS, "top_fraction": _top_fraction(spec.atr_screen)},
    })


def _top_fraction(atr_screen: str) -> Decimal:
    return TOP_ATR_FRACTION if atr_screen == "top20" else Decimal("1")


# ---- data ---------------------------------------------------------------------------------------

@dataclass
class _Market:
    """The data of one run, clamped to the window end; `start..end` is the simulated window."""

    start: date
    end: date
    benchmark: str
    initial_cash: Decimal
    provider: Any
    bars: dict[str, tuple[HistoricalBar, ...]]
    stock_bars: dict[str, tuple[HistoricalBar, ...]]
    price_bars: dict[str, tuple[HistoricalBar, ...]]
    asset_meta: Mapping[str, AssetMeta]
    earnings: Mapping[str, tuple[date, ...]]
    covered: frozenset[str]
    sectors: Mapping[str, str] | None
    bindings: dict[str, str]
    snapshot_hash: str
    snapshot_end: date
    price_floor_basis: str
    _screens: dict[str, dict[date, UniverseSessionResult]] = field(default_factory=dict)

    def screen(self, atr_screen: str) -> dict[date, UniverseSessionResult]:
        """The D7 screen per session, with ("top20") or without ("none") the ATR rank."""
        if atr_screen not in self._screens:
            self._screens[atr_screen] = screen_universe(
                _trading_sessions(self.start, self.end), self.stock_bars, self.asset_meta,
                price_bars_by_symbol=self.price_bars, top_fraction=_top_fraction(atr_screen),
            )
        return self._screens[atr_screen]

    def status_of(self, symbol: str) -> str:
        return listing_status(self.asset_meta, symbol)


def _load_market(
    *, data_start: date, window: tuple[date, date], initial_cash: Decimal, data_source: str,
    snapshot_path: Path | str, raw_snapshot_path: Path | str | None, asset_meta_path: Path | str,
    earnings_csv_path: Path | str, sector_csv_path: Path | str | None, benchmark: str,
    env: Mapping[str, str] | None, now: datetime,
) -> _Market:
    start, end = window
    benchmark = benchmark.strip().upper()
    asset_meta = load_asset_meta(asset_meta_path)
    snapshot, price_snapshot, names = load_snapshot_pair(
        data_source=data_source, snapshot_path=snapshot_path, symbols=None, benchmark=benchmark, start=data_start,
        end=end, env=env, now=now, delisted=early_end_exempt_symbols(asset_meta),
        raw_snapshot_path=raw_snapshot_path,
    )
    provider = WindowedProvider(AlpacaHistoricalDataProvider(snapshot), end)
    price_provider = WindowedProvider(AlpacaHistoricalDataProvider(price_snapshot), end)
    end_of_data = datetime(end.year, end.month, end.day, 23, 59, 59, tzinfo=timezone.utc)
    bars: dict[str, tuple[HistoricalBar, ...]] = {}
    price_bars: dict[str, tuple[HistoricalBar, ...]] = {}
    for symbol in sorted({*names, benchmark}):
        found = provider.bars(symbol=symbol, start=snapshot.fetch_start, end=end, as_of=end_of_data)
        if found:
            bars[symbol] = found
        found = price_provider.bars(symbol=symbol, start=price_snapshot.fetch_start, end=end, as_of=end_of_data)
        if found and symbol != benchmark:
            price_bars[symbol] = found
    if benchmark not in bars:
        raise BacktestError(f"no bars for benchmark {benchmark}")
    earnings, covered = load_earnings_dates(earnings_csv_path)
    bindings = {
        "snapshot_hash": snapshot.content_hash,
        "price_snapshot_hash": price_snapshot.content_hash,
        "assets_csv_sha256": file_sha256(Path(asset_meta_path)),
        "earnings_csv_sha256": file_sha256(Path(earnings_csv_path)),
        "symbols_sha256": hash_config({"symbols": sorted(names)}),
    }
    sectors = None
    if sector_csv_path is not None:
        sectors = load_sector_csv(sector_csv_path)
        bindings["sector_csv_sha256"] = file_sha256(Path(sector_csv_path))
    return _Market(
        start=start, end=end, benchmark=benchmark, initial_cash=initial_cash, provider=provider, bars=bars,
        stock_bars={s: b for s, b in bars.items() if s != benchmark}, price_bars=price_bars,
        asset_meta=asset_meta, earnings=earnings, covered=frozenset(covered), sectors=sectors, bindings=bindings,
        snapshot_hash=snapshot.content_hash, snapshot_end=snapshot.end,
        price_floor_basis=price_floor_basis(price_snapshot.adjustment),
    )


# ---- one variant --------------------------------------------------------------------------------

@dataclass
class _Candidate:
    """A candidate variant's signals over the window, and what its engine run and controls need."""

    variant_id: str
    spec: VariantSpec
    config: Any
    screening: ScreeningConfig
    universe: Mapping[date, UniverseSessionResult]  # the variant's screen: the funnel's
    scan: tuple[str, ...]
    signals: tuple[StrategySignal, ...]
    evaluations: list[tuple[date, str, tuple[str, ...]]]
    random_universe: Mapping[date, UniverseSessionResult]
    random_config: VolatileSwingConfig
    eligible: Callable[[date, str], bool]
    exit_flags: dict[str, frozenset[date]] | None
    raw_signals: tuple[StrategySignal, ...]

    def symbols(self, market: _Market) -> tuple[str, ...]:
        return tuple(sorted({market.benchmark, *(s for s in self.scan if s in market.bars)}))

    def engine_configuration(self, market: _Market) -> BacktestConfiguration:
        build: Any = (
            trend_pullback_backtest_configuration if self.spec.strategy_id == "trend_pullback"
            else sector_reversal_backtest_configuration
        )
        return build(
            self.config, start_date=market.start, end_date=market.end, symbols=self.symbols(market),
            initial_cash=market.initial_cash, benchmark_symbol=market.benchmark,
        )


def _evaluation_collector(universe: Mapping[date, UniverseSessionResult], rows: list) -> Callable[[Any], None]:
    """Keep only the evaluations of names the screen kept that session (the funnel counts no others)."""
    eligible = {session: frozenset(result.eligible) for session, result in universe.items()}

    def collect(evaluation: Any) -> None:
        if evaluation.signal.symbol in eligible.get(evaluation.session, frozenset()):
            rows.append((evaluation.session, evaluation.signal.symbol, evaluation.signal.reason_codes))

    return collect


def _replayed_signals(
    market: _Market, strategy: Any, scan: tuple[str, ...], screening: ScreeningConfig,
    rank: Callable[[Any], tuple[StrategySignal, ...]], on_evaluation: Callable[[Any], None] | None = None,
) -> tuple[StrategySignal, ...]:
    if not scan:
        return ()
    replay = replay_signals(
        strategy=strategy, provider=market.provider, symbols=scan, start=market.start, end=market.end,
        history_start=warmup_start(market.start), screening_config=screening, benchmark_symbol=market.benchmark,
        on_evaluation=on_evaluation,
    )
    return rank(_in_window(replay.signals, market.start, market.end))


def _prepare_candidate(
    market: _Market, variant_id: str, config: Any, screening: ScreeningConfig, *, raw_control: bool = False,
) -> _Candidate:
    spec = require_registered(variant_id)
    universe = market.screen(spec.atr_screen)
    evaluations: list[tuple[date, str, tuple[str, ...]]] = []
    collect = _evaluation_collector(universe, evaluations)
    raw_signals: tuple[StrategySignal, ...] = ()
    exit_flags = None
    strategy: Any
    if spec.strategy_id == "trend_pullback":
        scan = tuple(sorted({s for result in universe.values() for s in result.eligible}))
        strategy = TrendPullbackStrategy(
            config, universe=universe, earnings=market.earnings, earnings_covered=market.covered,
        )
        signals = _replayed_signals(market, strategy, scan, screening, rank_trend_signals, collect)
        random_universe = universe
        random_config = trend_pullback_control_config(config)
        eligible = trend_qualified_predicate(config, market.stock_bars)
    else:
        if market.sectors is None:
            raise Step7Error("INVALID_ARGUMENT", "sector_reversal needs the sector CSV (--sector-csv)")
        liquid = market.screen("none")
        sections = sector_reversal_cross_sections(config, liquid, market.stock_bars, market.sectors)
        scan = tuple(sorted({s for section in sections.values() for s in section.tradable}))
        strategy = SectorReversalStrategy(
            config, cross_sections=sections, earnings=market.earnings, earnings_covered=market.covered,
        )
        signals = _replayed_signals(market, strategy, scan, screening, rank_sector_signals, collect)
        if raw_control:
            raw = SectorReversalStrategy(
                config, cross_sections=sections, earnings=market.earnings, earnings_covered=market.covered,
                ranking=RANK_RAW,
            )
            raw_signals = _replayed_signals(market, raw, scan, screening, rank_sector_signals)
        random_universe = liquid
        random_config = sector_reversal_control_config(config)
        eligible = sector_reversal_eligible_predicate(config, sections, market.stock_bars)
        exit_flags = sector_reversal_exit_flags(sections)
    return _Candidate(
        variant_id=variant_id, spec=spec, config=config, screening=screening, universe=universe, scan=scan,
        signals=signals, evaluations=evaluations, random_universe=random_universe, random_config=random_config,
        eligible=eligible, exit_flags=exit_flags, raw_signals=raw_signals,
    )


def _brief(summary: Mapping[str, Any]) -> dict[str, Any]:
    keys = ("backtest_run_id", "trades", "expectancy", "sharpe", "total_return", "max_drawdown",
            "missing_position_bars")
    return {key: summary[key] for key in keys}


def widened_guard_signals(
    signals: Sequence[StrategySignal], earnings: Mapping[str, tuple[date, ...]], maximum_holding_days: int,
) -> tuple[StrategySignal, ...]:
    """`signals` without those that have a report within `GUARD_WIDENING_SESSIONS` of the earnings guard's
    window (signal session to `maximum_holding_days + 1` sessions later) on either side. The guard is the
    scanner's last filter and order is kept, so this equals running it with the wider window."""
    kept: list[StrategySignal] = []
    for signal in signals:
        assert signal.data_as_of is not None
        session = signal.data_as_of.date()
        first = _trading_sessions(session - timedelta(days=14), session)[-1 - GUARD_WIDENING_SESSIONS]
        last = add_trading_days(session, maximum_holding_days + 1 + GUARD_WIDENING_SESSIONS)
        if not any(first <= day <= last for day in earnings.get(signal.symbol, ())):
            kept.append(signal)
    return tuple(kept)


def _sweep_variant(
    market: _Market, variant_id: str, config: Any, screening: ScreeningConfig, *, random_runs: int, seed: int,
) -> dict[str, Any]:
    spec = require_registered(variant_id)
    history_start = warmup_start(market.start)
    raw_loser: dict[str, Any] | None = None
    eligible: Callable[[date, str], bool] | None = None
    exit_flags = None
    signals: tuple[StrategySignal, ...]

    def backtest(run_signals: tuple[StrategySignal, ...], configuration: BacktestConfiguration):
        return run_strategy_backtest(
            strategy_id=spec.strategy_id, signals=run_signals, configuration=configuration,
            data_provider=market.provider, history_start=history_start,
            run_context={"snapshot_hash": market.snapshot_hash, "configuration": variant_id,
                         "profile_hash": profile_hash(screening)},
            preserve_signal_order=True, signal_exit_flags=exit_flags,
        )

    def figures(run: Any) -> dict[str, Any]:
        return summarize_backtest(run.backtest_result, run.metrics)

    if spec.strategy_id in CANDIDATES:
        candidate = _prepare_candidate(market, variant_id, config, screening, raw_control=True)
        signals, universe, evaluations = candidate.signals, candidate.universe, candidate.evaluations
        random_universe, random_config = candidate.random_universe, candidate.random_config
        eligible, exit_flags = candidate.eligible, candidate.exit_flags
        engine_config = candidate.engine_configuration(market)
        result = backtest(signals, engine_config)
        if spec.strategy_id == "sector_reversal":
            raw_loser = _brief(figures(backtest(candidate.raw_signals, engine_config)))
    else:
        universe = market.screen(spec.atr_screen)
        evaluations = []
        result, signals, engine_config = run_configuration(
            config, variant_id, market.start, market.end, universe=universe, earnings=market.earnings,
            covered=market.covered, provider=market.provider, bars=market.bars, benchmark=market.benchmark,
            screening_config=screening, snapshot_hash=market.snapshot_hash, initial_cash=market.initial_cash,
            on_evaluation=_evaluation_collector(universe, evaluations), engine_overrides=_engine_rules(spec),
        )
        random_universe, random_config = universe, config

    metrics = figures(result)
    stress = _brief(figures(backtest(signals, cost_stress(engine_config)["stress"])))
    widened = widened_guard_signals(signals, market.earnings, config.maximum_holding_days)
    sensitivity = {
        "sessions_each_side": GUARD_WIDENING_SESSIONS, "signals_removed": len(signals) - len(widened),
        **_brief(figures(backtest(widened, engine_config))),
    }
    random_entry = random_entry_baseline(
        random_universe, {s: market.bars[s] for s in engine_config.symbols if s in market.bars},
        _session_signal_counts(signals, config.max_open_positions), runs=random_runs, seed=seed,
        config=engine_config, strategy_config=random_config, setup="A", history_start=history_start,
        eligible=eligible, signal_exit_flags=exit_flags,
    )
    block = diagnostics_block(
        result.backtest_result, market.bars, seed=seed, entry_order=spec.entry_order, sector_of=market.sectors,
    )
    engine_signals = [
        strategy_signal_to_entry_signal(s, entry_priority=index) for index, s in enumerate(signals)
    ]
    block["funnel"] = funnel_counts(
        universe_stage_rows(universe, market.status_of)
        + scanner_stage_rows(universe, evaluations, market.status_of)
        + engine_stage_rows(result.backtest_result, engine_signals, market.status_of)
    )
    gate = evaluate_development_gate(
        label=variant_id, trades=metrics["trades"], expectancy=metrics["expectancy"],
        per_year_expectancy={year: row["expectancy"] for year, row in block["per_year"].items()},
        stress_expectancy=stress["expectancy"], sharpe=metrics["sharpe"],
        random_p95_sharpe=random_entry["sharpe"]["p95"],
        top_stock_share=block["concentration"]["top_stock_share"], max_drawdown=metrics["max_drawdown"],
        missing_position_bars=metrics["missing_position_bars"],
    )
    block["gate"] = _gate_dict(gate)
    return _jsonable({
        "variant_id": variant_id, "strategy_id": spec.strategy_id, "run_kind": _run_kind(spec),
        "atr_screen": spec.atr_screen, "entry_order": spec.entry_order,
        "screening_profile": spec.screening_profile, "screening_profile_hash": profile_hash(screening),
        "parameters": dict(spec.parameters), "engine": _engine_rules(spec), "metrics": metrics,
        "stress_costs": stress, "earnings_guard_sensitivity": sensitivity, "random_entry": random_entry, "raw_loser": raw_loser, "gate": block["gate"],
        "diagnostics": block,
    })


def _run_kind(spec: VariantSpec) -> str:
    return "in_sample" if spec.strategy_id in CANDIDATES else "diagnostic"


def _append(
    trials_path: Path | str, variant_id: str, *, run_kind: str, window: tuple[date, date], config_sha256: str,
    data_sha256: Mapping[str, str], result_sha256: str | None, status: str, note: str, now: datetime | None,
) -> None:
    append_trial(trials_path, {
        "variant_id": variant_id, "run_kind": run_kind, "window": _iso_pair(window),
        "config_sha256": config_sha256, "data_sha256": dict(data_sha256), "result_sha256": result_sha256,
        "recorded_at": (now or datetime.now(timezone.utc)).astimezone(timezone.utc).isoformat(),
        "status": status, "note": note,
    })


def _failure_status(exc: BaseException) -> str:
    return "failed" if isinstance(exc, Exception) else "abandoned"


# ---- sweep --------------------------------------------------------------------------------------

def _check_in_sample(window: tuple[date, date]) -> None:
    start, end = window
    if not IN_SAMPLE_START <= start < end <= IN_SAMPLE_END:
        raise Step7Error(
            "IN_SAMPLE_WINDOW_INVALID",
            f"the in-sample window must lie within {IN_SAMPLE_START}..{IN_SAMPLE_END} and start before it ends",
        )


def _selected(variants: Sequence[str] | None) -> tuple[str, ...]:
    """The requested variants in registry order; every one must be registered."""
    if variants is None:
        return tuple(REGISTERED_VARIANTS)
    for variant_id in variants:
        require_registered(variant_id)
    if not variants:
        raise Step7Error("INVALID_ARGUMENT", "no variant selected")
    wanted = set(variants)
    return tuple(v for v in REGISTERED_VARIANTS if v in wanted)


def _screening(paths: Mapping[str, Path | str] | None) -> dict[str, ScreeningConfig]:
    merged = {**SCREENING_PATHS, **dict(paths or {})}
    return {name: load_screening_config(path) for name, path in merged.items()}


def run_sweep(
    *, in_sample: tuple[date, date], data_source: str, snapshot_path: Path | str, asset_meta_path: Path | str,
    earnings_csv_path: Path | str, sector_csv_path: Path | str | None = None,
    raw_snapshot_path: Path | str | None = None, variants: Sequence[str] | None = None,
    strategy_config_path: Path | str | None = None, initial_cash: Decimal = Decimal("100000"),
    trials_path: Path | str = DEFAULT_TRIALS_PATH, random_runs: int = DEFAULT_RANDOM_RUNS,
    random_seed: int = DEFAULT_RANDOM_SEED, freeze_date: date | None = None, benchmark: str = BENCHMARK,
    screening_paths: Mapping[str, Path | str] | None = None, code_root: Path = REPO_ROOT,
    env: Mapping[str, str] | None = None, now: datetime | None = None,
) -> dict[str, Any]:
    """Run the selected registered variants in sample and return the deterministic summary.

    Refuses before reading data: a window outside 2018-01-01..2023-12-31, an unregistered variant, or a
    configuration that differs from the pre-registered one. Each variant appends its ledger line as soon
    as it finishes; one that raises is recorded as failed (abandoned when interrupted) and re-raised."""
    _check_in_sample(in_sample)
    selected = _selected(variants)
    configs = {v: variant_strategy_config(v, strategy_config_path) for v in selected}
    screening = _screening(screening_paths)
    needs_sectors = any(require_registered(v).strategy_id == "sector_reversal" for v in selected)
    if needs_sectors and sector_csv_path is None:
        raise Step7Error("INVALID_ARGUMENT", "sector_reversal needs the sector CSV (--sector-csv)")
    market = _load_market(
        data_start=in_sample[0], window=in_sample, initial_cash=initial_cash, data_source=data_source,
        snapshot_path=snapshot_path, raw_snapshot_path=raw_snapshot_path, asset_meta_path=asset_meta_path,
        earnings_csv_path=earnings_csv_path, sector_csv_path=sector_csv_path, benchmark=benchmark, env=env,
        now=now or datetime.now(timezone.utc),
    )
    holdout_end = freeze_date or market.snapshot_end
    if holdout_end < HOLDOUT_START or market.snapshot_end < holdout_end:
        raise Step7Error(
            "SNAPSHOT_COVERAGE",
            f"the snapshot ends {market.snapshot_end}; it must reach the freeze date, on or after {HOLDOUT_START}",
        )
    head, clean = code_state(code_root)

    results: list[dict[str, Any]] = []
    for variant_id in selected:
        spec = require_registered(variant_id)
        config_sha = variant_config_sha256(
            variant_id, configs[variant_id], screening[spec.screening_profile], initial_cash,
        )
        record: dict[str, Any] = dict(
            run_kind=_run_kind(spec), window=in_sample, config_sha256=config_sha, data_sha256=market.bindings,
            now=now,
        )
        try:
            block = _sweep_variant(
                market, variant_id, configs[variant_id], screening[spec.screening_profile],
                random_runs=random_runs, seed=random_seed,
            )
            block["config_sha256"] = config_sha
            block["result_sha256"] = _digest(block)
        except BaseException as exc:
            _append(trials_path, variant_id, result_sha256=None, status=_failure_status(exc),
                    note=type(exc).__name__, **record)
            raise
        _append(trials_path, variant_id, result_sha256=block["result_sha256"], status="complete",
                note="v2 sweep", **record)
        results.append(block)

    summary: dict[str, Any] = {
        "schema": SWEEP_SCHEMA, "strategy_id": STRATEGY_KEY, "split": "in_sample",
        "windows": {"in_sample": _iso_pair(in_sample), "out_of_sample": _iso_pair((HOLDOUT_START, holdout_end))},
        "code_commit": head if clean else None,
        "bindings": dict(sorted(market.bindings.items())),
        "initial_cash": str(initial_cash), "random_runs": random_runs, "random_seed": random_seed,
        "price_floor_basis": market.price_floor_basis, "sector_basis": SECTOR_BASIS,
        "benchmark": _jsonable(spy_buy_and_hold(market.provider, market.start, market.end, symbol=market.benchmark)),
        "survivorship": _jsonable(survivorship_coverage(
            market.asset_meta, market.stock_bars, market.start, market.end, universe=market.screen("top20"),
        )),
        "variants": results,
        "caveats": list(CAVEATS),
    }
    summary["winners"] = select_winners(results)
    summary["result"] = "winner" if any(summary["winners"].values()) else "no winner"
    summary["template_refusal"] = template_refusal(summary)
    return summary


# ---- winners and the freeze template ------------------------------------------------------------

def select_winners(results: Sequence[Mapping[str, Any]]) -> dict[str, dict[str, Any] | None]:
    """Per candidate, the highest in-sample Sharpe among its variants that pass the development gate.
    Ties go to more trades, then to registry order. The negative control never wins."""
    order = {variant_id: index for index, variant_id in enumerate(REGISTERED_VARIANTS)}
    winners: dict[str, dict[str, Any] | None] = {candidate: None for candidate in CANDIDATES}
    best: dict[str, tuple] = {}
    for row in results:
        variant_id = row["variant_id"]
        candidate = require_registered(variant_id).strategy_id
        sharpe = _dec(row["metrics"].get("sharpe"))
        if candidate not in CANDIDATES or row["gate"].get("passed") is not True or sharpe is None:
            continue
        trades = int(row["metrics"]["trades"])
        key = (sharpe, trades, -order[variant_id])
        if candidate not in best or key > best[candidate]:
            best[candidate] = key
            winners[candidate] = {
                "variant_id": variant_id, "trades": trades, "sharpe": str(sharpe),
                "expectancy": _jsonable(row["metrics"].get("expectancy")),
                "backtest_run_id": row["metrics"].get("backtest_run_id"),
                "config_sha256": row.get("config_sha256"), "result_sha256": row.get("result_sha256"),
            }
    return winners


def template_refusal(summary: Mapping[str, Any]) -> str | None:
    """Why this sweep yields no freeze template, or None when it yields one."""
    missing = sorted(set(CANDIDATE_VARIANTS) - {row["variant_id"] for row in summary["variants"]})
    if missing:
        return f"partial sweep: a winner is chosen only from all candidate variants (missing {missing})"
    if not any(select_winners(summary["variants"]).values()):
        return "no candidate variant passed the development gate"
    if summary.get("code_commit") is None:
        return f"uncommitted code under {CODE_PATHS}: commit it and run the sweep again"
    return None


def _combined_book(candidates: Sequence[str]) -> dict[str, Any] | None:
    if len(candidates) < 2:
        return None
    return {
        "candidate_order": list(CANDIDATES), "slot_order": SLOT_ORDER_RULE,
        "max_open_positions": SHARED_RULES["max_open_positions"],
        "risk_fraction": str(SHARED_RULES["risk_fraction"]),
        "max_symbol_equity_fraction": str(SHARED_RULES["max_symbol_equity_fraction"]),
        "max_drawdown_fraction": str(MAX_DRAWDOWN_FRACTION),
    }


def frozen_template(summary: Mapping[str, Any]) -> dict[str, Any] | None:
    """A frozen-parameters document pre-filled from the winners, or None (`template_refusal` says why)."""
    if template_refusal(summary) is not None:
        return None
    winners = {c: w for c, w in select_winners(summary["variants"]).items() if w}
    variants: dict[str, Any] = {}
    for candidate, winner in winners.items():
        spec = require_registered(winner["variant_id"])
        variants[candidate] = {
            "variant_id": winner["variant_id"], "parameters": dict(spec.parameters), "atr_screen": spec.atr_screen,
            "entry_order": spec.entry_order, "screening_profile": spec.screening_profile,
            "config_sha256": winner["config_sha256"], "in_sample_trades": winner["trades"],
            "in_sample_sharpe": winner["sharpe"], "in_sample_run_id": winner["backtest_run_id"],
            "in_sample_result_sha256": winner["result_sha256"],
        }
    return {
        "schema": FROZEN_SCHEMA, "strategy_id": STRATEGY_KEY,
        "in_sample": list(summary["windows"]["in_sample"]),
        "out_of_sample": list(summary["windows"]["out_of_sample"]),
        "code_commit": summary["code_commit"],
        **{key: summary["bindings"][key] for key in BINDING_KEYS},
        "initial_cash": summary["initial_cash"], "random_runs": summary["random_runs"],
        "random_seed": summary["random_seed"],
        "variants": variants, "combined_book": _combined_book(tuple(variants)),
        "gate": _jsonable(GATE_DOCUMENT),
    }


def _cell(value: Any) -> str:
    return "n/a" if value is None else str(value)


def sweep_markdown(summary: Mapping[str, Any]) -> str:
    windows = summary["windows"]
    lines = [
        "# volatile-swing v2 in-sample sweep", "",
        "In-sample only. Not an acceptance decision and not financial advice.", "",
        f"- In-sample window: {windows['in_sample'][0]} to {windows['in_sample'][1]}",
        f"- Holdout window to be frozen: {windows['out_of_sample'][0]} to {windows['out_of_sample'][1]}",
        f"- Code commit: `{_cell(summary['code_commit'])}`",
        *(f"- {key}: `{value}`" for key, value in summary["bindings"].items()),
        f"- Price floor basis: {summary['price_floor_basis']}",
        f"- Result: {summary['result']}",
        "",
        "| Variant | Trades | Expectancy | Stress expectancy | Sharpe | Random p95 | Raw-loser Sharpe | Max DD "
        "| Gate | Failed checks |",
        "|---|---|---|---|---|---|---|---|---|---|",
    ]
    for row in summary["variants"]:
        metrics, gate = row["metrics"], row["gate"]
        lines.append(
            f"| `{row['variant_id']}` | {metrics['trades']} | {_cell(metrics['expectancy'])} "
            f"| {_cell(row['stress_costs']['expectancy'])} | {_cell(metrics['sharpe'])} "
            f"| {_cell(row['random_entry']['sharpe']['p95'])} "
            f"| {_cell((row['raw_loser'] or {}).get('sharpe'))} | {_cell(metrics['max_drawdown'])} "
            f"| {gate['verdict']} | {', '.join(gate['failures']) or 'none'} |"
        )
    lines += [
        "", f"## Earnings guard widened by {GUARD_WIDENING_SESSIONS} sessions each side (sensitivity only)", "",
        "| Variant | Signals removed | Trades | Expectancy | Sharpe | Max DD |", "|---|---|---|---|---|---|",
    ]
    for row in summary["variants"]:
        wide = row["earnings_guard_sensitivity"]
        lines.append(
            f"| `{row['variant_id']}` | {wide['signals_removed']} | {wide['trades']} "
            f"| {_cell(wide['expectancy'])} | {_cell(wide['sharpe'])} | {_cell(wide['max_drawdown'])} |"
        )
    lines += ["", "## Winners (highest in-sample Sharpe among variants that pass the development gate)", ""]
    for candidate, winner in summary["winners"].items():
        lines.append(f"- {candidate}: " + (f"`{winner['variant_id']}`" if winner else "no winner"))
    if summary["template_refusal"]:
        lines += ["", f"No freeze template was produced: {summary['template_refusal']}."]
    elif all(summary["winners"].values()):
        lines += ["", f"Combined book. {SLOT_ORDER_RULE}"]
    lines += _diagnostics_markdown({row["variant_id"]: row["diagnostics"] for row in summary["variants"]})
    lines += ["", "## Caveats", ""] + [f"- {text}" for text in summary["caveats"]]
    return "\n".join(lines) + "\n"


def write_sweep_outputs(summary: Mapping[str, Any], report_dir: Path | str) -> dict[str, str | None]:
    """Write the summary JSON and Markdown, and the freeze template only when there is one. A template left
    by an earlier sweep is deleted first, so it can never be committed by mistake."""
    directory = Path(report_dir)
    directory.mkdir(parents=True, exist_ok=True)
    (directory / TEMPLATE_NAME).unlink(missing_ok=True)
    summary_json = directory / SUMMARY_JSON_NAME
    summary_md = directory / SUMMARY_MARKDOWN_NAME
    write_json(summary_json, summary)
    summary_md.write_text(sweep_markdown(summary), encoding="utf-8")
    template = frozen_template(summary)
    template_path: Path | None = None
    if template is not None:
        template_path = directory / TEMPLATE_NAME
        write_json(template_path, template)
    return {
        "summary_json": str(summary_json), "summary_markdown": str(summary_md),
        "frozen_template": str(template_path) if template_path else None,
    }


# ---- v1 Setup B diagnostic ----------------------------------------------------------------------

def run_setup_b_diagnostic(
    *, in_sample: tuple[date, date], report_dir: Path | str, data_source: str, snapshot_path: Path | str,
    asset_meta_path: Path | str, earnings_csv_path: Path | str, raw_snapshot_path: Path | str | None = None,
    strategy_config_path: Path | str | None = None, initial_cash: Decimal = Decimal("100000"),
    random_seed: int = DEFAULT_RANDOM_SEED, benchmark: str = BENCHMARK,
    screening_paths: Mapping[str, Path | str] | None = None, env: Mapping[str, str] | None = None,
    now: datetime | None = None,
) -> dict[str, str]:
    """Plan R1 for v1 Setup B: the funnel and trade diagnostics under both entry orders, in sample only, with
    the v1 screening profile, the top-ATR screen and the v2 measurement settings. Writes JSON and Markdown
    and returns their paths. It selects nothing: no gate, ledger line or freeze template."""
    _check_in_sample(in_sample)
    config = grid_configuration(load_volatile_swing_config(strategy_config_path), SETUP_B_DIAGNOSTIC_ID)
    screening = _screening(screening_paths)["v1"]
    market = _load_market(
        data_start=in_sample[0], window=in_sample, initial_cash=initial_cash, data_source=data_source,
        snapshot_path=snapshot_path, raw_snapshot_path=raw_snapshot_path, asset_meta_path=asset_meta_path,
        earnings_csv_path=earnings_csv_path, sector_csv_path=None, benchmark=benchmark, env=env,
        now=now or datetime.now(timezone.utc),
    )
    universe = market.screen("top20")
    metrics: dict[str, Any] = {}
    blocks: dict[str, Any] = {}
    for entry_order in ("limit_at_signal_close", "next_open"):
        label = f"v1.{SETUP_B_DIAGNOSTIC_ID}.{entry_order}"
        evaluations: list[tuple[date, str, tuple[str, ...]]] = []
        result, signals, _ = run_configuration(
            config, label, market.start, market.end, universe=universe, earnings=market.earnings,
            covered=market.covered, provider=market.provider, bars=market.bars, benchmark=market.benchmark,
            screening_config=screening, snapshot_hash=market.snapshot_hash, initial_cash=market.initial_cash,
            on_evaluation=_evaluation_collector(universe, evaluations),
            engine_overrides={
                "entry_order": entry_order, "entry_slippage_on_clamped_limit": True, "drawdown_latch": False,
                "max_drawdown_fraction": MAX_DRAWDOWN_FRACTION,
            },
        )
        metrics[label] = _brief(summarize_backtest(result.backtest_result, result.metrics))
        block = diagnostics_block(result.backtest_result, market.bars, seed=random_seed, entry_order=entry_order)
        engine_signals = [
            strategy_signal_to_entry_signal(s, entry_priority=index) for index, s in enumerate(signals)
        ]
        block["funnel"] = funnel_counts(
            universe_stage_rows(universe, market.status_of)
            + scanner_stage_rows(universe, evaluations, market.status_of)
            + engine_stage_rows(result.backtest_result, engine_signals, market.status_of)
        )
        blocks[label] = block
    summary = _jsonable({
        "strategy_id": STRATEGY_KEY, "split": "in_sample", "windows": {"in_sample": _iso_pair(in_sample)},
        "bindings": dict(sorted(market.bindings.items())), "price_floor_basis": market.price_floor_basis,
        "metrics": metrics, "diagnostics": blocks,
        "caveats": [
            "Research output only; not financial advice.",
            "A diagnostic of a v1 configuration, not a registered v2 variant: it selects nothing.",
            "Earnings dates are actual SEC filing dates (an approximation of the dates scheduled at the time).",
        ],
    })
    lines = [
        "# v1 Setup B diagnostic (in sample)", "",
        f"- Window: {in_sample[0]} to {in_sample[1]}", f"- Price floor basis: {summary['price_floor_basis']}", "",
        "| Run | Trades | Expectancy | Sharpe | Max DD |", "|---|---|---|---|---|",
    ]
    lines += [
        f"| `{label}` | {row['trades']} | {_cell(row['expectancy'])} | {_cell(row['sharpe'])} "
        f"| {_cell(row['max_drawdown'])} |"
        for label, row in sorted(summary["metrics"].items())
    ]
    lines += _diagnostics_markdown(summary["diagnostics"])
    lines += ["", "## Caveats", ""] + [f"- {text}" for text in summary["caveats"]]
    directory = Path(report_dir)
    directory.mkdir(parents=True, exist_ok=True)
    json_path = directory / SETUP_B_JSON_NAME
    md_path = directory / SETUP_B_MARKDOWN_NAME
    write_json(json_path, summary)
    md_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return {"summary_json": str(json_path), "summary_markdown": str(md_path)}


# ---- frozen parameters --------------------------------------------------------------------------

@dataclass(frozen=True)
class FrozenVariant:
    variant_id: str
    config_sha256: str


@dataclass(frozen=True)
class FrozenParameters:
    path: Path
    sha256: str
    commit: str
    code_commit: str
    in_sample: tuple[date, date]
    out_of_sample: tuple[date, date]
    bindings: Mapping[str, str]
    initial_cash: Decimal
    random_runs: int
    random_seed: int
    variants: Mapping[str, FrozenVariant]  # by candidate, in `CANDIDATES` order


def load_frozen_parameters(path: Path | str, *, require_committed: bool = True) -> FrozenParameters:
    """Read and validate a frozen-parameters file. With `require_committed` (the only mode the holdout uses)
    the file must be tracked by git and have no staged or unstaged change."""
    path = Path(path)

    def invalid(message: str) -> Step7Error:
        return Step7Error("FROZEN_PARAMETERS_INVALID", f"{path}: {message}")

    try:
        raw = path.read_bytes()
        doc = json.loads(raw)
    except (OSError, ValueError) as exc:
        raise invalid(f"cannot read frozen parameters ({type(exc).__name__})") from None
    if not isinstance(doc, dict) or doc.get("schema") != FROZEN_SCHEMA or doc.get("strategy_id") != STRATEGY_KEY:
        raise invalid(f"not a {FROZEN_SCHEMA} document for {STRATEGY_KEY}")
    for key in BINDING_KEYS:
        if not _is_hex(doc.get(key), (64,)):
            raise invalid(f"{key} must be a lowercase SHA-256")
    if not _is_hex(doc.get("code_commit"), (40, 64)):
        raise invalid("code_commit must be a git commit id")
    windows: dict[str, tuple[date, date]] = {}
    for key in ("in_sample", "out_of_sample"):
        try:
            first, last = doc[key]
            windows[key] = (date.fromisoformat(first), date.fromisoformat(last))
        except (KeyError, TypeError, ValueError):
            raise invalid(f"{key} must be [start, end] ISO dates") from None
    in_sample, out_of_sample = windows["in_sample"], windows["out_of_sample"]
    if not IN_SAMPLE_START <= in_sample[0] < in_sample[1] <= IN_SAMPLE_END:
        raise invalid(f"in_sample must lie within {IN_SAMPLE_START}..{IN_SAMPLE_END}")
    if out_of_sample[0] != HOLDOUT_START or out_of_sample[1] < out_of_sample[0]:
        raise invalid(f"out_of_sample must start on {HOLDOUT_START} and not end before it")
    raw_variants = doc.get("variants")
    if not isinstance(raw_variants, dict) or not raw_variants or set(raw_variants) - set(CANDIDATES):
        raise invalid(f"variants must name at least one of {CANDIDATES}")
    variants: dict[str, FrozenVariant] = {}
    for candidate in CANDIDATES:
        if candidate not in raw_variants:
            continue
        entry = raw_variants[candidate]
        variant_id = entry.get("variant_id") if isinstance(entry, dict) else None
        spec = REGISTERED_VARIANTS.get(variant_id) if isinstance(variant_id, str) else None
        if variant_id is None or spec is None or spec.strategy_id != candidate:
            raise invalid(f"{candidate} needs a registered variant of its own")
        stated = (entry.get("parameters"), entry.get("atr_screen"), entry.get("entry_order"),
                  entry.get("screening_profile"))
        if stated != (dict(spec.parameters), spec.atr_screen, spec.entry_order, spec.screening_profile):
            raise invalid(f"{variant_id} states settings other than the registered ones")
        if not _is_hex(entry.get("config_sha256"), (64,)):
            raise invalid(f"{variant_id}: config_sha256 must be a lowercase SHA-256")
        variants[candidate] = FrozenVariant(variant_id, entry["config_sha256"])
    if doc.get("combined_book") != _combined_book(tuple(variants)):
        raise invalid("combined_book does not match the frozen variants' book definition")
    if doc.get("gate") != _jsonable(GATE_DOCUMENT):
        raise invalid("the recorded gate differs from the plan's gate")
    initial_cash = _dec(doc.get("initial_cash"))
    runs, seed = doc.get("random_runs"), doc.get("random_seed")
    if initial_cash is None or initial_cash <= 0:
        raise invalid("initial_cash must be a positive number")
    if type(runs) is not int or type(seed) is not int or runs < 1:
        raise invalid("random_runs and random_seed must be integers, with at least one run")
    commit = committed_revision(path) if require_committed else "uncommitted"
    return FrozenParameters(
        path=path, sha256=hashlib.sha256(raw).hexdigest(), commit=commit, code_commit=doc["code_commit"],
        in_sample=in_sample, out_of_sample=out_of_sample, bindings={key: doc[key] for key in BINDING_KEYS},
        initial_cash=initial_cash, random_runs=runs, random_seed=seed, variants=variants,
    )


def check_freeze(frozen_path: Path | str, *, code_root: Path = REPO_ROOT) -> FrozenParameters:
    """The holdout's checks that need no data: a committed frozen file and unchanged code."""
    frozen = load_frozen_parameters(frozen_path)
    require_code_unchanged(code_root, frozen.code_commit)
    return frozen


# ---- the book -----------------------------------------------------------------------------------

def _book_signals(legs: Sequence[_Candidate]) -> tuple[EntrySignal, ...]:
    """`SLOT_ORDER_RULE`: per signal session, the legs in order, each in its own rank order. Every signal
    carries its variant's entry order."""
    ranked = sorted(
        (
            (signal.data_as_of.date(), leg_index, rank, signal)
            for leg_index, leg in enumerate(legs) for rank, signal in enumerate(leg.signals)
            if signal.data_as_of is not None
        ),
        key=lambda item: item[:3],
    )
    return tuple(
        replace(
            strategy_signal_to_entry_signal(signal, entry_priority=priority),
            entry_order=legs[leg_index].spec.entry_order,
        )
        for priority, (_, leg_index, _, signal) in enumerate(ranked)
    )


def combined_random_entry_baseline(
    legs: Sequence[_Candidate], market: _Market, configuration: BacktestConfiguration,
    exit_flags: Mapping[str, frozenset[date]] | None, *, runs: int, seed: int,
) -> dict[str, Any]:
    """`random_entry_baseline` for the combined book: each run draws every leg's per-session signal count
    from that leg's own eligible set, with that leg's stop, exit and entry order, into one book with the
    strategy's slot order. A symbol is drawn at most once per session."""
    ordered = {s: market.bars[s] for s in configuration.symbols if s in market.bars}
    positions = {s: {bar.session_date: i for i, bar in enumerate(rows)} for s, rows in ordered.items()}
    provider = FixtureHistoricalDataProvider(ordered)
    history_start = warmup_start(market.start)
    counts: list[Counter] = [_session_signal_counts(leg.signals, leg.config.max_open_positions) for leg in legs]
    sessions = sorted({day for leg_counts in counts for day in leg_counts if market.start <= day <= market.end})
    pools: list[dict[date, tuple[str, ...]]] = [
        {
            day: tuple(
                s for s in (leg.random_universe[day].eligible if day in leg.random_universe else ())
                if day in positions.get(s, {}) and leg.eligible(day, s)
            )
            for day in sessions if leg_counts[day] > 0
        }
        for leg, leg_counts in zip(legs, counts)
    ]
    sharpes: list[Decimal] = []
    expectancies: list[Decimal] = []
    trade_counts: list[int] = []
    run_ids: list[str] = []
    stale_runs = 0
    specs: dict[tuple[int, date, str], Any] = {}

    def entry_spec(leg_index: int, session: date, symbol: str) -> Any:
        key = (leg_index, session, symbol)
        if key not in specs:
            specs[key] = _entry_spec(
                ordered[symbol], positions[symbol][session], "A", legs[leg_index].random_config,
            )
        return specs[key]

    for run_index in range(runs):
        run_seed = derive_run_seed(seed, run_index)
        entries: list[EntrySignal] = []
        for session in sessions:
            drawn: set[str] = set()
            for leg_index, (leg, leg_counts, pool) in enumerate(zip(legs, counts, pools)):
                taken = 0
                for symbol in sorted(pool.get(session, ()), key=lambda s: _pick_key(run_seed, session, s)):
                    if taken >= leg_counts[session]:
                        break
                    if symbol in drawn:
                        continue
                    spec = entry_spec(leg_index, session, symbol)
                    if spec is None:
                        continue
                    exit_rule = (
                        spec.signal_exit if leg.exit_flags is None
                        else SignalExitRule(kind=SIGNAL_EXIT_FLAGGED_SESSION)
                    )
                    entries.append(EntrySignal(
                        signal_id=f"random-{run_seed:016x}-{session.isoformat()}-{symbol}", symbol=symbol,
                        generated_after_session=session, limit_price=spec.limit,
                        quantity_hint=DEFAULT_QUANTITY_HINT, initial_stop_reference=spec.stop,
                        maximum_holding_sessions=leg.config.maximum_holding_days, signal_exit=exit_rule,
                        entry_priority=len(drawn), entry_order=leg.spec.entry_order,
                    ))
                    drawn.add(symbol)
                    taken += 1
        result = run_backtest(
            configuration=configuration, data_provider=provider, signals=tuple(entries),
            strategy_id=f"{STRATEGY_KEY}_random_entry", history_start=history_start, signal_exit_flags=exit_flags,
        )
        metrics = compute_strategy_metrics(result, tuple(entries))
        run_ids.append(result.backtest_run_id)
        trade_counts.append(metrics.number_of_trades)
        if missing_position_bar_count(result) > 0:
            stale_runs += 1
        sharpe = sharpe_ratio(daily_returns(equity_curve(result)))
        if metrics.number_of_trades > 0 and sharpe is not None and metrics.expectancy is not None:
            sharpes.append(sharpe)
            expectancies.append(metrics.expectancy)
    valid = stale_runs == 0  # as `random_entry_baseline`: a stale mark fails the gate closed
    return {
        "runs": runs, "seed": seed, "runs_with_trades": len(sharpes), "runs_with_stale_position_marks": stale_runs,
        "mean_trades_per_run": (Decimal(sum(trade_counts)) / runs).quantize(Decimal("0.000001")),
        "sharpe": {
            "p50": percentile(sharpes, 50) if valid else None, "p95": percentile(sharpes, 95) if valid else None,
        },
        "expectancy": {
            "p50": percentile(expectancies, 50) if valid else None,
            "p95": percentile(expectancies, 95) if valid else None,
        },
        "runs_digest": hashlib.sha256("|".join(run_ids).encode()).hexdigest(),
    }


def _run_book(market: _Market, legs: Sequence[_Candidate], *, random_runs: int, seed: int) -> dict[str, Any]:
    """One book of one or two candidate variants over the market's window, with its controls."""
    signals = _book_signals(legs)
    symbols = tuple(sorted({s for leg in legs for s in leg.symbols(market)}))
    configuration = replace(legs[0].engine_configuration(market), symbols=symbols)
    exit_flags = next((leg.exit_flags for leg in legs if leg.exit_flags is not None), None)
    history_start = warmup_start(market.start)
    result = run_backtest(
        configuration=configuration, data_provider=market.provider, signals=signals, strategy_id=STRATEGY_KEY,
        strategy_config_hash=hash_config({leg.variant_id: leg.config.configuration_hash for leg in legs}),
        run_context={
            "snapshot_hash": market.snapshot_hash, "configuration": "+".join(leg.variant_id for leg in legs),
            "profile_hash": profile_hash(legs[0].screening),
        },
        history_start=history_start, signal_exit_flags=exit_flags,
    )
    metrics = summarize_backtest(result, compute_strategy_metrics(result, signals))
    if len(legs) == 1:
        leg = legs[0]
        random_entry = random_entry_baseline(
            leg.random_universe, {s: market.bars[s] for s in configuration.symbols if s in market.bars},
            _session_signal_counts(leg.signals, leg.config.max_open_positions), runs=random_runs, seed=seed,
            config=configuration, strategy_config=leg.random_config, setup="A", history_start=history_start,
            eligible=leg.eligible, signal_exit_flags=leg.exit_flags,
        )
    else:
        random_entry = combined_random_entry_baseline(
            legs, market, configuration, exit_flags, runs=random_runs, seed=seed,
        )
    diagnostics = diagnostics_block(
        result, market.bars, seed=seed, entry_order="+".join(leg.spec.entry_order for leg in legs),
        sector_of=market.sectors,
    )
    return {"metrics": metrics, "random_entry": random_entry, "diagnostics": diagnostics}


# ---- the single holdout run ---------------------------------------------------------------------

def holdout_markdown(report: Mapping[str, Any]) -> str:
    metrics, gate, spy = report["metrics"], report["gate"], report["benchmark"]
    window = report["windows"]["out_of_sample"]
    lines = [
        "# volatile-swing v2 holdout", "", "Research output only; not financial advice.", "",
        f"- Book: {', '.join(f'`{v}`' for v in report['variants'].values())}",
        f"- Window: {window[0]} to {window[1]}",
        f"- Frozen file commit: `{report['frozen_parameters_commit']}`, code commit `{report['code_commit']}`",
        f"- Gate: **{gate['verdict']}** (failed: {', '.join(gate['failures']) or 'none'})",
        "",
        "| Trades | Expectancy | Sharpe | SPY Sharpe | Random p95 Sharpe | Max DD | Total return | Stale marks |",
        "|---|---|---|---|---|---|---|---|",
        f"| {metrics['trades']} | {_cell(metrics['expectancy'])} | {_cell(metrics['sharpe'])} "
        f"| {_cell(spy.get('sharpe'))} | {_cell(report['random_entry']['sharpe']['p95'])} "
        f"| {_cell(metrics['max_drawdown'])} | {_cell(metrics['total_return'])} "
        f"| {metrics['missing_position_bars']} |",
    ]
    if report["combined_book"]:
        lines += ["", f"Combined book. {report['combined_book']['slot_order']}"]
    lines += _diagnostics_markdown({"holdout": report["diagnostics"]})
    lines += ["", "## Caveats", ""] + [f"- {text}" for text in report["caveats"]]
    return "\n".join(lines) + "\n"


def run_holdout(
    *, frozen_path: Path | str, report_dir: Path | str, data_source: str, snapshot_path: Path | str,
    asset_meta_path: Path | str, earnings_csv_path: Path | str, sector_csv_path: Path | str,
    raw_snapshot_path: Path | str | None = None, strategy_config_path: Path | str | None = None,
    trials_path: Path | str = DEFAULT_TRIALS_PATH, benchmark: str = BENCHMARK,
    screening_paths: Mapping[str, Path | str] | None = None, code_root: Path = REPO_ROOT,
    env: Mapping[str, str] | None = None, now: datetime | None = None,
) -> dict[str, Any]:
    """The single holdout run. Variants, windows, equity and control seed come only from the committed frozen
    file; every input is checked against it before the ledger is touched, and every candidate is reserved
    before anything is published."""
    frozen = check_freeze(frozen_path, code_root=code_root)
    screening = _screening(screening_paths)
    configs: dict[str, Any] = {}
    for variant in frozen.variants.values():
        spec = require_registered(variant.variant_id)
        config = variant_strategy_config(variant.variant_id, strategy_config_path)
        actual = variant_config_sha256(
            variant.variant_id, config, screening[spec.screening_profile], frozen.initial_cash,
        )
        if actual != variant.config_sha256:
            raise Step7Error(
                "FROZEN_PARAMETERS_MISMATCH",
                f"the configuration of {variant.variant_id} (strategy settings, engine rules or screening "
                "profile) differs from the frozen one",
            )
        configs[variant.variant_id] = config
    window = frozen.out_of_sample
    market = _load_market(
        data_start=frozen.in_sample[0], window=window, initial_cash=frozen.initial_cash, data_source=data_source,
        snapshot_path=snapshot_path, raw_snapshot_path=raw_snapshot_path, asset_meta_path=asset_meta_path,
        earnings_csv_path=earnings_csv_path, sector_csv_path=sector_csv_path, benchmark=benchmark, env=env,
        now=now or datetime.now(timezone.utc),
    )
    for key in BINDING_KEYS:
        if market.bindings.get(key) != frozen.bindings[key]:
            raise Step7Error("FROZEN_PARAMETERS_MISMATCH", f"{key} differs from the frozen one")

    entries: dict[str, dict[str, Any]] = {}
    for candidate, variant in frozen.variants.items():
        run_id = hash_config({
            "candidate": candidate, "variant_id": variant.variant_id, "frozen_parameters_sha256": frozen.sha256,
            "frozen_parameters_commit": frozen.commit, "out_of_sample": _iso_pair(window),
        })
        entries[candidate] = {
            "run_id": run_id, "variant_id": variant.variant_id, "frozen_parameters_sha256": frozen.sha256,
            "frozen_parameters_commit": frozen.commit, "code_commit": frozen.code_commit,
            "config_sha256": variant.config_sha256,
        }
    to_commit = reserve_oos_runs(frozen.path, entries, strategy_key=STRATEGY_KEY)

    def record(variant: FrozenVariant, result_sha256: str | None, status: str, note: str) -> None:
        _append(trials_path, variant.variant_id, run_kind="holdout", window=window,
                config_sha256=variant.config_sha256, data_sha256=market.bindings, result_sha256=result_sha256,
                status=status, note=note, now=now)

    try:
        legs = [
            _prepare_candidate(
                market, variant.variant_id, configs[variant.variant_id],
                screening[require_registered(variant.variant_id).screening_profile],
            )
            for variant in frozen.variants.values()
        ]
        book = _run_book(market, legs, random_runs=frozen.random_runs, seed=frozen.random_seed)
        spy = spy_buy_and_hold(market.provider, window[0], window[1], symbol=market.benchmark)
        metrics = book["metrics"]
        gate = evaluate_gate(
            setup="+".join(leg.variant_id for leg in legs), trades=metrics["trades"],
            expectancy=metrics["expectancy"], sharpe=metrics["sharpe"], max_drawdown=metrics["max_drawdown"],
            spy_sharpe=spy.get("sharpe"), random_p95_sharpe=book["random_entry"]["sharpe"]["p95"],
            missing_position_bars=metrics["missing_position_bars"],
        )
        report = _jsonable({
            "strategy_id": STRATEGY_KEY, "windows": {"out_of_sample": _iso_pair(window)},
            "variants": {c: v.variant_id for c, v in frozen.variants.items()},
            "combined_book": _combined_book(tuple(frozen.variants)),
            "frozen_parameters_sha256": frozen.sha256, "frozen_parameters_commit": frozen.commit,
            "code_commit": frozen.code_commit, "bindings": dict(sorted(market.bindings.items())),
            "price_floor_basis": market.price_floor_basis, "sector_basis": SECTOR_BASIS, "benchmark": spy,
            "metrics": metrics, "random_entry": book["random_entry"], "gate": _gate_dict(gate),
            "diagnostics": book["diagnostics"], "caveats": list(CAVEATS),
        })
        directory = Path(report_dir)
        directory.mkdir(parents=True, exist_ok=True)
        json_path = directory / HOLDOUT_JSON_NAME
        md_path = directory / HOLDOUT_MARKDOWN_NAME
        write_json(json_path, report)
        md_path.write_text(holdout_markdown(report), encoding="utf-8")
        report_sha = hashlib.sha256(json_path.read_bytes()).hexdigest()
    except BaseException as exc:
        for variant in frozen.variants.values():
            record(variant, None, _failure_status(exc), type(exc).__name__)
        raise
    verdict = report["gate"]["verdict"]
    # The trial lines go first: a failure here leaves the runs pending, and the identical rerun completes them.
    for variant in frozen.variants.values():
        record(variant, report_sha, "complete", f"v2 holdout {verdict}")
    for candidate in to_commit:
        commit_oos_run(
            frozen.path, candidate, {**entries[candidate], "verdict": verdict, "report_sha256": report_sha},
            strategy_key=STRATEGY_KEY,
        )
    return {
        "mode": "backtest", "verdict": verdict, "variants": report["variants"], "trades": report["metrics"]["trades"],
        "frozen_parameters_commit": frozen.commit, "report_json": str(json_path), "report_markdown": str(md_path),
        "report_sha256": report_sha,
        "note": "Research output only; not financial advice. Record the result in plan section 6 and commit the "
                "ledger. A failure is recorded as a failure; no retuning on the holdout window.",
    }


# ---- command line (operator-run) ----------------------------------------------------------------

def _err(code: str, message: str) -> int:
    print(json.dumps({"error": {"code": code, "message": message}}, indent=2, sort_keys=True))
    return 2


def _parse(argv: Sequence[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="volatile_swing_v2",
        description="volatile-swing v2 sweep, freeze and holdout. Operator-run; research only, not financial advice.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    def inputs(p: argparse.ArgumentParser) -> None:
        p.add_argument("--snapshot", required=True)
        p.add_argument("--raw-snapshot", help="unadjusted snapshot (default: <snapshot stem>.raw<suffix>)")
        p.add_argument("--asset-csv", required=True)
        p.add_argument("--earnings-csv", required=True)
        p.add_argument("--strategy-config")
        p.add_argument("--data-source", choices=("alpaca", "fixture"), default="alpaca")
        p.add_argument("--trials-path", default=str(DEFAULT_TRIALS_PATH))
        p.add_argument("--report-dir", default=DEFAULT_REPORT_DIR)

    sweep = sub.add_parser("sweep", help="OPERATOR ONLY: in-sample sweep of the registered variants")
    inputs(sweep)
    sweep.add_argument("--sector-csv", help="required when a sector_reversal variant runs")
    sweep.add_argument("--variant", action="append", help="run only this variant id (repeatable; default: all 12)")
    sweep.add_argument("--in-sample-start", type=date.fromisoformat, default=IN_SAMPLE_START)
    sweep.add_argument("--in-sample-end", type=date.fromisoformat, default=IN_SAMPLE_END)
    sweep.add_argument("--freeze-date", type=date.fromisoformat, help="holdout end (default: the snapshot's end)")
    sweep.add_argument("--initial-cash", type=Decimal, default=Decimal("100000"))
    sweep.add_argument("--seed", type=int, default=DEFAULT_RANDOM_SEED)

    setup_b = sub.add_parser("setup-b-diagnostic", help="OPERATOR ONLY: v1 Setup B funnel, in sample")
    setup_b.add_argument("--snapshot", required=True)
    setup_b.add_argument("--raw-snapshot", help="unadjusted snapshot (default: <snapshot stem>.raw<suffix>)")
    setup_b.add_argument("--asset-csv", required=True)
    setup_b.add_argument("--earnings-csv", required=True)
    setup_b.add_argument("--strategy-config")
    setup_b.add_argument("--data-source", choices=("alpaca", "fixture"), default="alpaca")
    setup_b.add_argument("--report-dir", default=DEFAULT_REPORT_DIR)
    setup_b.add_argument("--in-sample-start", type=date.fromisoformat, default=IN_SAMPLE_START)
    setup_b.add_argument("--in-sample-end", type=date.fromisoformat, default=IN_SAMPLE_END)

    check = sub.add_parser("check-freeze", help="verify the frozen file is committed and the code unchanged")
    check.add_argument("--frozen-params", required=True)

    holdout = sub.add_parser("holdout", help="OPERATOR ONLY: the single holdout run")
    inputs(holdout)
    holdout.add_argument("--sector-csv", required=True)
    holdout.add_argument("--frozen-params", required=True)
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None, *, env: Mapping[str, str] | None = None) -> int:
    args = _parse(argv)
    try:
        if args.command == "check-freeze":
            frozen = check_freeze(args.frozen_params)
            print(json.dumps({
                "committed": True, "commit": frozen.commit, "sha256": frozen.sha256,
                "code_commit": frozen.code_commit,
                "variants": {c: v.variant_id for c, v in frozen.variants.items()},
                "windows": {"in_sample": _iso_pair(frozen.in_sample), "out_of_sample": _iso_pair(frozen.out_of_sample)},
            }, indent=2, sort_keys=True))
            return 0
        if args.command == "setup-b-diagnostic":
            print(json.dumps({"outputs": run_setup_b_diagnostic(
                in_sample=(args.in_sample_start, args.in_sample_end), report_dir=args.report_dir,
                data_source=args.data_source, snapshot_path=args.snapshot, raw_snapshot_path=args.raw_snapshot,
                asset_meta_path=args.asset_csv, earnings_csv_path=args.earnings_csv,
                strategy_config_path=args.strategy_config, env=env,
            )}, indent=2, sort_keys=True))
            return 0
        common: dict[str, Any] = dict(
            data_source=args.data_source, snapshot_path=args.snapshot, raw_snapshot_path=args.raw_snapshot,
            asset_meta_path=args.asset_csv, earnings_csv_path=args.earnings_csv, sector_csv_path=args.sector_csv,
            strategy_config_path=args.strategy_config, trials_path=args.trials_path, env=env,
        )
        if args.command == "sweep":
            summary = run_sweep(
                in_sample=(args.in_sample_start, args.in_sample_end), variants=args.variant,
                initial_cash=args.initial_cash, random_seed=args.seed, freeze_date=args.freeze_date, **common,
            )
            outputs = write_sweep_outputs(summary, args.report_dir)
            print(json.dumps({
                "result": summary["result"], "winners": summary["winners"],
                "template_refusal": summary["template_refusal"],
                "gates": {row["variant_id"]: row["gate"]["verdict"] for row in summary["variants"]},
                "outputs": outputs,
            }, indent=2, sort_keys=True))
            return 0
        outcome = run_holdout(frozen_path=args.frozen_params, report_dir=args.report_dir, **common)
        print(json.dumps(outcome, indent=2, sort_keys=True))
        return 0
    except Step7Error as exc:
        return _err(exc.code, str(exc))
    except BacktestError as exc:
        return _err("BACKTEST_ERROR", str(exc))
    except StrategyConfigError as exc:
        return _err("STRATEGY_CONFIG_ERROR", str(exc))
    except ScreeningConfigError as exc:
        return _err("SCREENING_CONFIG_ERROR", str(exc))
    except EarningsSurpriseError as exc:
        return _err("EARNINGS_CSV_ERROR", str(exc))


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
