"""volatile_swing exits in the paper lifecycle match the backtest (plan Step 6A.4, D9).

Offline: handcrafted OHLC paths written to temp snapshot files; the same snapshot bars and the same signal drive
the backtest engine and, session by session, the paper cycle. No network, credential, broker or model call.
"""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

import pytest

from trading_research.analysis.screener import ScreeningResult
from trading_research.backtesting.alpaca_history import (
    AlpacaHistoricalDataProvider,
    fetch_snapshot,
    warmup_start,
    write_snapshot,
)
from trading_research.backtesting.fixture_history import FIXTURE_PROVIDER
from trading_research.backtesting.signal_replay import ReplayEvaluation
from trading_research.evaluation.market_calendar import add_trading_days, is_trading_day, regular_session_close
from trading_research.evidence_providers.models import PriceBar
from trading_research.forward_testing.candidates import build_signal_record
from trading_research.forward_testing.volatile_swing_paper_cycle import (
    DEFAULT_PAPER_BOOKS_CONFIG_PATH,
    run_volatile_swing_paper_cycle,
)
from trading_research.paper_books.config import load_paper_books_config
from trading_research.paper_books.lifecycle import run_paper_book_lifecycle
from trading_research.storage import paper_books_repositories as pb_repo
from trading_research.storage.database import connect
from trading_research.storage.strategy_signals_repositories import insert_strategy_signal
from trading_research.strategies.backtest_adapter import run_strategy_backtest
from trading_research.strategies.config import DEFAULT_STRATEGY_CONFIG_PATH, load_volatile_swing_config
from trading_research.strategies.contracts import StrategySignal, StrategyStatus
from trading_research.strategies.volatile_swing import volatile_swing_backtest_configuration

BOOK = "BASELINE"
SYMBOL = "AAA"
CFG = load_volatile_swing_config()
SIGNAL_DAY = date(2024, 6, 3)


def _day(index: int) -> date:
    """Session 0 is the signal session; session 1 is the entry session."""
    return add_trading_days(SIGNAL_DAY, index) if index else SIGNAL_DAY


# (open, high, low, close). Every session up to the signal session is `_FLAT`, so ATR is positive.
_FLAT = ("100", "101", "99", "100")
_ENTRY = ("99.5", "100", "99", "99.5")


def _quiet(close: str) -> tuple[str, str, str, str]:
    value = Decimal(close)
    return close, str(value + Decimal("0.5")), str(value - Decimal("0.5")), close


class _Path:
    def __init__(self, path: list[tuple[str, str, str, str]]) -> None:
        self.bars = {_day(n): ohlc for n, ohlc in enumerate(path, start=1)}

    def get_price_history(self, symbol, *, start, end, as_of, adjustment="raw"):
        bars, day = [], start
        while day <= end:
            if is_trading_day(day):
                o, h, low, c = (Decimal(v) for v in self.bars.get(day, _FLAT))
                bars.append(PriceBar(symbol=symbol, session_date=day, open=o, high=h, low=low, close=c,
                                     volume=3_000_000, adjusted=adjustment != "raw", provider=FIXTURE_PROVIDER))
            day += timedelta(days=1)
        return tuple(bars)


def _snapshot(source: _Path, last: date, symbols=(SYMBOL,)):
    return fetch_snapshot(
        source, symbols=symbols, start=warmup_start(last), end=last, adjustment="split",
        as_of=datetime(last.year, last.month, last.day, 23, 59, 59, tzinfo=timezone.utc), provider=FIXTURE_PROVIDER,
    )


def _signal(setup: str = "A", *, stop: str = "94", exit_level: float | None = None, limit: str = "100") -> StrategySignal:
    close = regular_session_close(SIGNAL_DAY)
    if setup == "A":
        codes = ("setup:A", "signal_exit:close_above_sma_5")
        factors = {"rsi2": 5.0}
    else:
        codes = ("setup:B", "signal_exit:range_midpoint")
        factors = {"range_position": 0.1, "exit_level": exit_level}
    return StrategySignal(
        strategy_id="volatile_swing", strategy_version="test-v1", symbol=SYMBOL, signal_timestamp=close,
        data_as_of=close, status=StrategyStatus.ELIGIBLE, signal_strength=0.5,
        entry_reference=Decimal(limit), limit_reference=Decimal(limit), invalidation_price=Decimal(stop),
        initial_stop_reference=Decimal(stop), target_reference=None, expected_holding_period=5,
        reason_codes=codes, factor_values=factors, data_quality="complete",
        configuration_hash=CFG.configuration_hash,
    )


