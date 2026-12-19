"""Opt-in engine options for the volatile-swing v2 research (plan R3): next_open entries, slippage on a
clamped limit entry and the latching drawdown breaker. Every default must leave legacy behaviour and run
IDs untouched (the byte-identical guard lives in test_backtest_engine_golden.py)."""
from __future__ import annotations

from dataclasses import replace
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal

import pytest

from trading_research.analysis.indicators import IndicatorError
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


def test_next_open_entry_is_stopped_out_on_its_entry_session():
    # PR 49 review: bought at the open of 103, ATR(2) = 2 puts the stop at 99; the entry bar's low of 98
    # crosses it, so the position must exit that same session at the stop, not ride to the next bar.
    rows = [*WARMUP, (103, 104, 98, 103), (103, 104, 102, 103)]
    result = _run(rows, signal=_signal(stop=None), entry_order="next_open", use_target=False)
    [buy] = _buys(result)
    [sell] = _sells(result)
    assert buy.market_date == sell.market_date == _session(ENTRY_INDEX)
    assert (sell.exit_reason, sell.fill_price, sell.quantity) == ("HARD_OR_TRAILING_STOP", D("99"), buy.quantity)


def test_next_open_strategy_stop_at_or_above_the_open_sells_at_the_open():
    # Slippage lifts the fill above a strategy stop that sits at the open: the stop is marketable at once.
    rows = [*WARMUP, (100, 101, 99.5, 100), FLAT]
    result = _run(rows, signal=_signal(stop="100.05"), entry_order="next_open", slippage_bps=D("10"))
    [sell] = _sells(result)
    assert sell.market_date == _session(ENTRY_INDEX)
    assert sell.exit_reason == "STOP_GAP"
    assert sell.fill_price == D("100") * (1 - D("10") / D("10000"))


def test_next_open_entry_surviving_its_session_is_unchanged():
    # Low 102 stays above the 99 stop: one BUY, no same-session exit.
    result = _run(GAP_UP, signal=_signal(stop=None), entry_order="next_open", use_target=False)
    assert len(_buys(result)) == 1
    assert not _sells(result)


def test_limit_entry_still_ignores_its_entry_bar_stop():
    # The legacy limit path is unchanged: a limit fill is not stopped on its entry bar.
    rows = [*WARMUP, (99, 100, 90, 99), FLAT]
    result = _run(rows, use_target=False)
    assert len(_buys(result)) == 1
    assert not [s for s in _sells(result) if s.market_date == _session(ENTRY_INDEX)]


# A gap down to an open of 3: the engine's ATR stop, 3 - 2 x ATR(2) of 2, is -1. Only a market entry
# can fill this far below the signal close; the v2 sweep crashed on it with an uncaught IndicatorError.
GAP_DOWN = [*WARMUP, (3, 3.5, 2.5, 3), (3, 3.5, 2.5, 3)]


@pytest.mark.parametrize("use_target", [False, True])
def test_next_open_gap_down_keeps_a_valid_strategy_stop(use_target):
    result = _run(GAP_DOWN, signal=_signal(stop="1"), entry_order="next_open", use_target=use_target)
    [buy] = _buys(result)
    assert (buy.market_date, buy.fill_price) == (_session(ENTRY_INDEX), D("3"))
    assert not _reasons(result)


def test_next_open_gap_down_without_a_strategy_stop_is_rejected_not_raised():
    result = _run(GAP_DOWN, signal=_signal(stop=None), entry_order="next_open", use_target=False)
    assert not result.fills
    assert _reasons(result) == {"sig-AAA": "INVALID_ATR_RISK_LEVELS"}


@pytest.mark.parametrize("field", ["initial_stop_multiple", "initial_target_multiple"])
@pytest.mark.parametrize("value", ["0", "-1", "NaN", "Infinity"])
def test_non_positive_or_non_finite_atr_multiples_are_refused(field, value):
    with pytest.raises(BacktestError, match="multiple"):
        _config(**{field: D(value)})  # type: ignore[arg-type]


def test_limit_entry_with_a_non_positive_atr_stop_still_raises():
    # The fallback is for a next_open gap only. A limit entry whose fill leaves the ATR stop at or below
    # zero keeps its legacy failure, even with a valid strategy stop, so default-order results are unchanged.
    with pytest.raises(IndicatorError):
        _run(GAP_DOWN, signal=_signal(stop="1", limit="3"))


