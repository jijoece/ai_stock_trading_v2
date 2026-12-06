"""volatile_swing dedicated local paper book (docs/volatile-swing-plan.md Step 6A.3, D12 and D18).

Offline: handcrafted one-price-per-session bars written to temp snapshot files and signals inserted
directly into a temp database. No network, credential, broker or model call.
"""
from __future__ import annotations

import json
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

import pytest

from trading_research import cli
from trading_research.analysis.screener import ScreeningResult
from trading_research.backtesting.alpaca_history import fetch_snapshot, warmup_start, write_snapshot
from trading_research.backtesting.fixture_history import FIXTURE_PROVIDER
from trading_research.backtesting.models import BacktestError
from trading_research.backtesting.signal_replay import ReplayEvaluation
from trading_research.evaluation.market_calendar import add_trading_days, is_trading_day, regular_session_close
from trading_research.evidence_providers.models import PriceBar
from trading_research.forward_testing.candidates import build_signal_record
from trading_research.forward_testing.paper_cycle import run_strategy_paper_cycle
from trading_research.forward_testing.volatile_swing_candidates import DEFAULT_DB_PATH
from trading_research.forward_testing.volatile_swing_paper_cycle import (
    DEFAULT_PAPER_BOOKS_CONFIG_PATH,
    run_volatile_swing_paper_cycle,
)
from trading_research.paper_books import daily_risk, safety_pause
from trading_research.paper_books.config import load_paper_books_config
from trading_research.paper_books.strategy_bridge import (
    MINIMUM_PENDING_EXPIRY_MARKET_DAYS,
    OUTCOME_INTENT_CREATED_PENDING_FILL,
    OUTCOME_REJECTED_BY_RISK,
    OUTCOME_SKIPPED_STRATEGY_NOT_ENABLED,
    OUTCOME_SKIPPED_SYMBOL_HELD,
    StrategyBridgeError,
    validate_strategy_cycle_config,
)
from trading_research.research import experiment_policy as ep
from trading_research.storage import paper_books_repositories as pb_repo
from trading_research.storage.database import connect
from trading_research.storage.strategy_bridge_repositories import get_strategy_link
from trading_research.storage.strategy_signals_repositories import insert_strategy_signal
from trading_research.strategies.config import DEFAULT_STRATEGY_CONFIG_PATH, load_volatile_swing_config
from trading_research.strategies.contracts import StrategySignal, StrategyStatus
from trading_research.strategies.volatile_swing import position_size

BOOK = "BASELINE"
STRATEGY = "volatile_swing"
START_CASH = Decimal("25000")
DAY0 = date(2024, 6, 3)
STAGE_5 = "STAGE_5_LOCAL_PAPER_BOOK"
CONFIG_HASH = load_volatile_swing_config().configuration_hash


def _day(index: int) -> date:
    return add_trading_days(DAY0, index) if index else DAY0


def _strategies_yaml(tmp_path, *, stage=STAGE_5, mode="paper", name="strategies.yaml"):
    text = DEFAULT_STRATEGY_CONFIG_PATH.read_text()
    stage_line, entry = "activation_stage: STAGE_2_HISTORICAL_BACKTEST", "  volatile_swing:\n    mode: backtest"
    assert stage_line in text and entry in text
    text = text.replace(stage_line, f"activation_stage: {stage}", 1).replace(entry, f"  volatile_swing:\n    mode: {mode}")
    path = tmp_path / name
    path.write_text(text)
    return path


class _Prices:
    """One flat bar per session at the price the test set for that symbol and session."""

    def __init__(self, prices: dict[str, str], default: str) -> None:
        self.prices, self.default = prices, default

    def get_price_history(self, symbol, *, start, end, as_of, adjustment="raw"):
        close = Decimal(self.prices.get(symbol, self.default))
        days, day = [], start
        while day <= end:
            if is_trading_day(day):
                days.append(day)
            day += timedelta(days=1)
        return tuple(
            PriceBar(symbol=symbol, session_date=d, open=close, high=close, low=close, close=close,
                     volume=3_000_000, adjusted=adjustment != "raw", provider=FIXTURE_PROVIDER)
            for d in days
        )