class _Paper:
    def __init__(self, tmp_path, signal: StrategySignal, source: _Path) -> None:
        self.tmp, self.source = tmp_path, source
        self.conn = connect(tmp_path / "volatile.sqlite3")
        self.cfg = load_paper_books_config(DEFAULT_PAPER_BOOKS_CONFIG_PATH)
        text = DEFAULT_STRATEGY_CONFIG_PATH.read_text()
        stage, entry = "activation_stage: STAGE_2_HISTORICAL_BACKTEST", "  volatile_swing:\n    mode: backtest"
        assert stage in text and entry in text
        self.strategies = tmp_path / "strategies.yaml"
        self.strategies.write_text(
            text.replace(stage, "activation_stage: STAGE_5_LOCAL_PAPER_BOOK", 1)
            .replace(entry, "  volatile_swing:\n    mode: paper")
        )
        record = build_signal_record(
            ReplayEvaluation(session=SIGNAL_DAY, signal=signal, screening=ScreeningResult(
                symbol=SYMBOL, passed=True, gate_results=(), config_hash="p", config_version=1,
                screened_at=regular_session_close(SIGNAL_DAY).isoformat(),
            )),
            data_provider=FIXTURE_PROVIDER, snapshot_hash="s", screening_profile_hash="p",
            relative_strength_hash="r", input_hash="i",
        )
        insert_strategy_signal(self.conn, record, recorded_at=regular_session_close(SIGNAL_DAY).isoformat())
        self.conn.commit()
        self.reports: dict[int, dict] = {}
        self._snapshots = 0

    def cycle(self, index: int) -> dict:
        self._snapshots += 1
        path = self.tmp / f"snapshot-{self._snapshots}.json"
        write_snapshot(path, _snapshot(self.source, _day(index)))
        report = run_volatile_swing_paper_cycle(
            as_of=_day(index), data_source="fixture", snapshot_path=path, conn=self.conn, cfg=self.cfg,
            strategy_config_path=self.strategies, env={}, now=regular_session_close(_day(index)) + timedelta(hours=1),
        )
        self.reports[index] = report
        return report

    def start(self) -> None:
        """Session -1 records the daily-loss baseline; session 0 turns the signal into a pending entry."""
        self._snapshots += 1
        previous = SIGNAL_DAY - timedelta(days=3)  # the Friday before the signal Monday
        path = self.tmp / "snapshot-seed.json"
        write_snapshot(path, _snapshot(self.source, previous))
        run_volatile_swing_paper_cycle(
            as_of=previous, data_source="fixture", snapshot_path=path, conn=self.conn, cfg=self.cfg,
            strategy_config_path=self.strategies, env={}, now=regular_session_close(previous) + timedelta(hours=1),
        )
        report = self.cycle(0)
        assert report["entries"]["outcome_counts"] == {"INTENT_CREATED_PENDING_FILL": 1}, report

    def fills(self, side: str) -> list[dict]:
        return [f for f in pb_repo.list_fills(self.conn, BOOK) if f["side"] == side]

    def held(self) -> bool:
        return bool(pb_repo.list_positions(self.conn, BOOK, open_only=True))

    def run_until_flat(self, last: int) -> None:
        for index in range(1, last + 1):
            report = self.cycle(index)
            assert report["lifecycle"]["failure_reasons"] == [], report
            if self.fills("BUY") and not self.held():
                return

    def exit_decision(self) -> dict:
        [fill] = self.fills("SELL")
        order = pb_repo.load_order_intent(self.conn, BOOK, fill["paper_order_intent_id"])
        assert order is not None
        decision = pb_repo.load_exit_decision(self.conn, order["recommendation_id"])
        assert decision is not None
        return decision


def _backtest(signal: StrategySignal, source: _Path, last: int):
    snapshot = _snapshot(source, _day(last))
    configuration = volatile_swing_backtest_configuration(
        CFG, start_date=_day(1), end_date=_day(last), symbols=(SYMBOL,), initial_cash=Decimal("25000"),
    )
    result = run_strategy_backtest(
        strategy_id="volatile_swing", signals=(signal,), configuration=configuration,
        data_provider=AlpacaHistoricalDataProvider(snapshot), history_start=warmup_start(_day(1)),
    ).backtest_result
    [buy] = [f for f in result.fills if f.side == "BUY"]
    [sell] = [f for f in result.fills if f.side == "SELL"]
    return buy, sell


