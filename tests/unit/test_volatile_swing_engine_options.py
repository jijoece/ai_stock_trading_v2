"""Opt-in engine options for volatile_swing (plan Step 3): trailing_stop, use_target, position caps,
stop-slippage multiplier and close-based signal exits. Every default must leave legacy behaviour and run
IDs untouched (the byte-identical guard lives in test_backtest_engine_golden.py)."""
from __future__ import annotations

from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal

import pytest

from trading_research.backtesting.configuration import BacktestConfiguration
from trading_research.backtesting.data_provider import FixtureHistoricalDataProvider
from trading_research.backtesting.engine import _configuration_hash, _signal_set_hash, run_backtest
from trading_research.backtesting.models import (
    BacktestError, EntrySignal, HistoricalBar, SignalExitRule,
)
from trading_research.strategies.backtest_adapter import (
    signal_exit_rule_from_signal, strategy_signal_to_entry_signal,
)
from trading_research.strategies.config import VolatileSwingConfig
from trading_research.strategies.contracts import StrategySignal, StrategyStatus
from trading_research.strategies.volatile_swing import volatile_swing_backtest_configuration

FIRST = date(2024, 1, 2)
WARMUP = [(100, 101, 99, 100)] * 5  # sessions 0-4: ATR(2) = 2
ENTRY_INDEX = 5
D = Decimal


def _session(index: int) -> date:
    return FIRST + timedelta(days=index)


def _bars(rows, symbol="AAA") -> tuple[HistoricalBar, ...]:
    out = []
    for index, (o, h, l, c) in enumerate(rows):
        day = _session(index)
        out.append(HistoricalBar(
            symbol=symbol, session_date=day, open=D(str(o)), high=D(str(h)), low=D(str(l)), close=D(str(c)),
            volume=1_000_000, available_at=datetime.combine(day, time(21), tzinfo=timezone.utc),
        ))
    return tuple(out)


def _signal(symbol="AAA", *, stop="94", target=None, holding=None, signal_exit=None, limit="100") -> EntrySignal:
    return EntrySignal(
        signal_id=f"sig-{symbol}", symbol=symbol, generated_after_session=_session(ENTRY_INDEX - 1),
        limit_price=D(limit), quantity_hint=D("1000000"), initial_stop_reference=D(stop),
        target_reference=D(target) if target is not None else None, maximum_holding_sessions=holding,
        signal_exit=signal_exit,
    )


def _config(symbols=("AAA",), rows_len=12, **overrides) -> BacktestConfiguration:
    kwargs = dict(
        start_date=_session(0), end_date=_session(rows_len - 1), symbols=symbols, initial_cash=D("100000"),
        atr_period=2, maximum_holding_market_days=20,
    )
    kwargs.update(overrides)
    return BacktestConfiguration(**kwargs)  # type: ignore[arg-type]


def _run(rows, *, signals=None, symbols=("AAA",), **overrides):
    bars = {symbol: _bars(rows, symbol) for symbol in symbols}
    config = _config(symbols, rows_len=len(rows), **overrides)
    signals = signals if signals is not None else (_signal(),)
    return run_backtest(
        configuration=config, data_provider=FixtureHistoricalDataProvider(bars), signals=tuple(signals),
    )


def _sells(result):
    return [fill for fill in result.fills if fill.side == "SELL"]


def _buys(result):
    return [fill for fill in result.fills if fill.side == "BUY"]


# -- configuration hash and validation ------------------------------------------------------------


def test_default_options_equal_the_legacy_configuration_hash():
    explicit = _config(
        trailing_stop=True, use_target=True, max_open_positions=None, max_symbol_equity_fraction=None,
        stop_slippage_multiplier=D("1"),
    )
    assert _configuration_hash(explicit) == _configuration_hash(_config())


@pytest.mark.parametrize("override", [
    {"trailing_stop": False}, {"use_target": False}, {"max_open_positions": 3},
    {"max_symbol_equity_fraction": D("0.1")}, {"stop_slippage_multiplier": D("2")},
])
def test_each_non_default_option_changes_the_configuration_hash(override):
    assert _configuration_hash(_config(**override)) != _configuration_hash(_config())


def test_distinct_option_values_hash_differently():
    assert _configuration_hash(_config(max_open_positions=3)) != _configuration_hash(_config(max_open_positions=4))
    assert _configuration_hash(_config(stop_slippage_multiplier=D("2"))) != \
        _configuration_hash(_config(stop_slippage_multiplier=D("3")))