class World:
    def __init__(self, tmp_path):
        self.tmp = tmp_path
        self.conn = connect(tmp_path / "volatile.sqlite3")
        self.strategies = _strategies_yaml(tmp_path)
        self.cfg = load_paper_books_config(DEFAULT_PAPER_BOOKS_CONFIG_PATH)
        self._snapshots = 0

    def signal(self, day: date, symbol: str, *, limit="100", stop="97", setup="A", factor=5.0,
               holding=5, strategy_id=STRATEGY, config_hash=CONFIG_HASH):
        close = regular_session_close(day)
        factor_name = "rsi2" if setup == "A" else "range_position"
        signal = StrategySignal(
            strategy_id=strategy_id, strategy_version="test-v1", symbol=symbol, signal_timestamp=close,
            data_as_of=close, status=StrategyStatus.ELIGIBLE, signal_strength=0.5,
            entry_reference=Decimal(limit), limit_reference=Decimal(limit), invalidation_price=Decimal(stop),
            initial_stop_reference=Decimal(stop), target_reference=None, expected_holding_period=holding,
            reason_codes=(f"setup:{setup}", "signal_exit:close_above_sma_5"), factor_values={factor_name: factor},
            data_quality="complete", configuration_hash=config_hash,
        )
        record = build_signal_record(
            ReplayEvaluation(session=day, signal=signal, screening=ScreeningResult(
                symbol=symbol, passed=True, gate_results=(), config_hash="p", config_version=1,
                screened_at=close.isoformat(),
            )),
            data_provider=FIXTURE_PROVIDER, snapshot_hash="s", screening_profile_hash="p",
            relative_strength_hash="r", input_hash=f"{symbol}:{day}:{limit}:{stop}",
        )
        insert_strategy_signal(self.conn, record, recorded_at=close.isoformat())
        self.conn.commit()

    def snapshot(self, day: date, symbols, prices: dict[str, str], default: str):
        self._snapshots += 1
        path = self.tmp / f"snapshot-{self._snapshots}.json"
        write_snapshot(path, fetch_snapshot(
            _Prices(prices, default), symbols=tuple(symbols), start=warmup_start(day), end=day, adjustment="split",
            as_of=datetime(day.year, day.month, day.day, 23, 59, 59, tzinfo=timezone.utc), provider=FIXTURE_PROVIDER,
        ))
        return path

    def cycle(self, day: date, *, prices: dict[str, str] | None = None, default="99.8", cfg=None, strategies=None):
        symbols = {r["symbol"] for r in self.conn.execute("SELECT symbol FROM strategy_signals").fetchall()}
        symbols |= {p["symbol"] for p in pb_repo.list_positions(self.conn, BOOK, open_only=True)}
        path = self.snapshot(day, sorted(symbols or {"SPY"}), prices or {}, default)
        return run_volatile_swing_paper_cycle(
            as_of=day, data_source="fixture", snapshot_path=path, conn=self.conn, cfg=cfg or self.cfg,
            strategy_config_path=strategies or self.strategies, env={},
            now=regular_session_close(day) + timedelta(hours=1),
        )

    def seed(self):
        """The first session of a new book only records the daily-loss baseline."""
        report = self.cycle(DAY0)
        assert "start-of-day equity baseline" in report["error"]

    def positions(self):
        return {p["symbol"]: Decimal(p["quantity"]) for p in pb_repo.list_positions(self.conn, BOOK, open_only=True)}

    def buys(self):
        return {o["symbol"]: o for o in pb_repo.list_order_intents(self.conn, BOOK) if o["side"] == "BUY"}


@pytest.fixture()
def world(tmp_path):
    return World(tmp_path)


def _outcomes(report) -> dict[str, str]:
    return {o["symbol"]: o["outcome"] for o in report["entries"]["outcomes"]}


def _reasons(report, symbol) -> list[str]:
    return next(o["reasons"] for o in report["entries"]["outcomes"] if o["symbol"] == symbol)