def test_only_the_gap_down_case_falls_back_to_the_strategy_stop():
    # A zero target multiple that slipped past validation must still fail loudly on an ordinary (no gap)
    # entry, even with a strategy stop, instead of entering with a target at the fill price.
    config = _config(entry_order="next_open")
    object.__setattr__(config, "initial_target_multiple", D("0"))
    rows = [*WARMUP, FLAT, FLAT]
    with pytest.raises(IndicatorError):
        run_backtest(
            configuration=config, data_provider=FixtureHistoricalDataProvider({"AAA": _bars(rows)}),
            signals=(_signal(stop="94"),),
        )


# AAA is bought on session 0 and held into the entry session; BBB signals for that session's open.
_HELD_THEN_BBB = (
    EntrySignal(
        signal_id="sig-AAA", symbol="AAA", generated_after_session=_session(ENTRY_INDEX - 2),
        limit_price=D("100"), quantity_hint=D("10"), initial_stop_reference=D("94"),
    ),
    _signal("BBB"),
)


def _slot_run(aaa_entry_low, **overrides):
    rows = {
        "AAA": [*WARMUP, (100, 101, aaa_entry_low, 100), FLAT],
        "BBB": [*WARMUP, (103, 104, 102, 103), FLAT],
    }
    return _run_many(rows, _HELD_THEN_BBB, max_open_positions=1, use_target=False, **overrides)


def test_next_open_cannot_take_a_slot_freed_by_a_later_intraday_stop():
    # PR 49 review: the book is full at the open. AAA's stop at 94 is touched only intraday (low 93), so
    # BBB's market-at-open order must still see the book full; a later price cannot admit it.
    for low in ("99", "93"):
        result = _slot_run(low, entry_order="next_open")
        assert _reasons(result) == {"sig-BBB": "MAX_OPEN_POSITIONS"}, low
        assert {fill.symbol for fill in _buys(result)} == {"AAA"}, low


def test_next_open_can_take_a_slot_freed_at_the_open():
    # AAA gaps through its stop at the open (STOP_GAP): the slot is free before BBB's market order.
    rows = {
        "AAA": [*WARMUP, (93, 94, 92, 93), FLAT],
        "BBB": [*WARMUP, (103, 104, 102, 103), FLAT],
    }
    result = _run_many(rows, _HELD_THEN_BBB, max_open_positions=1, use_target=False, entry_order="next_open")
    assert not result.rejected_entries
    assert [fill.symbol for fill in _buys(result)] == ["AAA", "BBB"]


def test_limit_entry_keeps_using_a_slot_freed_by_an_intraday_stop():
    # Legacy limit behaviour is unchanged: a limit order rests all session, so it may fill after the stop.
    rows = {
        "AAA": [*WARMUP, (100, 101, 93, 100), FLAT],
        "BBB": [*WARMUP, (101, 102, 99, 100), FLAT],
    }
    result = _run_many(rows, _HELD_THEN_BBB, max_open_positions=1, use_target=False)
    assert [fill.symbol for fill in _buys(result)] == ["AAA", "BBB"]


def test_next_open_cannot_spend_cash_released_by_a_later_intraday_stop():
    # AAA takes nearly all the cash; its intraday stop returns it only after BBB's open.
    signals = (
        EntrySignal(
            signal_id="sig-AAA", symbol="AAA", generated_after_session=_session(ENTRY_INDEX - 2),
            limit_price=D("100"), quantity_hint=D("999"), initial_stop_reference=D("94"),
        ),
        _signal("BBB"),
    )
    rows = {
        "AAA": [*WARMUP, (100, 101, 93, 100), FLAT],
        "BBB": [*WARMUP, (103, 104, 102, 103), FLAT],
    }
    result = _run_many(rows, signals, use_target=False, risk_fraction=D("0.5"), entry_order="next_open")
    assert _reasons(result) == {"sig-BBB": "ZERO_SHARES_AT_RISK_CAP"}