def test_signal_set_hash_ignores_an_absent_signal_exit_but_not_a_present_one():
    plain = _signal()
    with_exit = _signal(signal_exit=SignalExitRule(kind="close_above_sma", sma_days=5))
    other_exit = _signal(signal_exit=SignalExitRule(kind="close_above_sma", sma_days=10))
    assert _signal_set_hash((plain,)) == _signal_set_hash((_signal(signal_exit=None),))
    assert len({_signal_set_hash((plain,)), _signal_set_hash((with_exit,)), _signal_set_hash((other_exit,))}) == 3


@pytest.mark.parametrize("override", [
    {"max_open_positions": 0}, {"max_open_positions": -1},
    {"max_symbol_equity_fraction": D("0")}, {"max_symbol_equity_fraction": D("-0.1")},
    {"max_symbol_equity_fraction": D("1.01")},
    {"stop_slippage_multiplier": D("0.99")}, {"stop_slippage_multiplier": D("0")},
])
def test_invalid_option_values_are_rejected(override):
    with pytest.raises(BacktestError):
        _config(**override)


def test_boundary_option_values_are_accepted():
    _config(max_open_positions=1, max_symbol_equity_fraction=D("1"), stop_slippage_multiplier=D("1"))


@pytest.mark.parametrize("kwargs", [
    {"kind": "close_above_sma"}, {"kind": "close_above_sma", "sma_days": 0},
    {"kind": "close_above_sma", "sma_days": 5, "level": D("1")},
    {"kind": "close_at_or_above_level"}, {"kind": "close_at_or_above_level", "level": D("0")},
    {"kind": "close_at_or_above_level", "level": D("5"), "sma_days": 3}, {"kind": "bogus", "sma_days": 3},
])
def test_invalid_signal_exit_rules_are_rejected(kwargs):
    with pytest.raises(BacktestError):
        SignalExitRule(**kwargs)


# -- trailing stop --------------------------------------------------------------------------------

RALLY_THEN_DIP = WARMUP + [
    (100, 101, 99, 100),     # 5 entry session
    (113, 120, 112, 118),    # 6 big rally: default ATR ratchet lifts the stop well above 94
    (118, 119, 95, 100),     # 7 dips to 95: above the fixed 94 stop, below the ratcheted one
    (100, 101, 99, 100),     # 8
    (100, 101, 99, 100),     # 9
    (100, 101, 99, 100),     # 10
    (100, 101, 99, 100),     # 11
]


def test_default_trailing_stop_ratchets_and_exits_at_the_raised_stop():
    result = _run(RALLY_THEN_DIP, signals=(_signal(target="200"),))
    (sell,) = _sells(result)
    assert sell.exit_reason == "HARD_OR_TRAILING_STOP"
    assert sell.market_date == _session(7)
    assert sell.fill_price > D("94")


def test_no_trailing_keeps_the_original_stop():
    result = _run(RALLY_THEN_DIP, signals=(_signal(target="200", holding=20),), trailing_stop=False)
    # the 95 low never touches the fixed 94 stop, so the position is still held after the dip
    assert not [s for s in _sells(result) if s.exit_reason == "HARD_OR_TRAILING_STOP"]
    assert not _sells(result)  # still open at the end of the data
    assert len(_buys(result)) == 1


def test_no_trailing_still_exits_at_the_original_stop_when_touched():
    rows = RALLY_THEN_DIP[:8] + [(100, 101, 93, 96)] + RALLY_THEN_DIP[9:]
    result = _run(rows, signals=(_signal(target="200", holding=20),), trailing_stop=False)
    (sell,) = _sells(result)
    assert (sell.exit_reason, sell.market_date, sell.fill_price) == ("HARD_OR_TRAILING_STOP", _session(8), D("94"))


# -- target ---------------------------------------------------------------------------------------

TARGET_TOUCH = WARMUP + [
    (100, 101, 99, 100),     # 5 entry
    (101, 111, 100, 105),    # 6 high 111 reaches a 108 target (and never the 94 stop)
] + [(105, 106, 104, 105)] * 5