def _decision(report, symbol) -> str | None:
    return next((d["decision"] for d in report["lifecycle"]["exit_decisions"] if d["symbol"] == symbol), None)


# ---- the dedicated config -----------------------------------------------------------------------

def test_the_dedicated_config_loads_through_the_fail_closed_loader_with_the_decided_values():
    cfg = load_paper_books_config(DEFAULT_PAPER_BOOKS_CONFIG_PATH)
    assert DEFAULT_PAPER_BOOKS_CONFIG_PATH.name == "paper_books.volatile_swing.yaml"
    assert DEFAULT_DB_PATH.name == "volatile-swing-paper.sqlite3"
    assert validate_strategy_cycle_config(cfg, ep.BASELINE_ONLY) == BOOK
    assert cfg.enabled and cfg.baseline.enabled and not cfg.enhanced.enabled
    assert cfg.baseline.starting_cash_usd == START_CASH
    assert cfg.execution.provider == "local_simulated"
    assert not cfg.execution.allow_live_broker and not cfg.execution.allow_external_paper_broker
    assert not cfg.external_broker.enabled and not cfg.external_broker.allow_order_submission
    assert not cfg.recurring.enabled and not cfg.scheduled_integration.enabled and not cfg.soak_campaign.enabled
    risk = cfg.risk
    assert risk.max_open_positions == 6
    assert risk.max_position_weight == risk.max_symbol_concentration_weight == Decimal("0.10")
    assert risk.allocation.max_risk_per_trade_fraction == Decimal("0.0075")
    assert risk.max_drawdown_fraction == Decimal("0.10") and risk.drawdown_action == "PAUSE_NEW_ENTRIES"
    assert risk.max_daily_loss_fraction == Decimal("0.03")
    assert risk.require_reconciled_risk_state
    # the daily-loss and drawdown breakers are only authoritative when the key is in the file
    assert "max_daily_loss_fraction" in cfg.raw["paper_books"]["risk"]
    life = cfg.lifecycle
    assert life.enabled and life.exits.enabled
    assert not (life.trailing_stop.enabled or life.breakeven.enabled or life.partial_profit.enabled or life.atr.enabled)
    assert life.pending_orders.expire_after_market_days >= MINIMUM_PENDING_EXPIRY_MARKET_DAYS


# ---- sizing, slots and order --------------------------------------------------------------------

@pytest.mark.parametrize("limit, stop", [
    ("100", "97"),          # the 10% position cap binds
    ("100", "80"),          # the 0.75% risk budget binds
    ("50", "44.0001"),      # a four-decimal stop is not re-rounded to the cent
    ("100", "68.7501"),     # a stop where cent rounding would lose a share
    ("37.1234", "29.9876"),
])
def test_quantity_equals_the_backtests_position_size(world, limit, stop):
    world.seed()
    world.signal(_day(1), "AAA", limit=limit, stop=stop)
    report = world.cycle(_day(1), default=limit)
    assert _outcomes(report) == {"AAA": OUTCOME_INTENT_CREATED_PENDING_FILL}
    expected = position_size(START_CASH, Decimal(limit), Decimal(stop))
    assert expected > 0
    assert Decimal(world.buys()["AAA"]["quantity"]) == expected


@pytest.mark.parametrize("limit, stop", [("3000", "2700"), ("1000", "700")])
def test_a_signal_that_fits_less_than_one_share_is_skipped(world, limit, stop):
    assert position_size(START_CASH, Decimal(limit), Decimal(stop)) == 0
    world.seed()
    world.signal(_day(1), "AAA", limit=limit, stop=stop)
    report = world.cycle(_day(1), default=limit)
    assert _outcomes(report) == {"AAA": OUTCOME_REJECTED_BY_RISK}
    assert world.buys() == {}


