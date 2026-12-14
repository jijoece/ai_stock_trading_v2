"""Opt-in engine options for the volatile-swing v2 research (plan R3): next_open entries, slippage on a
clamped limit entry and the latching drawdown breaker. Every default must leave legacy behaviour and run
IDs untouched (the byte-identical guard lives in test_backtest_engine_golden.py)."""
from __future__ import annotations

from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal

import pytest

from trading_research.backtesting.configuration import BacktestConfiguration
from trading_research.backtesting.data_provider import FixtureHistoricalDataProvider
from trading_research.backtesting.engine import _configuration_hash, _non_default_engine_options, run_backtest
from trading_research.backtesting.models import BacktestError, EntrySignal, HistoricalBar

FIRST = date(2024, 1, 2)
FLAT = (100, 101, 99, 100)
WARMUP = [FLAT] * 5  # sessions 0-4: ATR(2) = 2
ENTRY_INDEX = 5
D = Decimal


def _session(index: int) -> date:
    return FIRST + timedelta(days=index)


def _bars(rows, symbol="AAA") -> tuple[HistoricalBar, ...]:
    """One bar per row on consecutive sessions; a None row leaves that session without a bar."""
    out = []
    for index, row in enumerate(rows):
        if row is None:
            continue
        o, h, l, c = row
        day = _session(index)
        out.append(HistoricalBar(
            symbol=symbol, session_date=day, open=D(str(o)), high=D(str(h)), low=D(str(l)), close=D(str(c)),
            volume=1_000_000, available_at=datetime.combine(day, time(21), tzinfo=timezone.utc),
        ))
    return tuple(out)


def _signal(
    symbol="AAA", *, after=ENTRY_INDEX - 1, stop: str | None = "94", limit="100", holding=None,
) -> EntrySignal:
    return EntrySignal(
        signal_id=f"sig-{symbol}", symbol=symbol, generated_after_session=_session(after),
        limit_price=D(limit), quantity_hint=D("1000000"),
        initial_stop_reference=D(stop) if stop is not None else None, maximum_holding_sessions=holding,
    )


def _config(symbols=("AAA",), rows_len=12, **overrides) -> BacktestConfiguration:
    kwargs = dict(
        start_date=_session(0), end_date=_session(rows_len - 1), symbols=symbols, initial_cash=D("100000"),
        atr_period=2, maximum_holding_market_days=20,
    )
    kwargs.update(overrides)
    return BacktestConfiguration(**kwargs)  # type: ignore[arg-type]


def _run_many(rows_by_symbol, signals, **overrides):
    symbols = tuple(rows_by_symbol)
    config = _config(symbols, rows_len=max(len(rows) for rows in rows_by_symbol.values()), **overrides)
    bars = {symbol: _bars(rows, symbol) for symbol, rows in rows_by_symbol.items()}
    return run_backtest(
        configuration=config, data_provider=FixtureHistoricalDataProvider(bars), signals=tuple(signals),
    )


def _run(rows, *, signal=None, **overrides):
    return _run_many({"AAA": rows}, (signal or _signal(),), **overrides)


def _buys(result):
    return [fill for fill in result.fills if fill.side == "BUY"]


def _sells(result):
    return [fill for fill in result.fills if fill.side == "SELL"]


def _reasons(result):
    return {row["signal_id"]: row["reason"] for row in result.rejected_entries}


# -- configuration hash and validation ------------------------------------------------------------


def test_default_options_leave_the_configuration_hash_unchanged():
    explicit = _config(
        entry_order="limit_at_signal_close", entry_slippage_on_clamped_limit=False, drawdown_latch=False,
    )
    assert _non_default_engine_options(explicit) == {}
    assert _configuration_hash(explicit) == _configuration_hash(_config())


@pytest.mark.parametrize("override", [
    {"entry_order": "next_open"}, {"entry_slippage_on_clamped_limit": True}, {"drawdown_latch": True},
])
def test_each_non_default_option_changes_the_configuration_hash(override):
    assert _non_default_engine_options(_config(**override)) == override
    assert _configuration_hash(_config(**override)) != _configuration_hash(_config())


def test_unknown_entry_order_is_refused():
    with pytest.raises(BacktestError, match="entry_order"):
        _config(entry_order="market_on_close")


# -- next_open --------------------------------------------------------------------------------------

GAP_UP = [*WARMUP, (103, 104, 102, 103), (103, 104, 102, 103)]  # the whole entry bar is above the limit


def test_next_open_fills_a_gap_up_that_the_limit_order_skips():
    limit = _run(GAP_UP)
    assert not limit.fills
    assert _reasons(limit) == {"sig-AAA": "LIMIT_NOT_FILLED"}

    market = _run(GAP_UP, entry_order="next_open")
    assert not market.rejected_entries
    [buy] = _buys(market)
    assert (buy.market_date, buy.fill_price) == (_session(ENTRY_INDEX), D("103"))


@pytest.mark.parametrize("entry_open", ["103", "97"])
def test_next_open_pays_slippage_on_the_open_and_ignores_the_limit(entry_open):
    rows = [*WARMUP, (entry_open, 104, 96, 100)]
    [buy] = _buys(_run(rows, entry_order="next_open", slippage_bps=D("10")))
    assert buy.fill_price == D(entry_open) * D("1.001")
    assert buy.slippage == (buy.fill_price - D(entry_open)) * buy.quantity