# name: (setup, exit_level, bars from the entry session on, expected exit session, expected reason)
SCENARIOS = {
    # the entry session's low is under the stop: neither the backtest nor the paper book acts on it
    "stop_gap": ("A", None, [("99.5", "100", "93", "99.5"), ("93", "93.5", "92", "93")], 2, "STOP_GAP"),
    "stop_intraday": ("A", None, [_ENTRY, ("99", "99.5", "93.5", "98")], 2, "HARD_OR_TRAILING_STOP"),
    "signal_sma": ("A", None, [_ENTRY, _quiet("99.4"), _quiet("102"), _quiet("101.5")], 4, "SIGNAL_EXIT"),
    "signal_on_entry_close": ("B", 99.4, [_ENTRY, _quiet("99.1")], 2, "SIGNAL_EXIT"),
    "signal_level": ("B", 101.0, [_ENTRY, _quiet("100.9"), _quiet("101"), _quiet("100.2")], 4, "SIGNAL_EXIT"),
    "time_stop": (
        "A", None,
        [_ENTRY, _quiet("99.4"), _quiet("99.3"), _quiet("99.2"), _quiet("99.1"), _quiet("99")],
        6, "MAXIMUM_HOLDING_PERIOD",
    ),
    "gap_below_stop_beats_pending_signal": (
        "A", None, [_ENTRY, _quiet("102"), ("90", "91", "89", "90")], 3, "STOP_GAP",
    ),
    "intraday_stop_beats_pending_signal": (
        "A", None, [_ENTRY, _quiet("102"), ("100", "100.5", "93", "99")], 3, "HARD_OR_TRAILING_STOP",
    ),
    "signal_beats_time_stop": (
        "B", 101.0,
        [_ENTRY, _quiet("99.4"), _quiet("99.3"), _quiet("99.2"), _quiet("101.2"), _quiet("100")],
        6, "SIGNAL_EXIT",
    ),
}

_DECISIONS = {
    "STOP_GAP": "EXIT_STOP_LOSS", "HARD_OR_TRAILING_STOP": "EXIT_STOP_LOSS",
    "SIGNAL_EXIT": "EXIT_SIGNAL", "MAXIMUM_HOLDING_PERIOD": "EXIT_MAX_HOLDING_PERIOD",
}


@pytest.mark.parametrize("name", sorted(SCENARIOS))
def test_paper_and_backtest_agree_on_entry_exit_session_reason_and_price(tmp_path, name):
    setup, level, path, exit_index, reason = SCENARIOS[name]
    source, signal = _Path(path), _signal(setup, exit_level=level)
    buy, sell = _backtest(signal, source, len(path))
    assert (buy.market_date, sell.market_date, sell.exit_reason) == (_day(1), _day(exit_index), reason)

    paper = _Paper(tmp_path, signal, source)
    paper.start()
    paper.run_until_flat(len(path))
    [paper_buy], [paper_sell] = paper.fills("BUY"), paper.fills("SELL")
    decision = paper.exit_decision()
    assert datetime.fromisoformat(paper_buy["fill_timestamp"]).date() == buy.market_date
    assert datetime.fromisoformat(paper_sell["fill_timestamp"]).date() == sell.market_date
    assert decision["reasons"][0] == sell.exit_reason
    assert decision["decision"] == _DECISIONS[reason]
    # same price and the same cost: 10 bps a side, 20 bps on stops, with no separate slippage debit
    assert Decimal(paper_sell["fill_price"]) == sell.fill_price
    assert Decimal(paper_sell["slippage_usd"]) == 0
    assert not paper.held()


def test_a_true_exit_rule_records_signal_exit_at_the_close_and_sells_only_at_the_next_session(tmp_path):
    paper = _Paper(tmp_path, _signal(), _Path([_ENTRY, _quiet("102"), _quiet("101.5")]))
    paper.start()
    paper.cycle(1)
    report = paper.cycle(2)
    [item] = report["lifecycle"]["exit_decisions"]
    assert item["decision"] == "SIGNAL_EXIT_PENDING" and item["reasons"][0] == "SIGNAL_EXIT"
    assert paper.fills("SELL") == [] and paper.held()
    assert paper.cycle(2)["lifecycle"]["exit_orders_created"] == 0  # a rerun changes nothing
    report = paper.cycle(3)
    assert report["lifecycle"]["exit_orders_filled"] == 1
    assert Decimal(paper.fills("SELL")[0]["fill_price"]) == Decimal("101.5") * Decimal("0.999")
    assert paper.cycle(3)["lifecycle"]["exit_orders_filled"] == 0
    assert len(paper.fills("SELL")) == 1