def test_default_use_target_exits_at_the_target():
    result = _run(TARGET_TOUCH, signals=(_signal(target="108", holding=20),), trailing_stop=False)
    (sell,) = _sells(result)
    assert (sell.exit_reason, sell.fill_price) == ("FINAL_TARGET", D("108"))


def test_no_target_never_exits_at_target_even_for_a_signal_or_atr_target():
    for signal in (_signal(target="108", holding=20), _signal(holding=20)):
        result = _run(TARGET_TOUCH, signals=(signal,), use_target=False, trailing_stop=False)
        assert all(s.exit_reason != "FINAL_TARGET" for s in _sells(result))
        assert not _sells(result)


def test_no_target_does_not_reject_a_signal_whose_target_would_be_invalid():
    # a target at or below the fill price is INVALID_STRATEGY_TARGET by default but moot when targets are off
    bad = _signal(target="99", holding=20)
    assert _run(TARGET_TOUCH, signals=(bad,))
    default = _run(TARGET_TOUCH, signals=(bad,), trailing_stop=False)
    assert default.rejected_entries[0]["reason"] == "INVALID_STRATEGY_TARGET"
    off = _run(TARGET_TOUCH, signals=(bad,), use_target=False, trailing_stop=False)
    assert len(_buys(off)) == 1


# -- caps -----------------------------------------------------------------------------------------

FLAT = WARMUP + [(100, 101, 99, 100)] * 7


def test_max_open_positions_rejects_new_entries_once_the_cap_is_reached():
    signals = (_signal("AAA", holding=20), _signal("BBB", holding=20))
    uncapped = _run(FLAT, signals=signals, symbols=("AAA", "BBB"))
    assert len(_buys(uncapped)) == 2
    capped = _run(FLAT, signals=signals, symbols=("AAA", "BBB"), max_open_positions=1)
    assert len(_buys(capped)) == 1
    (rejection,) = capped.rejected_entries
    assert rejection["reason"] == "MAX_OPEN_POSITIONS"
    assert rejection["signal_id"] != _buys(capped)[0].order_id.removeprefix("bt-order-")


def test_max_open_positions_frees_a_slot_when_a_position_exits():
    first = _signal("AAA", holding=1)
    later = EntrySignal(
        signal_id="sig-BBB", symbol="BBB", generated_after_session=_session(ENTRY_INDEX + 1),
        limit_price=D("100"), quantity_hint=D("1000000"), initial_stop_reference=D("94"), maximum_holding_sessions=5,
    )
    result = _run(FLAT, signals=(first, later), symbols=("AAA", "BBB"), max_open_positions=1)
    assert len(_buys(result)) == 2 and not result.rejected_entries


def test_max_symbol_equity_fraction_caps_position_notional():
    uncapped = _run(FLAT, signals=(_signal(holding=20),))
    capped = _run(FLAT, signals=(_signal(holding=20),), max_symbol_equity_fraction=D("0.05"))
    (full,) = _buys(uncapped)
    (small,) = _buys(capped)
    assert full.quantity == D("166")  # risk-sized: 1% of 100k over a 6 point stop
    assert small.quantity == D("50")  # 5% of 100k at 100 per share
    assert small.quantity * small.fill_price <= D("100000") * D("0.05")


def test_a_cap_too_small_for_one_share_rejects_the_entry():
    result = _run(FLAT, signals=(_signal(holding=20),), max_symbol_equity_fraction=D("0.0005"))
    assert not _buys(result)
    assert result.rejected_entries[0]["reason"] == "ZERO_SHARES_AT_RISK_CAP"


# -- stop slippage --------------------------------------------------------------------------------

STOP_TOUCH = WARMUP + [(100, 101, 99, 100), (100, 101, 93, 95)] + [(95, 96, 94.5, 95)] * 5
GAP_DOWN = WARMUP + [(100, 101, 99, 100), (92, 93, 91, 92)] + [(92, 93, 91, 92)] * 5
TIME_EXIT = WARMUP + [(100, 101, 99, 100), (100, 101, 99, 100), (100, 101, 99, 100)] + [(100, 101, 99, 100)] * 4


def _slip(price: str, bps: str) -> Decimal:
    return D(price) * (D("1") - D(bps) / D("10000"))