def test_six_slots_are_filled_in_the_scanners_order_counting_pending_entries(world):
    world.seed()
    day = _day(1)
    # Setup A first, lowest RSI(2) first; then setup B closest to the range bottom; ties by symbol.
    for symbol, setup, factor in (
        ("BBB", "B", 0.01), ("BBA", "B", 0.15), ("AAD", "A", 9.0), ("AAC", "A", 2.0), ("AAB", "A", 2.0),
        ("AAA", "A", 14.0), ("BBC", "B", 0.05), ("BBD", "B", 0.19),
    ):
        world.signal(day, symbol, setup=setup, factor=factor)
    report = world.cycle(day)
    assert [o["symbol"] for o in report["entries"]["outcomes"]] == [
        "AAB", "AAC", "AAD", "AAA", "BBB", "BBC", "BBA", "BBD",
    ]
    assert set(world.buys()) == {"AAB", "AAC", "AAD", "AAA", "BBB", "BBC"}
    for symbol in ("BBA", "BBD"):
        assert "REJECTED_MAX_OPEN_POSITIONS" in _reasons(report, symbol)

    # filled positions keep the slots on the next session
    world.signal(_day(2), "CCC")
    report = world.cycle(_day(2))
    assert len(world.positions()) == 6
    assert "REJECTED_MAX_OPEN_POSITIONS" in _reasons(report, "CCC")


def test_a_symbol_already_held_or_pending_gets_no_second_entry(world):
    world.seed()
    world.signal(_day(1), "AAA", stop="80")
    world.cycle(_day(1))
    world.signal(_day(2), "AAA", stop="81")
    report = world.cycle(_day(2), default="101")  # above the limit: the first entry is still pending
    assert _outcomes(report) == {"AAA": OUTCOME_SKIPPED_SYMBOL_HELD}
    world.signal(_day(3), "BBB", stop="80")
    world.cycle(_day(3))
    world.cycle(_day(4))
    assert set(world.positions()) == {"BBB"}
    world.signal(_day(5), "BBB", stop="82")
    assert _outcomes(world.cycle(_day(5))) == {"BBB": OUTCOME_SKIPPED_SYMBOL_HELD}
    assert len([o for o in pb_repo.list_order_intents(world.conn, BOOK) if o["symbol"] == "BBB"]) == 1


def test_a_filled_entry_keeps_the_signals_stop_and_holding_period(world):
    world.seed()
    world.signal(_day(1), "AAA", stop="96.1234")
    world.cycle(_day(1))
    world.cycle(_day(2))
    order = world.buys()["AAA"]
    assert order["status"] == "FILLED"
    link = get_strategy_link(world.conn, BOOK, order["paper_order_intent_id"])
    assert link is not None
    assert (link.strategy_id, link.strategy_stop, link.allocation_stop) == (STRATEGY, "96.1234", "96.1234")
    assert link.expected_holding_period == 5 and link.strategy_target is None


# ---- separation from the other strategies -------------------------------------------------------

def test_only_current_configuration_volatile_swing_rows_are_processed(world):
    world.seed()
    day = _day(1)
    world.signal(day, "AAA")
    world.signal(day, "MMM", strategy_id="momentum_breakout")
    world.signal(day, "OLD", config_hash="an-earlier-configuration")
    report = world.cycle(day)
    assert _outcomes(report) == {"AAA": OUTCOME_INTENT_CREATED_PENDING_FILL}
    assert report["entries"]["signals"] == 1
    assert report["entries"]["signals_from_other_configurations"] == 1
    assert set(world.buys()) == {"AAA"}


@pytest.mark.parametrize("mode", ["shadow", "backtest"])
def test_a_strategy_not_in_paper_mode_creates_no_intent(world, mode):
    world.seed()
    world.signal(_day(1), "AAA")
    strategies = _strategies_yaml(world.tmp, mode=mode, name="other-mode.yaml")
    report = world.cycle(_day(1), strategies=strategies)
    assert _outcomes(report) == {"AAA": OUTCOME_SKIPPED_STRATEGY_NOT_ENABLED}
    assert world.buys() == {}


def test_the_cycle_refuses_below_stage_5(world):
    strategies = _strategies_yaml(world.tmp, stage="STAGE_4_SHADOW_RECOMMENDATION_TRACKING", mode="shadow", name="s4.yaml")
    with pytest.raises(BacktestError, match="STAGE_5"):
        world.cycle(DAY0, strategies=strategies)
    assert pb_repo.load_book(world.conn, BOOK) is None