def test_a_recorded_signal_exit_still_sells_if_the_snapshot_later_revises_that_close(tmp_path):
    paper = _Paper(tmp_path, _signal(), _Path([_ENTRY, _quiet("102"), _quiet("101.5")]))
    paper.start()
    paper.cycle(1)
    paper.cycle(2)
    paper.source = _Path([_ENTRY, _quiet("99.4"), _quiet("99.3")])
    paper.cycle(3)
    assert paper.exit_decision()["reasons"][0] == "SIGNAL_EXIT"


def test_there_is_no_profit_target_and_the_stop_never_trails(tmp_path):
    # +150% is past the book's generic 0.99 target; the level of 500 keeps the signal exit quiet. The fall back
    # to 95 afterwards would hit any stop that had ratcheted up, but not the signal's 94.
    path = [_ENTRY, _quiet("250"), _quiet("95"), _quiet("95"), _quiet("95"), _quiet("95")]
    source, signal = _Path(path), _signal("B", exit_level=500.0)
    paper = _Paper(tmp_path, signal, source)
    paper.start()
    paper.run_until_flat(len(path))
    seen = [d["decision"] for index in (2, 3, 4, 5) for d in paper.reports[index]["lifecycle"]["exit_decisions"]]
    # Nothing exits on sessions 2-5; session 5's close records that the time stop sells at session 6's open.
    assert seen == ["HOLD"] * 3 + ["TIME_STOP_PENDING"]
    assert paper.exit_decision()["reasons"][0] == "MAXIMUM_HOLDING_PERIOD"
    _, sell = _backtest(signal, source, len(path))
    assert (sell.market_date, sell.exit_reason) == (_day(6), "MAXIMUM_HOLDING_PERIOD")


def test_a_skipped_session_is_replayed_and_the_exit_keeps_its_original_price_and_reason(tmp_path):
    paper = _Paper(tmp_path, _signal(), _Path([_ENTRY, ("99", "99.5", "93.5", "98"), _quiet("102"), _quiet("103")]))
    paper.start()
    paper.cycle(1)
    paper.cycle(4)  # sessions 2 and 3 were never run
    decision = paper.exit_decision()
    assert decision["reasons"][0] == "HARD_OR_TRAILING_STOP"
    assert _day(2).isoformat() in decision["reasons"][1]
    assert Decimal(paper.fills("SELL")[0]["fill_price"]) == Decimal("94") * Decimal("0.998")


def test_a_manual_exit_request_sells_at_the_close_less_base_slippage(tmp_path):
    paper = _Paper(tmp_path, _signal(), _Path([_ENTRY, _quiet("99.4")]))
    paper.start()
    paper.cycle(1)
    assert pb_repo.save_manual_exit_request(
        paper.conn, manual_exit_request_id="m1", book_id=BOOK, symbol=SYMBOL, operator="op", reason="r",
        requested_at=regular_session_close(_day(1)) + timedelta(hours=2), idempotency_key="m1",
        created_at=regular_session_close(_day(1)) + timedelta(hours=2),
    )
    paper.cycle(2)
    assert paper.exit_decision()["decision"] == "EXIT_MANUAL_REQUEST"
    assert Decimal(paper.fills("SELL")[0]["fill_price"]) == Decimal("99.4") * Decimal("0.999")


def test_the_configured_costs_reach_the_exit_fill(tmp_path):
    paper = _Paper(tmp_path, _signal(), _Path([_ENTRY, ("99", "99.5", "93.5", "98")]))
    paper.start()
    paper.cycle(1)
    # costs are part of the scanner configuration identity, so the entry is made first under the committed values
    text = paper.strategies.read_text()
    assert "  slippage_bps: 10  # per side" in text
    paper.strategies.write_text(text.replace("  slippage_bps: 10  # per side", "  slippage_bps: 25  # per side"))
    paper.cycle(2)
    assert Decimal(paper.fills("SELL")[0]["fill_price"]) == Decimal("94") * Decimal("0.995")


def test_a_lifecycle_run_without_price_bars_makes_no_exit_for_the_position(tmp_path):
    paper = _Paper(tmp_path, _signal(), _Path([_ENTRY]))
    paper.start()
    paper.cycle(1)
    close = regular_session_close(_day(2))
    result = run_paper_book_lifecycle(
        paper.conn, as_of=close, paper_books_config=paper.cfg, price_provider=None, clock=lambda: close,
    )
    assert [d["decision"] for d in result.exit_decisions] == ["SKIPPED_MISSING_PRICE"]
    assert paper.held() and paper.fills("SELL") == []