def test_stop_slippage_multiplier_doubles_slippage_on_a_stop_exit():
    result = _run(STOP_TOUCH, slippage_bps=D("10"), stop_slippage_multiplier=D("2"), trailing_stop=False)
    (sell,) = _sells(result)
    assert sell.exit_reason == "HARD_OR_TRAILING_STOP"
    assert sell.fill_price == _slip("94", "20")
    assert sell.slippage == (D("94") - sell.fill_price) * sell.quantity


def test_stop_slippage_multiplier_doubles_slippage_on_a_stop_gap_exit():
    result = _run(GAP_DOWN, slippage_bps=D("10"), stop_slippage_multiplier=D("2"), trailing_stop=False)
    (sell,) = _sells(result)
    assert sell.exit_reason == "STOP_GAP"
    assert sell.fill_price == _slip("92", "20")


def test_stop_slippage_multiplier_does_not_touch_time_or_signal_exits():
    time_result = _run(TIME_EXIT, signals=(_signal(holding=2),), slippage_bps=D("10"), stop_slippage_multiplier=D("2"))
    (time_sell,) = _sells(time_result)
    assert time_sell.exit_reason == "MAXIMUM_HOLDING_PERIOD" and time_sell.fill_price == _slip("100", "10")
    rule = SignalExitRule(kind="close_above_sma", sma_days=3)
    rows = WARMUP + [(100, 104, 99, 103), (104, 105, 102, 104)] + [(104, 105, 102, 104)] * 5
    sig_result = _run(rows, signals=(_signal(signal_exit=rule),), slippage_bps=D("10"), stop_slippage_multiplier=D("2"))
    (sig_sell,) = _sells(sig_result)
    assert sig_sell.exit_reason == "SIGNAL_EXIT" and sig_sell.fill_price == _slip("104", "10")


def test_default_multiplier_keeps_stop_slippage_equal_to_base_slippage():
    result = _run(STOP_TOUCH, slippage_bps=D("10"), trailing_stop=False)
    (sell,) = _sells(result)
    assert sell.fill_price == _slip("94", "10")


def test_engine_default_slippage_is_still_zero():
    assert BacktestConfiguration(
        start_date=_session(0), end_date=_session(1), symbols=("AAA",), initial_cash=D("1"),
    ).slippage_bps == 0


# -- signal exits ---------------------------------------------------------------------------------

SMA3 = SignalExitRule(kind="close_above_sma", sma_days=3)
# entry-session close 103 is above the SMA3 of (100, 100, 103) = 101 -> exit at the next open
SIGNAL_ON_ENTRY_DAY = WARMUP + [(100, 104, 99, 103), (104, 105, 102, 104)] + [(104, 105, 102, 104)] * 5


def test_signal_exit_executes_at_the_next_session_open_with_signal_exit_reason():
    result = _run(SIGNAL_ON_ENTRY_DAY, signals=(_signal(signal_exit=SMA3, holding=10),))
    (sell,) = _sells(result)
    assert sell.exit_reason == "SIGNAL_EXIT"
    assert sell.market_date == _session(ENTRY_INDEX + 1)
    assert sell.fill_price == D("104")  # the next open, not the signal-day close


def test_signal_exit_is_not_taken_when_the_condition_never_holds():
    flat = WARMUP + [(100, 101, 99, 100)] * 7  # close == SMA is not "above"
    result = _run(flat, signals=(_signal(signal_exit=SMA3, holding=2),))
    (sell,) = _sells(result)
    assert sell.exit_reason == "MAXIMUM_HOLDING_PERIOD"


def test_signal_exit_on_a_later_close_exits_at_the_following_open():
    rows = WARMUP + [(100, 101, 99, 100), (100, 101, 99, 100), (100, 108, 99, 106), (103, 104, 100, 102)] + \
        [(102, 103, 101, 102)] * 3
    result = _run(rows, signals=(_signal(signal_exit=SMA3, holding=10),), use_target=False)
    (sell,) = _sells(result)
    assert (sell.exit_reason, sell.market_date, sell.fill_price) == ("SIGNAL_EXIT", _session(8), D("103"))


def test_level_signal_exit_fires_on_a_close_at_or_above_the_level():
    rule = SignalExitRule(kind="close_at_or_above_level", level=D("105"))
    rows = WARMUP + [(100, 101, 99, 100), (101, 107, 100, 105), (103, 104, 100, 102)] + [(102, 103, 101, 102)] * 4
    result = _run(rows, signals=(_signal(signal_exit=rule, holding=10),), use_target=False)
    (sell,) = _sells(result)
    assert (sell.exit_reason, sell.market_date, sell.fill_price) == ("SIGNAL_EXIT", _session(7), D("103"))