def _generic_config():
    """The shipped generic paper-books config, opened up the way an operator would for stage 5."""
    cfg = load_paper_books_config()
    return replace(
        cfg, enabled=True,
        lifecycle=replace(
            cfg.lifecycle, enabled=True, exits=replace(cfg.lifecycle.exits, enabled=True),
            pending_orders=replace(cfg.lifecycle.pending_orders, expire_after_market_days=2),
        ),
    )


def _generic_cycle(world, day, *, strategy_id=None):
    symbols = {r["symbol"] for r in world.conn.execute("SELECT symbol FROM strategy_signals").fetchall()}
    path = world.snapshot(day, sorted(symbols), {}, "99.8")
    return run_strategy_paper_cycle(
        as_of=day, data_source="fixture", snapshot_path=path, conn=world.conn, cfg=_generic_config(),
        strategy_id=strategy_id, strategy_config_path=world.strategies, env={},
        now=regular_session_close(day) + timedelta(hours=1),
    )


def test_the_generic_cycle_never_picks_up_volatile_swing_rows(world):
    world.signal(_day(1), "AAA")
    world.signal(_day(1), "MMM", strategy_id="momentum_breakout")
    _generic_cycle(world, DAY0)
    report = _generic_cycle(world, _day(1))
    assert report["entries"]["signals"] == 1
    assert [o["strategy_id"] for o in report["entries"]["outcomes"]] == ["momentum_breakout"]
    with pytest.raises(BacktestError, match="own paper book"):
        _generic_cycle(world, _day(1), strategy_id=STRATEGY)


def test_the_generic_cycle_refuses_the_volatile_swing_book(world):
    world.seed()
    world.signal(_day(1), "AAA")
    world.cycle(_day(1))
    before = len(pb_repo.list_lifecycle_runs(world.conn))
    with pytest.raises(BacktestError, match="own paper book"):
        _generic_cycle(world, _day(2))
    assert len(pb_repo.list_lifecycle_runs(world.conn)) == before


def test_the_volatile_swing_cycle_refuses_another_strategies_book(world):
    world.signal(_day(1), "MMM", strategy_id="momentum_breakout")
    _generic_cycle(world, DAY0)
    before = len(pb_repo.list_lifecycle_runs(world.conn))
    # opened by the generic config with a different starting capital
    with pytest.raises(BacktestError, match="dedicated"):
        world.cycle(_day(1))
    assert len(pb_repo.list_lifecycle_runs(world.conn)) == before


def test_the_volatile_swing_cycle_refuses_a_book_holding_foreign_entries(world):
    generic = _generic_config()
    same_cash = replace(generic, baseline=replace(generic.baseline, starting_cash_usd=START_CASH))
    world.signal(_day(1), "MMM", strategy_id="momentum_breakout")
    for day in (DAY0, _day(1)):
        run_strategy_paper_cycle(
            as_of=day, data_source="fixture", snapshot_path=world.snapshot(day, ["MMM"], {}, "99.8"),
            conn=world.conn, cfg=same_cash, strategy_config_path=world.strategies, env={},
            now=regular_session_close(day) + timedelta(hours=1),
        )
    assert set(world.buys()) == {"MMM"}
    with pytest.raises(BacktestError, match="dedicated"):
        world.cycle(_day(2))


def test_an_unreadable_signal_row_does_not_stop_the_sessions_exits(world):
    world.seed()
    world.signal(_day(1), "AAA")
    world.cycle(_day(1))
    world.cycle(_day(2))
    world.signal(_day(3), "BBB")
    # signals are append-only; drop the guard in this temp database to forge a row that fails its identity check
    for row in world.conn.execute(
        "SELECT name FROM sqlite_master WHERE type = 'trigger' AND tbl_name = 'strategy_signals'"
    ).fetchall():
        world.conn.execute(f"DROP TRIGGER {row['name']}")
    world.conn.execute("UPDATE strategy_signals SET limit_reference = '101' WHERE symbol = 'BBB'")
    world.conn.commit()
    with pytest.raises(StrategyBridgeError, match="does not reproduce"):
        world.cycle(_day(3), prices={"AAA": "96"})
    decision = world.conn.execute(
        "SELECT decision FROM paper_book_exit_decisions WHERE symbol = 'AAA' ORDER BY as_of DESC LIMIT 1"
    ).fetchone()
    assert decision["decision"] == "EXIT_STOP_LOSS"
    assert "BBB" not in world.buys()