def test_next_open_sizes_the_position_from_the_fill_price():
    # 1% of 100000 at risk over (103 - 94) = 9 a share.
    [explicit] = _buys(_run(GAP_UP, entry_order="next_open"))
    assert explicit.quantity == D("111")
    # With no strategy stop the ATR stop hangs from the fill: 2 x ATR(2) = 4 a share.
    [atr_based] = _buys(_run(GAP_UP, signal=_signal(stop=None), entry_order="next_open"))
    assert atr_based.quantity == D("250")


def test_next_open_still_rejects_when_there_is_no_later_bar():
    result = _run([*WARMUP], entry_order="next_open")
    assert not result.fills
    assert _reasons(result) == {"sig-AAA": "NO_NEXT_SESSION"}


def test_next_open_waits_for_the_next_bar_when_a_session_is_missing():
    rows = {"AAA": [*WARMUP, None, (103, 104, 102, 103)], "BBB": [FLAT] * 7}
    result = _run_many(rows, (_signal(),), entry_order="next_open")
    [buy] = _buys(result)
    assert (buy.market_date, buy.fill_price) == (_session(ENTRY_INDEX + 1), D("103"))


# -- slippage on a clamped limit --------------------------------------------------------------------


@pytest.mark.parametrize(("entry_open", "clamped", "charged"), [
    ("101", "100", "100.1"),  # gapped above the limit: fills at the limit
    ("100", "100", "100.1"),  # opened exactly at the limit
    ("99.95", "100", "100.04995"),  # below the limit, but slippage would carry the fill past it
    ("98", "98.098", "98.098"),  # well below the limit: the option changes nothing
])
def test_clamped_limit_slippage_on_and_off(entry_open, clamped, charged):
    rows = [*WARMUP, (entry_open, 102, 97, 100)]
    [off] = _buys(_run(rows, slippage_bps=D("10")))
    [on] = _buys(_run(rows, slippage_bps=D("10"), entry_slippage_on_clamped_limit=True))
    assert off.fill_price == D(clamped)
    assert on.fill_price == D(charged)


def test_clamped_limit_slippage_does_not_fill_an_unreached_limit():
    result = _run(GAP_UP, slippage_bps=D("10"), entry_slippage_on_clamped_limit=True)
    assert not result.fills
    assert _reasons(result) == {"sig-AAA": "LIMIT_NOT_FILLED"}


# -- latching drawdown breaker ----------------------------------------------------------------------

BREACH_INDEX = ENTRY_INDEX + 1
RECOVERED_SIGNAL_AFTER = 8  # eligible on session 9, after equity is back at its peak


def _drawdown_run(*, stop="50", holding=None, rows_aaa=None, **overrides):
    """AAA buys 200 shares, then opens 20% down on session 6 (equity -4%, limit 2%) and recovers on 8.
    BBB's signal lands on the breach session, CCC's after the recovery."""
    rows = {
        "AAA": rows_aaa or [*WARMUP, FLAT, (80, 81, 79, 80), (80, 81, 79, 80), *[FLAT] * 4],
        "BBB": [FLAT] * 12,
        "CCC": [FLAT] * 12,
    }
    signals = (
        _signal("AAA", stop=stop, holding=holding),
        _signal("BBB", after=ENTRY_INDEX),
        _signal("CCC", after=RECOVERED_SIGNAL_AFTER),
    )
    return _run_many(
        rows, signals, risk_fraction=D("0.1"), max_daily_loss_fraction=D("0.5"),
        max_drawdown_fraction=D("0.02"), **overrides,
    )


def test_without_the_latch_entries_resume_after_recovery():
    result = _drawdown_run()
    assert _reasons(result) == {"sig-BBB": "DRAWDOWN_LIMIT"}
    assert [fill.symbol for fill in _buys(result)] == ["AAA", "CCC"]
    assert result.drawdown_latched_session is None
    assert "drawdown_latched_session" not in result.metrics


def test_the_latch_blocks_every_later_entry_even_after_recovery():
    result = _drawdown_run(drawdown_latch=True)
    assert _reasons(result) == {"sig-BBB": "DRAWDOWN_LIMIT", "sig-CCC": "DRAWDOWN_LIMIT"}
    assert [fill.symbol for fill in _buys(result)] == ["AAA"]
    assert result.drawdown_latched_session == _session(BREACH_INDEX)
    assert result.metrics["drawdown_latched_session"] == _session(BREACH_INDEX).isoformat()
    # CCC was eligible on a session that had itself recovered; only the latch rejected it.
    assert _session(RECOVERED_SIGNAL_AFTER + 1) not in result.drawdown_breach_sessions


def test_time_exits_continue_while_latched():
    result = _drawdown_run(holding=4, drawdown_latch=True)
    [sell] = _sells(result)
    assert (sell.symbol, sell.exit_reason, sell.market_date) == (
        "AAA", "MAXIMUM_HOLDING_PERIOD", _session(ENTRY_INDEX + 4),
    )


def test_stops_continue_while_latched():
    rows = [*WARMUP, FLAT, (80, 81, 79, 80), (80, 81, 60, 80), *[FLAT] * 4]
    result = _drawdown_run(stop="70", rows_aaa=rows, drawdown_latch=True)
    [sell] = _sells(result)
    assert (sell.symbol, sell.exit_reason, sell.market_date) == (
        "AAA", "HARD_OR_TRAILING_STOP", _session(BREACH_INDEX + 1),
    )


def test_a_run_that_never_breaches_records_no_latch_session():
    result = _run([*WARMUP, FLAT, FLAT], drawdown_latch=True)
    assert result.drawdown_latched_session is None
    assert "drawdown_latched_session" not in result.metrics