def test_sma_signal_exit_uses_only_closes_up_to_the_evaluated_session():
    # a huge later close must not influence whether the entry-session close exited
    changed = list(SIGNAL_ON_ENTRY_DAY)
    changed[-1] = (104, 5000, 102, 4000)
    base = _run(SIGNAL_ON_ENTRY_DAY, signals=(_signal(signal_exit=SMA3, holding=10),))
    shifted = _run(changed, signals=(_signal(signal_exit=SMA3, holding=10),))
    assert _sells(base)[0].market_date == _sells(shifted)[0].market_date == _session(ENTRY_INDEX + 1)


def test_stop_gap_beats_a_pending_signal_exit():
    rows = WARMUP + [(100, 104, 99, 103), (92, 93, 90, 91)] + [(91, 92, 90, 91)] * 5
    result = _run(rows, signals=(_signal(signal_exit=SMA3, holding=10),), trailing_stop=False)
    (sell,) = _sells(result)
    assert (sell.exit_reason, sell.fill_price) == ("STOP_GAP", D("92"))


def test_stop_beats_a_pending_signal_exit_on_an_ambiguous_bar():
    rows = WARMUP + [(100, 104, 99, 103), (104, 105, 93, 104)] + [(104, 105, 102, 104)] * 5
    result = _run(rows, signals=(_signal(signal_exit=SMA3, holding=10),), trailing_stop=False)
    (sell,) = _sells(result)
    assert (sell.exit_reason, sell.fill_price) == ("HARD_OR_TRAILING_STOP", D("94"))


def test_signal_exit_beats_the_time_exit_on_the_same_session():
    result = _run(SIGNAL_ON_ENTRY_DAY, signals=(_signal(signal_exit=SMA3, holding=1),))
    (sell,) = _sells(result)
    assert sell.exit_reason == "SIGNAL_EXIT"
    without = _run(SIGNAL_ON_ENTRY_DAY, signals=(_signal(holding=1),))
    assert _sells(without)[0].exit_reason == "MAXIMUM_HOLDING_PERIOD"


def test_time_exit_still_fires_when_no_signal_exit_is_pending():
    rows = WARMUP + [(100, 101, 99, 100)] * 7
    result = _run(rows, signals=(_signal(signal_exit=SMA3, holding=3),))
    (sell,) = _sells(result)
    assert sell.exit_reason == "MAXIMUM_HOLDING_PERIOD"
    assert sell.market_date == _session(ENTRY_INDEX + 3)


def test_signal_exit_without_the_volatile_options_leaves_a_target_and_trail_in_place():
    # a signal exit alone does not turn off the legacy target: this is the default engine path
    rows = WARMUP + [(100, 101, 99, 100), (101, 111, 100, 105)] + [(105, 106, 104, 105)] * 5
    result = _run(rows, signals=(_signal(target="108", signal_exit=SMA3, holding=10),))
    (sell,) = _sells(result)
    assert sell.exit_reason == "FINAL_TARGET"


# -- adapter and builder --------------------------------------------------------------------------

NOW = datetime(2026, 7, 11, 21, 0, 0, tzinfo=timezone.utc)


def _strategy_signal(reasons, factors=None, strategy_id="volatile_swing") -> StrategySignal:
    return StrategySignal(
        strategy_id=strategy_id, strategy_version="1.0.0", symbol="AAA", signal_timestamp=NOW,
        data_as_of=datetime.combine(_session(4), time(21), tzinfo=timezone.utc), status=StrategyStatus.ELIGIBLE,
        signal_strength=0.5, entry_reference=D("100"), limit_reference=D("100"), invalidation_price=D("94"),
        initial_stop_reference=D("94"), target_reference=None, expected_holding_period=5,
        reason_codes=tuple(reasons), factor_values=dict(factors or {}), data_quality="complete",
        configuration_hash="cfg",
    )


def test_adapter_carries_an_sma_signal_exit():
    entry = strategy_signal_to_entry_signal(_strategy_signal(("setup:A", "signal_exit:close_above_sma_5")))
    assert entry.signal_exit == SignalExitRule(kind="close_above_sma", sma_days=5)