@pytest.mark.parametrize("aaa_low", ["99", "101"])
def test_next_open_admission_does_not_depend_on_a_same_session_limit_fill(aaa_low):
    # PR 49 review: one free slot; AAA is a limit order (100) that sorts first, BBB a next_open order. AAA's
    # session low decides whether its limit fills, so it must not decide whether BBB buys at the open.
    signals = (_signal("AAA"), _next_open_signal("BBB"))
    rows = {
        "AAA": [*WARMUP, (103, 104, aaa_low, 103), FLAT],
        "BBB": [*WARMUP, (103, 104, 102, 103), FLAT],
    }
    result = _run_many(rows, signals, max_open_positions=1, use_target=False)
    # AAA ranks first, so its slot is reserved at the open whether or not its limit later fills: BBB is
    # refused in both cases, and only AAA's own fill depends on its low.
    assert _reasons(result)["sig-BBB"] == "MAX_OPEN_POSITIONS"
    if aaa_low == "99":
        assert [(fill.symbol, fill.market_date) for fill in _buys(result)] == [("AAA", _session(ENTRY_INDEX))]
        assert _reasons(result) == {"sig-BBB": "MAX_OPEN_POSITIONS"}
    else:
        assert not result.fills
        assert _reasons(result) == {"sig-AAA": "LIMIT_NOT_FILLED", "sig-BBB": "MAX_OPEN_POSITIONS"}


def _next_open_signal(symbol: str, *, priority: int | None = None) -> EntrySignal:
    return EntrySignal(
        signal_id=f"sig-{symbol}", symbol=symbol, generated_after_session=_session(ENTRY_INDEX - 1),
        limit_price=D("100"), quantity_hint=D("10"), initial_stop_reference=D("94"), entry_order="next_open",
        entry_priority=priority,
    )


def _ranked_limit_signal(symbol: str, priority: int) -> EntrySignal:
    return replace(_signal(symbol), quantity_hint=D("10"), entry_priority=priority)


_MIXED_ROWS = {
    "AAA": [*WARMUP, (103, 104, 99, 103), FLAT],  # reaches the 100 limit
    "BBB": [*WARMUP, (103, 104, 102, 103), FLAT],
    "CCC": [*WARMUP, (103, 104, 102, 103), FLAT],
}


def test_lower_ranked_next_open_does_not_displace_a_higher_ranked_limit():
    # PR 49 review: the combined book's slot order (trend_pullback before sector_reversal) wins across entry
    # orders. AAA is a rank-0 limit order, BBB a rank-1 next_open order, and one slot is free.
    signals = (_ranked_limit_signal("AAA", 0), _next_open_signal("BBB", priority=1))
    result = _run_many(_MIXED_ROWS, signals, max_open_positions=1, use_target=False)
    assert [fill.symbol for fill in _buys(result)] == ["AAA"]
    assert _reasons(result) == {"sig-BBB": "MAX_OPEN_POSITIONS"}


def test_higher_ranked_next_open_keeps_its_slot_ahead_of_a_limit():
    signals = (_next_open_signal("BBB", priority=0), _ranked_limit_signal("AAA", 1))
    result = _run_many(_MIXED_ROWS, signals, max_open_positions=1, use_target=False)
    assert [fill.symbol for fill in _buys(result)] == ["BBB"]
    assert _reasons(result) == {"sig-AAA": "MAX_OPEN_POSITIONS"}


def test_next_open_takes_a_slot_left_after_the_reserved_higher_ranked_limits():
    # Two free slots: the rank-0 limit reserves one, so the rank-1 next_open takes the other and the rank-2
    # next_open is refused.
    signals = (
        _ranked_limit_signal("AAA", 0), _next_open_signal("BBB", priority=1), _next_open_signal("CCC", priority=2),
    )
    result = _run_many(_MIXED_ROWS, signals, max_open_positions=2, use_target=False)
    assert sorted(fill.symbol for fill in _buys(result)) == ["AAA", "BBB"]
    assert _reasons(result) == {"sig-CCC": "MAX_OPEN_POSITIONS"}