# ---- D18 breaker --------------------------------------------------------------------------------

def _drive_to_drawdown(world):
    """Four rounds of five stop-outs, each under the 3% daily-loss limit, beside one long-held position.

    Returns the index of the session whose lifecycle sees the 10% drawdown."""
    world.seed()
    index = 1
    world.signal(_day(index), "KEEP", holding=60)
    gapped: dict[str, str] = {}
    for round_number in range(4):
        names = [f"R{round_number}{n}" for n in "ABCDE"]
        for name in names:
            world.signal(_day(index), name)
        report = world.cycle(_day(index), prices=gapped)      # new intents
        assert report["lifecycle"]["failure_reasons"] == []
        created = [s for s, o in _outcomes(report).items() if o == OUTCOME_INTENT_CREATED_PENDING_FILL]
        assert set(names) <= set(created)
        world.cycle(_day(index + 1), prices=gapped)           # fills
        assert set(names) <= set(world.positions())
        assert not safety_pause.is_paused(world.conn, BOOK)
        gap = {name: "94.4" for name in names}
        if round_number == 3:
            return index + 2, names, gapped, gap
        report = world.cycle(_day(index + 2), prices={**gapped, **gap})  # stops sell in the same run
        assert {_decision(report, name) for name in names} == {"EXIT_STOP_LOSS"}
        assert report["lifecycle"]["exit_orders_filled"] >= len(names)
        gapped = {**gapped, **{name: "94.6" for name in names}}
        index += 3
    raise AssertionError("unreachable")


def test_a_ten_percent_drawdown_blocks_entries_while_stops_work_and_resume_reenables_them(world):
    index, names, gapped, gap = _drive_to_drawdown(world)
    world.signal(_day(index), "NEW1")
    report = world.cycle(_day(index), prices={**gapped, **gap})
    state = pb_repo.latest_book_safety_event(world.conn, BOOK)
    assert state is not None
    assert (state["state"], state["reason_code"]) == ("PAUSED", "RISK_REJECTED_DRAWDOWN_LIMIT")
    risk = pb_repo.latest_daily_risk_state(world.conn, BOOK)
    assert risk is not None
    assert Decimal(risk["current_drawdown_fraction"]) <= Decimal("-0.10")
    assert Decimal(risk["daily_loss_fraction"]) > Decimal("-0.03")  # the drawdown alone tripped it
    assert _outcomes(report)["NEW1"] == OUTCOME_REJECTED_BY_RISK
    assert "NEW1" not in world.buys()
    assert {_decision(report, name) for name in names} == {"EXIT_STOP_LOSS"}
    gapped = {**gapped, **{name: "94.6" for name in names}}

    # a position held through the breaker still exits on its own stop
    world.signal(_day(index + 1), "NEW2")
    report = world.cycle(_day(index + 1), prices={**gapped, "KEEP": "96"})
    assert _decision(report, "KEEP") == "EXIT_STOP_LOSS"
    assert _outcomes(report)["NEW2"] == OUTCOME_REJECTED_BY_RISK
    report = world.cycle(_day(index + 2), prices={**gapped, "KEEP": "96.5"})
    assert report["lifecycle"]["exit_orders_created"] == 0  # the stop sold in the run that saw it
    assert world.positions() == {}
    assert safety_pause.is_paused(world.conn, BOOK)

    safety_pause.resume(
        world.conn, book_id=BOOK, operator="operator", reason="reviewed the drawdown",
        at=regular_session_close(_day(index + 2)) + timedelta(hours=2),
    )
    world.signal(_day(index + 3), "NEW3")
    report = world.cycle(_day(index + 3), prices=gapped)
    assert report["lifecycle"]["failure_reasons"] == []
    assert _outcomes(report) == {"NEW3": OUTCOME_INTENT_CREATED_PENDING_FILL}
    assert not safety_pause.is_paused(world.conn, BOOK)
    risk = pb_repo.latest_daily_risk_state(world.conn, BOOK)
    assert risk is not None
    assert Decimal(risk["current_drawdown_fraction"]) > Decimal("-0.01")  # measured from the resumed equity