@pytest.mark.parametrize("code", ("range_midpoint", "range_top"))
def test_adapter_carries_a_range_signal_exit_using_the_exit_level_factor(code):
    entry = strategy_signal_to_entry_signal(
        _strategy_signal(("setup:B", f"signal_exit:{code}"), {"exit_level": 107.5}),
    )
    assert entry.signal_exit == SignalExitRule(kind="close_at_or_above_level", level=D("107.5"))


def test_adapter_leaves_signals_without_a_signal_exit_untouched():
    entry = strategy_signal_to_entry_signal(
        _strategy_signal(("breakout_confirmed",), strategy_id="momentum_breakout"),
    )
    assert entry.signal_exit is None
    assert signal_exit_rule_from_signal(_strategy_signal(("setup:A",))) is None


@pytest.mark.parametrize("reasons,factors", [
    (("signal_exit:close_above_sma_x",), {}), (("signal_exit:close_above_sma_0",), {}),
    (("signal_exit:range_midpoint",), {}), (("signal_exit:range_top",), {"exit_level": 0.0}),
    (("signal_exit:something_else",), {}),
    (("signal_exit:close_above_sma_5", "signal_exit:range_top"), {"exit_level": 5.0}),
])
def test_adapter_fails_closed_on_a_malformed_signal_exit(reasons, factors):
    with pytest.raises(BacktestError):
        strategy_signal_to_entry_signal(_strategy_signal(reasons, factors))


def test_backtest_configuration_builder_sets_the_strategy_costs_and_options():
    swing = VolatileSwingConfig(
        enabled=True, setup_a_rsi2_entry=D("10"), setup_a_exit_sma_days=5,
        setup_b_range_entry_fraction=D("0.2"), setup_b_range_exit="midpoint",
    )
    config = volatile_swing_backtest_configuration(
        swing, start_date=date(2024, 1, 2), end_date=date(2024, 6, 28), symbols=("AAA",), initial_cash=D("100000"),
    )
    assert (config.slippage_bps, config.stop_slippage_multiplier) == (D("10"), D("2"))
    assert (config.trailing_stop, config.use_target) == (False, False)
    assert (config.max_open_positions, config.max_symbol_equity_fraction) == (6, D("0.10"))
    assert (config.atr_period, config.initial_stop_multiple, config.risk_fraction) == (14, D("3"), D("0.0075"))
    assert config.maximum_holding_market_days == 5
    assert _configuration_hash(config) != _configuration_hash(
        BacktestConfiguration(start_date=config.start_date, end_date=config.end_date, symbols=("AAA",), initial_cash=D("100000")),
    )


# -- ranked slot filling (review finding, PR 47) ---------------------------------------------------
# The engine took competing entries in signal-id order, so the strategy's rank (lowest RSI(2) first) was
# lost whenever fewer slots were free than there were candidates.


def test_entry_priority_absent_leaves_the_signal_set_hash_unchanged_and_present_changes_it():
    plain = _signal()
    ranked = EntrySignal(**{**plain.__dict__, "entry_priority": 0})
    other = EntrySignal(**{**plain.__dict__, "entry_priority": 1})
    assert _signal_set_hash((plain,)) == _signal_set_hash((_signal(),))
    assert len({_signal_set_hash((plain,)), _signal_set_hash((ranked,)), _signal_set_hash((other,))}) == 3


@pytest.mark.parametrize("bad", [-1, True, 1.5])
def test_entry_priority_must_be_a_non_negative_integer(bad):
    with pytest.raises(BacktestError, match="entry_priority"):
        EntrySignal(**{**_signal().__dict__, "entry_priority": bad})


def test_engine_fills_a_contested_slot_by_entry_priority_not_signal_id():
    first = EntrySignal(**{**_signal("AAA", holding=20).__dict__, "signal_id": "sig-a", "entry_priority": 1})
    second = EntrySignal(**{**_signal("BBB", holding=20).__dict__, "signal_id": "sig-b", "entry_priority": 0})
    result = _run(FLAT, signals=(first, second), symbols=("AAA", "BBB"), max_open_positions=1)
    assert [fill.symbol for fill in _buys(result)] == ["BBB"]
    legacy = _run(
        FLAT, signals=(_signal("AAA", holding=20), _signal("BBB", holding=20)), symbols=("AAA", "BBB"),
        max_open_positions=1,
    )
    assert [fill.symbol for fill in _buys(legacy)] == ["AAA"]  # no ranks: unchanged signal-id order