@pytest.mark.parametrize("aaa_low", ["99", "101"])
@pytest.mark.parametrize("max_open_positions", [1, None])
def test_lower_ranked_same_symbol_next_open_does_not_displace_a_higher_ranked_limit(aaa_low, max_open_positions):
    # PR 49 review: both legs emit AAA, the higher-ranked one as a limit order. The limit claims AAA at the
    # open whether or not it later fills, so the lower-ranked next_open for AAA is refused as already open
    # and never buys first; only the limit's own fill depends on the session's low.
    signals = (
        replace(_ranked_limit_signal("AAA", 0), signal_id="sig-AAA-limit"),
        replace(_next_open_signal("AAA", priority=1), signal_id="sig-AAA-open"),
    )
    rows = {"AAA": [*WARMUP, (103, 104, aaa_low, 103), FLAT]}
    result = _run_many(rows, signals, max_open_positions=max_open_positions, use_target=False)
    if aaa_low == "99":
        [buy] = _buys(result)
        assert buy.fill_price == D("100")  # the limit price, not the 103 open
        assert _reasons(result) == {"sig-AAA-open": "POSITION_ALREADY_OPEN"}
    else:
        assert not _buys(result)
        assert _reasons(result) == {
            "sig-AAA-limit": "LIMIT_NOT_FILLED", "sig-AAA-open": "POSITION_ALREADY_OPEN",
        }


def test_higher_ranked_same_symbol_next_open_keeps_its_precedence_over_a_limit():
    signals = (
        replace(_next_open_signal("AAA", priority=0), signal_id="sig-AAA-open"),
        replace(_ranked_limit_signal("AAA", 1), signal_id="sig-AAA-limit"),
    )
    rows = {"AAA": [*WARMUP, (103, 104, 99, 103), FLAT]}
    result = _run_many(rows, signals, max_open_positions=1, use_target=False)
    [buy] = _buys(result)
    assert buy.fill_price == D("103")  # bought at the open
    assert _reasons(result) == {"sig-AAA-limit": "POSITION_ALREADY_OPEN"}


def test_same_symbol_limit_claim_does_not_also_reserve_a_second_slot():
    # The rank-0 limit for AAA reserves one slot; the refused rank-1 AAA next_open must not reserve another,
    # so the rank-2 BBB next_open still takes the second free slot.
    signals = (
        replace(_ranked_limit_signal("AAA", 0), signal_id="sig-AAA-limit"),
        replace(_next_open_signal("AAA", priority=1), signal_id="sig-AAA-open"),
        _next_open_signal("BBB", priority=2),
    )
    result = _run_many(_MIXED_ROWS, signals, max_open_positions=2, use_target=False)
    assert sorted(fill.symbol for fill in _buys(result)) == ["AAA", "BBB"]
    assert _reasons(result) == {"sig-AAA-open": "POSITION_ALREADY_OPEN"}


def test_symbol_bought_at_the_open_is_not_also_counted_as_a_reserved_limit_slot():
    # PR 49 review: AAA's rank-0 next_open buys at the open; its rank-1 limit is then already open. The rank-2
    # BBB next_open must see one slot taken (AAA, held), not two (held plus a reservation for AAA's limit).
    signals = (
        replace(_next_open_signal("AAA", priority=0), signal_id="sig-AAA-open"),
        replace(_ranked_limit_signal("AAA", 1), signal_id="sig-AAA-limit"),
        _next_open_signal("BBB", priority=2),
    )
    result = _run_many(_MIXED_ROWS, signals, max_open_positions=2, use_target=False)
    assert sorted(fill.symbol for fill in _buys(result)) == ["AAA", "BBB"]
    assert _reasons(result) == {"sig-AAA-limit": "POSITION_ALREADY_OPEN"}


def _time_exit_then_bbb(aaa_low):
    # AAA is bought on session 4 with a one-session time exit, due at session 5's open; BBB signals for that
    # open. Only AAA's session-5 low varies; its 94 stop is touched only at a low of 93.
    aaa = EntrySignal(
        signal_id="sig-AAA", symbol="AAA", generated_after_session=_session(ENTRY_INDEX - 2),
        limit_price=D("100"), quantity_hint=D("10"), initial_stop_reference=D("94"), maximum_holding_sessions=1,
    )
    bbb = _next_open_signal("BBB")
    rows = {
        "AAA": [*WARMUP, (100, 101, aaa_low, 100), FLAT],
        "BBB": [*WARMUP, (103, 104, 102, 103), FLAT],
    }
    return _run_many(rows, (aaa, bbb), max_open_positions=1, use_target=False)