def _snapshot_equity(conn, at: datetime, equity: str):
    from trading_research.paper_books import cash_ledger, valuation
    from trading_research.paper_books.models import CASH_EVENT_FEE, CashLedgerEntry

    previous = cash_ledger.settled_cash(conn, BOOK)
    key = f"test:{at.isoformat()}"
    pb_repo.save_cash_ledger_entry(conn, CashLedgerEntry(
        book_id=BOOK, ledger_entry_id=key, event_type=CASH_EVENT_FEE,
        amount_usd=Decimal(equity) - previous, event_timestamp=at, idempotency_key=key,
    ))
    valuation.build_portfolio_snapshot(conn, BOOK, at, price_provider=None, maximum_price_age_seconds=900)


def _drawdown(conn, at: datetime, *, rebase: bool) -> Decimal:
    state = daily_risk.calculate_and_persist_daily_risk_state(
        conn, book_id=BOOK, market_date=at.date(), as_of=at, config_hash="h", require_reconciled=False,
        resume_rebases_peak_at_drawdown=Decimal("0.10") if rebase else None,
    )
    return state.current_drawdown_fraction


def test_only_a_resume_that_clears_a_breach_rebases_the_peak(world):
    from trading_research.paper_books import cash_ledger

    at = [regular_session_close(_day(n)) for n in range(8)]
    cash_ledger.open_book(world.conn, book_id=BOOK, starting_cash_usd=START_CASH, config_hash="h", clock=lambda: at[0])
    _snapshot_equity(world.conn, at[0], "25000")
    _snapshot_equity(world.conn, at[1], "23750")  # -5%
    safety_pause.pause_for_risk_state(
        world.conn, book_id=BOOK, reason_code="RISK_REJECTED_DAILY_LOSS_LIMIT", risk_state_id="a", reason="x", at=at[1],
    )
    safety_pause.resume(world.conn, book_id=BOOK, operator="op", reason="daily loss", at=at[1] + timedelta(hours=1))
    _snapshot_equity(world.conn, at[2], "22000")  # -12% from the original peak, which still counts
    assert _drawdown(world.conn, at[2], rebase=True) == Decimal("-0.12")

    safety_pause.pause_for_risk_state(
        world.conn, book_id=BOOK, reason_code="RISK_REJECTED_DRAWDOWN_LIMIT", risk_state_id="b", reason="x", at=at[2],
    )
    safety_pause.resume(world.conn, book_id=BOOK, operator="op", reason="drawdown", at=at[2] + timedelta(hours=1))
    _snapshot_equity(world.conn, at[3], "21780")
    assert _drawdown(world.conn, at[3], rebase=True) == Decimal("-0.01")
    # every other book keeps the lifetime peak
    assert _drawdown(world.conn, at[3], rebase=False) == Decimal("-0.1288")
    # a session before the resume is not affected by it
    assert _drawdown(world.conn, at[2], rebase=True) == Decimal("-0.12")
    # a further 10% fall from the resumed equity breaches again
    _snapshot_equity(world.conn, at[4], "19800")
    assert _drawdown(world.conn, at[4], rebase=True) == Decimal("-0.1")


# ---- CLI ----------------------------------------------------------------------------------------

def test_the_cli_fails_closed_on_the_committed_strategy_config(tmp_path, capsys):
    code = cli.main([
        "volatile-swing-paper-cycle", "--as-of", DAY0.isoformat(), "--data-source", "fixture",
        "--db", str(tmp_path / "cli.sqlite3"),
    ])
    assert code == 2
    assert "STAGE_5" in json.loads(capsys.readouterr().out)["error"]["message"]