def _ranked_signal(symbol: str, rsi2: float, session_index: int) -> StrategySignal:
    return StrategySignal(
        strategy_id="volatile_swing", strategy_version="1.0.0", symbol=symbol, signal_timestamp=NOW,
        data_as_of=datetime.combine(_session(session_index), time(21), tzinfo=timezone.utc),
        status=StrategyStatus.ELIGIBLE, signal_strength=0.5, entry_reference=D("100"), limit_reference=D("100"),
        invalidation_price=D("94"), initial_stop_reference=D("94"), target_reference=None,
        expected_holding_period=5, reason_codes=("setup:A", "entry:rsi2_below_threshold", "signal_exit:close_above_sma_5"),
        factor_values={"rsi2": rsi2, "atr": 2.0, "close": 100.0}, data_quality="complete", configuration_hash="cfg",
    )


def test_five_open_positions_leave_the_sixth_slot_to_the_strategy_ranked_winner():
    from trading_research.backtesting import volatile_swing_report as vr
    from trading_research.strategies.backtest_adapter import run_strategy_backtest
    from trading_research.strategies.contracts import derive_strategy_signal_content_id

    held = [_ranked_signal(f"H{i}", 1.0, ENTRY_INDEX - 1) for i in range(5)]
    best = _ranked_signal("BEST", 1.0, ENTRY_INDEX + 1)
    # A worse-ranked rival whose content id sorts first, so signal-id order would pick it.
    rival = next(
        candidate for candidate in (_ranked_signal(f"R{i}", 8.0, ENTRY_INDEX + 1) for i in range(50))
        if derive_strategy_signal_content_id(candidate) < derive_strategy_signal_content_id(best)
    )
    symbols = tuple(sorted({s.symbol for s in (*held, best, rival)}))
    rows = WARMUP + [(100, 101, 99, 100)] * 9
    config = _config(symbols, rows_len=len(rows), max_open_positions=6, risk_fraction=D("0.001"))
    provider = FixtureHistoricalDataProvider({symbol: _bars(rows, symbol) for symbol in symbols})
    signals = vr._rank_signals((rival, *held, best))

    def entered(preserve: bool) -> list[str]:
        result = run_strategy_backtest(
            strategy_id="volatile_swing", signals=signals, configuration=config, data_provider=provider,
            preserve_signal_order=preserve,
        )
        return sorted(f.symbol for f in _buys(result.backtest_result) if f.market_date == _session(ENTRY_INDEX + 2))

    assert entered(True) == ["BEST"]
    assert entered(False) == [rival.symbol]  # the defect: signal-id order took the worse-ranked rival


def test_the_volatile_swing_runner_preserves_its_ranking_into_the_engine(monkeypatch):
    from trading_research.backtesting import volatile_swing_report as vr

    captured: dict = {}

    def fake_run_strategy_backtest(**kwargs):
        captured.update(kwargs)
        return "result"

    monkeypatch.setattr(vr, "run_strategy_backtest", fake_run_strategy_backtest)
    monkeypatch.setattr(vr, "profile_hash", lambda _config: "profile")
    config = VolatileSwingConfig(
        enabled=True, setup_a_rsi2_entry=D("10"), setup_a_exit_sma_days=5, setup_b_range_entry_fraction=D("0.20"),
        setup_b_range_exit="midpoint",
    )
    vr.run_configuration(
        config, "base_A", _session(0), _session(5), universe={}, earnings={}, covered=(), provider=None,
        bars={}, benchmark="SPY", screening_config=None, snapshot_hash="h", initial_cash=D("100000"),
    )
    assert captured["preserve_signal_order"] is True


def test_rank_signals_orders_each_session_without_capping():
    from trading_research.backtesting import volatile_swing_report as vr

    day_one = [_ranked_signal(f"S{i}", float(9 - i), 4) for i in range(8)]
    day_two = [_ranked_signal("T0", 5.0, 5), _ranked_signal("T1", 2.0, 5)]
    ranked = vr._rank_signals((*day_two, *day_one))
    assert [s.symbol for s in ranked] == [f"S{i}" for i in reversed(range(8))] + ["T1", "T0"]
    counts = vr._session_signal_counts(ranked, 6)
    assert counts[_session(4)] == 6 and counts[_session(5)] == 2