@pytest.mark.parametrize("aaa_low", ["99", "93"])
def test_scheduled_exit_at_the_open_frees_its_slot_whatever_the_later_low(aaa_low):
    # PR 49 review: in a run with next_open entries, AAA's due time exit sells at the open before the stop is
    # considered, so BBB's market-at-open order finds the slot free whether or not AAA's low later hits 94.
    result = _time_exit_then_bbb(aaa_low)
    [aaa_exit] = _sells(result)
    assert (aaa_exit.exit_reason, aaa_exit.fill_price) == ("MAXIMUM_HOLDING_PERIOD", D("100"))
    assert [fill.symbol for fill in _buys(result)] == ["AAA", "BBB"]
    assert not result.rejected_entries


def test_limit_only_run_keeps_the_stop_ahead_of_a_due_time_exit():
    # Legacy precedence (plan 4.7) is unchanged when no next_open entry is in the run.
    signals = (EntrySignal(
        signal_id="sig-AAA", symbol="AAA", generated_after_session=_session(ENTRY_INDEX - 2),
        limit_price=D("100"), quantity_hint=D("10"), initial_stop_reference=D("94"), maximum_holding_sessions=1,
    ),)
    result = _run_many({"AAA": [*WARMUP, (100, 101, 93, 100), FLAT]}, signals, use_target=False)
    [aaa_exit] = _sells(result)
    assert (aaa_exit.exit_reason, aaa_exit.fill_price) == ("HARD_OR_TRAILING_STOP", D("94"))


def test_the_latch_trips_on_an_opening_breach_that_an_intraday_target_repairs():
    # PR 49 review: AAA (166 at 100, stop 94, target 106) opens at 99, a 0.166% drawdown at the open against a
    # 0.1% limit; its 106 target fills intraday and restores equity. BBB's open order is refused, and the
    # latch must record that session so the breaker stays tripped.
    aaa = EntrySignal(
        signal_id="sig-AAA", symbol="AAA", generated_after_session=_session(ENTRY_INDEX - 2),
        limit_price=D("100"), quantity_hint=D("166"), initial_stop_reference=D("94"), target_reference=D("106"),
    )
    later_bbb = replace(_next_open_signal("BBB"), signal_id="sig-BBB-later", generated_after_session=_session(ENTRY_INDEX))
    rows = {
        "AAA": [*WARMUP, (99, 107, 98, 100), FLAT, FLAT],
        "BBB": [*WARMUP, (103, 104, 102, 103), (103, 104, 102, 103), FLAT],
    }
    result = _run_many(
        rows, (aaa, _next_open_signal("BBB"), later_bbb),
        drawdown_latch=True, max_drawdown_fraction=D("0.001"),
    )
    assert result.drawdown_latched_session == _session(ENTRY_INDEX)
    assert _reasons(result) == {"sig-BBB": "DRAWDOWN_LIMIT", "sig-BBB-later": "DRAWDOWN_LIMIT"}
    # The breach ledger records the opening breach the target repaired, so reports see it.
    assert _session(ENTRY_INDEX) in result.drawdown_breach_sessions


@pytest.mark.parametrize("drawdown_latch", [False, True])
def test_breach_ledger_records_an_opening_breach_that_an_intraday_target_repairs(drawdown_latch):
    # PR 49 review: the same opening breach, repaired intraday by AAA's target, refuses BBB's market-at-open
    # order. Without the latch the breaker still acted on it, so it must appear in drawdown_breach_sessions.
    aaa = EntrySignal(
        signal_id="sig-AAA", symbol="AAA", generated_after_session=_session(ENTRY_INDEX - 2),
        limit_price=D("100"), quantity_hint=D("166"), initial_stop_reference=D("94"), target_reference=D("106"),
    )
    rows = {
        "AAA": [*WARMUP, (99, 107, 98, 100), FLAT],
        "BBB": [*WARMUP, (103, 104, 102, 103), FLAT],
    }
    result = _run_many(
        rows, (aaa, _next_open_signal("BBB")),
        drawdown_latch=drawdown_latch, max_drawdown_fraction=D("0.001"),
    )
    assert _reasons(result) == {"sig-BBB": "DRAWDOWN_LIMIT"}
    assert _session(ENTRY_INDEX) in result.drawdown_breach_sessions
    assert result.drawdown_latched_session == (_session(ENTRY_INDEX) if drawdown_latch else None)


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
