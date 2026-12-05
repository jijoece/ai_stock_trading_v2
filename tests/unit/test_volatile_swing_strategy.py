"""volatile_swing scanner (plan 4.2, 4.3, 4.5, 4.6): setups A and B, guards, slot ordering, sizing.

Offline and fixture-based: no broker, model or network access.
"""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from typing import Any

import pytest

from trading_research.backtesting.models import HistoricalBar
from trading_research.backtesting.volatile_universe import UniverseSessionResult
from trading_research.evaluation.market_calendar import add_trading_days
from trading_research.models.trading_models import PortfolioState
from trading_research.strategies.config import StrategyConfigError, VolatileSwingConfig
from trading_research.strategies.contracts import (
    StrategyContext,
    StrategyMarketData,
    StrategySignal,
    StrategyStatus,
    derive_strategy_signal_content_id,
)
from trading_research.strategies.volatile_swing import (
    VolatileSwingStrategy,
    cap_open_slots,
    MAX_REPORT_GAP_DAYS,
    earnings_blocks_entry,
    earnings_window_covered,
    order_candidates,
    position_size,
)

from tests.unit._strategy_test_helpers import (
    NOW,
    failing_screening_result,
    passing_screening_result,
    stale_screening_result,
)

SYMBOL = "TEST"


def _weekdays(n: int, start: date = date(2023, 1, 2)) -> list[date]:
    days: list[date] = []
    day = start
    while len(days) < n:
        if day.weekday() < 5:
            days.append(day)
        day += timedelta(days=1)
    return days


def _bars(
    closes: list[float], *, highs: list[float] | None = None, lows: list[float] | None = None,
    symbol: str = SYMBOL, start: date = date(2023, 1, 2),
) -> tuple[HistoricalBar, ...]:
    out = []
    for i, session in enumerate(_weekdays(len(closes), start)):
        close = closes[i]
        opn = closes[i - 1] if i else close
        high = max(highs[i] if highs else close * 1.01, close, opn)
        low = min(lows[i] if lows else close * 0.99, close, opn)
        out.append(HistoricalBar(
            symbol=symbol, session_date=session, open=Decimal(str(round(opn, 4))),
            high=Decimal(str(round(high, 4))), low=Decimal(str(round(low, 4))),
            close=Decimal(str(round(close, 4))), volume=1_000_000,
            available_at=datetime.combine(session, datetime.min.time(), tzinfo=timezone.utc) + timedelta(hours=21),
        ))
    return tuple(out)


def _config(**overrides) -> VolatileSwingConfig:
    values: dict[str, Any] = dict(
        enabled=True, setup_a_rsi2_entry=Decimal("10"), setup_a_exit_sma_days=5,
        setup_b_range_entry_fraction=Decimal("0.20"), setup_b_range_exit="midpoint",
        configuration_hash="cfg-hash",
    )
    values.update(overrides)
    return VolatileSwingConfig(**values)


def _a_closes(tail: list[float]) -> list[float]:
    return [100.0 if i % 2 == 0 else 101.0 for i in range(80)] + tail


def _b_bars(tail_closes: list[float], *, highs_override: dict[int, float] | None = None) -> tuple[HistoricalBar, ...]:
    """A steady 95-105 range (ATR 10, width 10) with closes inside it, then `tail_closes`."""
    closes = [99.0 if i % 2 == 0 else 101.0 for i in range(80)] + tail_closes
    highs = [105.0] * len(closes)
    lows = [95.0] * len(closes)
    for index, value in (highs_override or {}).items():
        highs[index] = value
    return _bars(closes, highs=highs, lows=lows)


def _universe(bars: tuple[HistoricalBar, ...], *, eligible: bool = True, symbol: str = SYMBOL) -> dict[date, UniverseSessionResult]:
    return {
        bar.session_date: UniverseSessionResult(
            session=bar.session_date, eligible=(symbol,) if eligible else (), ranks={symbol: 1},
            exclusions={} if eligible else {symbol: ("not_top_volatility",)},
        )
        for bar in bars
    }


def _bracketing_earnings(bars) -> dict[str, tuple[date, ...]]:
    """Two recorded reports that bracket (and so cover) every holding window near the last bar."""
    last = bars[-1].session_date
    return {SYMBOL: (last - timedelta(days=45), last + timedelta(days=60))}


def _strategy(bars, config=None, *, eligible=True, earnings=None, covered=(SYMBOL,)) -> VolatileSwingStrategy:
    return VolatileSwingStrategy(
        config or _config(), universe=_universe(bars, eligible=eligible),
        earnings=_bracketing_earnings(bars) if earnings is None else earnings, earnings_covered=covered,
    )


def _evaluate(strategy, bars, *, screening=None, portfolio=None, now=None) -> StrategySignal:
    context = StrategyContext(
        now=now or bars[-1].available_at + timedelta(minutes=1),
        screening_result=screening or passing_screening_result(SYMBOL), portfolio=portfolio,
    )
    return strategy.evaluate(SYMBOL, StrategyMarketData(symbol=SYMBOL, bars=bars), context)


A_ONLY = dict(enabled_setups=("A",))
B_ONLY = dict(enabled_setups=("B",))


# ---- setup A -----------------------------------------------------------------------------------

def test_setup_a_enters_on_oversold_rsi2_and_carries_exit_rule():
    bars = _bars(_a_closes([96.0, 91.0]))
    signal = _evaluate(_strategy(bars, _config(**A_ONLY)), bars)
    assert signal.status is StrategyStatus.ELIGIBLE
    assert "setup:A" in signal.reason_codes and "entry:rsi2_below_threshold" in signal.reason_codes
    assert "signal_exit:close_above_sma_5" in signal.reason_codes
    assert signal.factor_values["rsi2"] < 10 and signal.factor_values["exit_sma_days"] == 5.0
    assert 0.0 < signal.signal_strength <= 1.0


def test_setup_a_exit_sma_days_follows_config():
    bars = _bars(_a_closes([96.0, 91.0]))
    signal = _evaluate(_strategy(bars, _config(setup_a_exit_sma_days=3, **A_ONLY)), bars)
    assert "signal_exit:close_above_sma_3" in signal.reason_codes
    assert signal.factor_values["exit_sma_days"] == 3.0


def test_setup_a_rsi_threshold_is_configurable():
    bars = _bars(_a_closes([96.0, 91.0]))
    rsi2 = _evaluate(_strategy(bars, _config(**A_ONLY)), bars).factor_values["rsi2"]
    above = Decimal(str(rsi2 + 0.5))
    assert _evaluate(_strategy(bars, _config(setup_a_rsi2_entry=above, **A_ONLY)), bars).status is StrategyStatus.ELIGIBLE
    # a quiet tail: neither RSI(2) under a low threshold nor the lower band fires
    mild = _bars(_a_closes([100.0, 100.5]))
    signal = _evaluate(_strategy(mild, _config(setup_a_rsi2_entry=Decimal("2"), **A_ONLY)), mild)
    assert signal.status is StrategyStatus.NOT_ELIGIBLE


def test_setup_a_enters_on_lower_bollinger_band_alone():
    bars = _bars(_a_closes([90.0]))
    signal = _evaluate(_strategy(bars, _config(setup_a_rsi2_entry=Decimal("0.5"), **A_ONLY)), bars)
    assert signal.status is StrategyStatus.ELIGIBLE
    assert "entry:below_lower_band" in signal.reason_codes
    assert "entry:rsi2_below_threshold" not in signal.reason_codes
    assert signal.factor_values["close"] < signal.factor_values["bollinger_lower"]


def test_setup_a_no_signal_in_a_quiet_market():
    bars = _bars(_a_closes([100.0]))
    signal = _evaluate(_strategy(bars, _config(**A_ONLY)), bars)
    assert signal.status is StrategyStatus.NOT_ELIGIBLE
    assert signal.limit_reference is None and signal.initial_stop_reference is None


def test_signal_fields_limit_stop_no_target_holding_period():
    bars = _bars(_a_closes([96.0, 91.0]))
    signal = _evaluate(_strategy(bars, _config(**A_ONLY)), bars)
    close = bars[-1].close
    assert signal.limit_reference == close and signal.entry_reference == close
    atr = Decimal(str(signal.factor_values["atr"]))
    assert signal.initial_stop_reference == signal.invalidation_price
    assert abs(signal.initial_stop_reference - (close - 3 * atr)) < Decimal("0.001")
    assert signal.target_reference is None
    assert signal.expected_holding_period == 5
    assert signal.data_as_of == bars[-1].available_at


def test_atr_stop_multiple_and_holding_days_follow_config():
    bars = _bars(_a_closes([96.0, 91.0]))
    signal = _evaluate(_strategy(bars, _config(atr_stop_multiple=Decimal("2"), maximum_holding_days=3, **A_ONLY)), bars)
    atr = Decimal(str(signal.factor_values["atr"]))
    assert abs(signal.initial_stop_reference - (bars[-1].close - 2 * atr)) < Decimal("0.001")
    assert signal.expected_holding_period == 3


# ---- setup B -----------------------------------------------------------------------------------

def test_setup_b_enters_near_the_bottom_of_a_steady_range():
    bars = _b_bars([95.5])
    signal = _evaluate(_strategy(bars, _config(**B_ONLY)), bars)
    assert signal.status is StrategyStatus.ELIGIBLE
    assert "setup:B" in signal.reason_codes and "signal_exit:range_midpoint" in signal.reason_codes
    assert signal.factor_values["range_high"] == 105.0 and signal.factor_values["range_low"] == 95.0
    assert signal.factor_values["range_position"] == pytest.approx(0.05)
    assert signal.factor_values["exit_level"] == 100.0  # frozen at the signal, the midpoint
    assert signal.limit_reference == Decimal("95.5")
    assert signal.initial_stop_reference == Decimal("65.5")  # ATR is exactly 10
    assert signal.target_reference is None and signal.expected_holding_period == 5


def test_setup_b_top_exit_uses_the_range_top():
    bars = _b_bars([95.5])
    signal = _evaluate(_strategy(bars, _config(setup_b_range_exit="top", **B_ONLY)), bars)
    assert "signal_exit:range_top" in signal.reason_codes and signal.factor_values["exit_level"] == 105.0


def test_setup_b_entry_fraction_gates_the_entry():
    bars = _b_bars([96.5])  # position 0.15
    assert _evaluate(_strategy(bars, _config(**B_ONLY)), bars).status is StrategyStatus.ELIGIBLE
    narrow = _config(setup_b_range_entry_fraction=Decimal("0.10"), **B_ONLY)
    assert _evaluate(_strategy(bars, narrow), bars).status is StrategyStatus.NOT_ELIGIBLE


def test_setup_b_requires_the_close_inside_the_range():
    bars = _b_bars([94.0])  # below the prior range low: a range break, not a reversion
    signal = _evaluate(_strategy(bars, _config(**B_ONLY)), bars)
    assert signal.status is StrategyStatus.NOT_ELIGIBLE


def test_setup_b_rejects_a_range_that_changed_in_the_last_five_sessions():
    bars = _b_bars([96.0, 95.5], highs_override={-3: 108.0})
    signal = _evaluate(_strategy(bars, _config(**B_ONLY)), bars)
    assert signal.status is StrategyStatus.NOT_ELIGIBLE
    assert "setup_b_range_not_steady" in signal.reason_codes


def test_setup_b_rejects_a_range_wider_than_three_atr():
    bars = _b_bars([95.5], highs_override={-10: 140.0})
    signal = _evaluate(_strategy(bars, _config(**B_ONLY)), bars)
    assert signal.status is StrategyStatus.NOT_ELIGIBLE
    assert "setup_b_range_too_wide" in signal.reason_codes


def test_setup_b_accepts_an_old_extreme_that_has_not_changed():
    bars = _b_bars([95.5], highs_override={-10: 108.0})  # width 13 <= 30, unchanged across 5 sessions
    assert _evaluate(_strategy(bars, _config(**B_ONLY)), bars).status is StrategyStatus.ELIGIBLE


def test_setup_a_has_priority_when_both_setups_fire():
    bars = _b_bars([95.5])  # below the lower band (A) and in the range bottom (B)
    both = _evaluate(_strategy(bars, _config()), bars)
    assert both.status is StrategyStatus.ELIGIBLE and "setup:A" in both.reason_codes
    assert "setup:B" not in both.reason_codes
    only_b = _evaluate(_strategy(bars, _config(**B_ONLY)), bars)
    assert "setup:B" in only_b.reason_codes


# ---- guards ------------------------------------------------------------------------------------

def test_symbol_must_be_in_the_t1_universe():
    bars = _bars(_a_closes([96.0, 91.0]))
    signal = _evaluate(_strategy(bars, _config(**A_ONLY), eligible=False), bars)
    assert signal.status is StrategyStatus.NOT_ELIGIBLE
    assert "not_in_volatile_universe" in signal.reason_codes


def test_unscreened_session_fails_closed():
    bars = _bars(_a_closes([96.0, 91.0]))
    strategy = VolatileSwingStrategy(_config(**A_ONLY), universe={}, earnings={}, earnings_covered=(SYMBOL,))
    signal = _evaluate(strategy, bars)
    assert signal.status is StrategyStatus.INCOMPLETE
    assert "universe_session_missing" in signal.reason_codes


def test_universe_is_read_for_the_signal_session_only():
    bars = _bars(_a_closes([96.0, 91.0]))
    universe = _universe(bars)
    universe[bars[-1].session_date] = UniverseSessionResult(
        session=bars[-1].session_date, eligible=(), ranks={}, exclusions={SYMBOL: ("not_top_volatility",)},
    )
    strategy = VolatileSwingStrategy(_config(**A_ONLY), universe=universe, earnings={}, earnings_covered=(SYMBOL,))
    assert _evaluate(strategy, bars).status is StrategyStatus.NOT_ELIGIBLE


def test_no_entry_in_a_symbol_already_held():
    bars = _bars(_a_closes([96.0, 91.0]))
    portfolio = PortfolioState(account_equity=Decimal("25000"), settled_cash=Decimal("25000"), existing_positions={SYMBOL: 10})
    signal = _evaluate(_strategy(bars, _config(**A_ONLY)), bars, portfolio=portfolio)
    assert signal.status is StrategyStatus.NOT_ELIGIBLE and "already_held" in signal.reason_codes
    flat = PortfolioState(account_equity=Decimal("25000"), settled_cash=Decimal("25000"), existing_positions={SYMBOL: 0})
    assert _evaluate(_strategy(bars, _config(**A_ONLY)), bars, portfolio=flat).status is StrategyStatus.ELIGIBLE


def test_earnings_inside_the_holding_window_blocks_entry():
    bars = _bars(_a_closes([96.0, 91.0]))
    session = bars[-1].session_date
    earnings = {SYMBOL: (add_trading_days(session, 3),)}
    signal = _evaluate(_strategy(bars, _config(**A_ONLY), earnings=earnings), bars)
    assert signal.status is StrategyStatus.NOT_ELIGIBLE and "earnings_in_holding_window" in signal.reason_codes
    assert signal.limit_reference is None


def test_earnings_inputs_come_from_load_earnings_csv_rows(tmp_path):
    from trading_research.strategies.earnings_surprise import CSV_COLUMNS, load_earnings_csv
    from trading_research.strategies.volatile_swing import earnings_inputs

    header = ",".join(CSV_COLUMNS)
    rows = [
        "AAA,2024Q1,2024-02-01,pm,,1.0,1.1,fixture,2024-02-02T00:00:00+00:00",
        "AAA,2024Q2,2024-05-01,pm,,1.0,1.1,fixture,2024-05-02T00:00:00+00:00",
        "BBB,2024Q1,2024-02-10,am,,1.0,0.9,fixture,2024-02-11T00:00:00+00:00",
    ]
    path = tmp_path / "earnings.csv"
    path.write_text(header + "\n" + "\n".join(rows) + "\n")
    dates, covered = earnings_inputs(load_earnings_csv(path))
    assert dates == {"AAA": (date(2024, 2, 1), date(2024, 5, 1)), "BBB": (date(2024, 2, 10),)}
    assert covered == frozenset({"AAA", "BBB"}) and "CCC" not in covered


def test_earnings_window_edges():
    session = date(2024, 3, 11)
    last_blocked = add_trading_days(session, 6)
    assert earnings_blocks_entry(session, (session,), 5)  # reported after the close on the signal day
    assert earnings_blocks_entry(session, (last_blocked,), 5)
    assert not earnings_blocks_entry(session, (add_trading_days(session, 7),), 5)
    assert not earnings_blocks_entry(session, (session - timedelta(days=1),), 5)
    assert not earnings_blocks_entry(session, (), 5)


def test_earnings_outside_the_window_allows_entry():
    bars = _bars(_a_closes([96.0, 91.0]))
    session = bars[-1].session_date
    earnings = {SYMBOL: (session - timedelta(days=30), add_trading_days(session, 40))}
    assert _evaluate(_strategy(bars, _config(**A_ONLY), earnings=earnings), bars).status is StrategyStatus.ELIGIBLE


def test_symbol_without_earnings_coverage_is_excluded_never_assumed_clear():
    bars = _bars(_a_closes([96.0, 91.0]))
    signal = _evaluate(_strategy(bars, _config(**A_ONLY), covered=()), bars)
    assert signal.status is StrategyStatus.NOT_ELIGIBLE and "earnings_not_covered" in signal.reason_codes


# Review finding (PR 47): a symbol with any CSV row was treated as covered for every date, so windows
# before, after or between its recorded reports read as "no earnings".

def _uncovered(earnings_dates: tuple[date, ...], bars=None) -> StrategySignal:
    bars = bars or _bars(_a_closes([96.0, 91.0]))
    signal = _evaluate(_strategy(bars, _config(**A_ONLY), earnings={SYMBOL: earnings_dates}), bars)
    assert signal.status is StrategyStatus.NOT_ELIGIBLE
    assert signal.reason_codes == ("setup:A", "earnings_not_covered")
    assert signal.limit_reference is None
    return signal


def test_a_window_years_before_the_only_recorded_report_is_not_covered():
    # Bars run through 2023; evaluate the same signal shape in 2018 with only a 2025 report recorded.
    bars = _bars(_a_closes([96.0, 91.0]), start=date(2018, 1, 2))
    assert bars[-1].session_date.year == 2018
    _uncovered((date(2025, 12, 10),), bars)


def test_a_window_with_only_future_reports_is_not_covered():
    bars = _bars(_a_closes([96.0, 91.0]))
    session = bars[-1].session_date
    _uncovered((session + timedelta(days=60), session + timedelta(days=150)), bars)


def test_a_window_with_only_historical_reports_is_not_covered():
    bars = _bars(_a_closes([96.0, 91.0]))
    session = bars[-1].session_date
    _uncovered((session - timedelta(days=150), session - timedelta(days=60)), bars)


def test_a_window_inside_an_internal_gap_is_not_covered():
    bars = _bars(_a_closes([96.0, 91.0]))
    session = bars[-1].session_date
    # A missed quarter: the bracketing reports are ~180 days apart.
    _uncovered((session - timedelta(days=90), session + timedelta(days=90)), bars)


def test_window_coverage_boundaries():
    session = date(2024, 3, 11)
    end = add_trading_days(session, 6)
    before = session - timedelta(days=30)
    assert earnings_window_covered(session, (before, before + timedelta(days=MAX_REPORT_GAP_DAYS)), 5)
    assert not earnings_window_covered(session, (before, before + timedelta(days=MAX_REPORT_GAP_DAYS + 1)), 5)
    assert not earnings_window_covered(session, (before, end), 5)  # a report on the last window day
    assert not earnings_window_covered(session, (session, end + timedelta(days=1)), 5)  # nothing before
    assert not earnings_window_covered(session, (), 5)


def test_a_report_years_after_the_decision_never_establishes_coverage():
    """Review finding P2 (fix round 2): coverage reads the next recorded report
    after the window, but only within MAX_REPORT_GAP_DAYS of the last report
    before the decision. A filing years later cannot bracket a past session,
    even when an earlier report exists."""
    session = date(2019, 6, 3)
    before = session - timedelta(days=20)
    for years in (1, 2, 5):
        later = session + timedelta(days=365 * years)
        assert not earnings_window_covered(session, (before, later), 5)
        assert not earnings_window_covered(session, (before - timedelta(days=90), before, later), 5)
    # Whenever coverage holds, its bracketing report lies within one report gap of the decision.
    reports = tuple(date(2018, 1, 1) + timedelta(days=step) for step in range(0, 2000, 91)) + (date(2025, 1, 2),)
    covered = 0
    for offset in range(0, 2600, 3):
        day = date(2018, 1, 2) + timedelta(days=offset)
        if earnings_window_covered(day, reports, 5):
            covered += 1
            following = min(r for r in reports if r > add_trading_days(day, 6))
            assert (following - day).days <= MAX_REPORT_GAP_DAYS
    assert covered > 100  # the property is exercised, not vacuous
    # The 2025 filing never brackets a session after the regular cadence ends (late 2023).
    assert not earnings_window_covered(date(2024, 3, 1), reports, 5)


def test_stale_data_and_failed_gates_fail_closed():
    bars = _bars(_a_closes([96.0, 91.0]))
    strategy = _strategy(bars, _config(**A_ONLY))
    assert _evaluate(strategy, bars, screening=stale_screening_result(SYMBOL)).status is StrategyStatus.STALE
    failed = _evaluate(strategy, bars, screening=failing_screening_result(SYMBOL))
    assert failed.status is StrategyStatus.NOT_ELIGIBLE and failed.reason_codes == ("screener_gate_failed:min_market_cap",)


def test_insufficient_history_is_incomplete():
    bars = _bars([100.0, 101.0] * 10)
    signal = _evaluate(_strategy(bars, _config(**A_ONLY)), bars)
    assert signal.status is StrategyStatus.INCOMPLETE


def test_disabled_strategy_never_signals():
    bars = _bars(_a_closes([96.0, 91.0]))
    signal = _evaluate(_strategy(bars, _config(enabled=False, **A_ONLY)), bars)
    assert signal.status is StrategyStatus.NOT_ELIGIBLE and "strategy_disabled" in signal.reason_codes


# ---- look-ahead and determinism ---------------------------------------------------------------

@pytest.mark.parametrize("make", [lambda: _bars(_a_closes([96.0, 91.0])), lambda: _b_bars([95.5])])
def test_signal_is_identical_when_later_bars_are_appended(make):
    base = make()
    now = base[-1].available_at + timedelta(minutes=1)
    extended = base + _bars(
        [50.0, 200.0, 10.0], highs=[250.0] * 3, lows=[5.0] * 3, start=base[-1].session_date + timedelta(days=1),
    )
    config = _config()
    short = _evaluate(_strategy(base, config), base, now=now)
    long = _evaluate(_strategy(extended, config), extended, now=now)
    assert short == long
    assert short.status is StrategyStatus.ELIGIBLE


def test_a_later_bar_never_changes_an_earlier_signal():
    base = _bars(_a_closes([96.0, 91.0]))
    now = base[-1].available_at + timedelta(minutes=1)
    tail = _bars([300.0], highs=[400.0], lows=[1.0], start=base[-1].session_date + timedelta(days=1))
    assert _evaluate(_strategy(base + tail), base + tail, now=now) == _evaluate(_strategy(base), base, now=now)


def test_signal_depends_only_on_a_bounded_trailing_window():
    bars = _bars(_a_closes([96.0, 91.0]))
    older = _bars([70.0 + (i % 7) for i in range(40)], start=date(2022, 1, 3))
    longer = older + bars
    a = _evaluate(_strategy(bars), bars)
    b = _evaluate(_strategy(longer), longer)
    assert a.factor_values == b.factor_values and a.status == b.status


def test_evaluation_is_deterministic_and_content_id_stable():
    bars = _bars(_a_closes([96.0, 91.0]))
    strategy = _strategy(bars, _config(**A_ONLY))
    first, second = _evaluate(strategy, bars), _evaluate(strategy, bars)
    assert first == second
    assert derive_strategy_signal_content_id(first) == derive_strategy_signal_content_id(second)
    assert first.strategy_id == "volatile_swing" and first.configuration_hash == "cfg-hash"


def test_content_id_changes_with_the_configuration():
    bars = _bars(_a_closes([96.0, 91.0]))
    a = _evaluate(_strategy(bars, _config(**A_ONLY)), bars)
    b = _evaluate(_strategy(bars, _config(setup_a_exit_sma_days=3, configuration_hash="other", **A_ONLY)), bars)
    assert derive_strategy_signal_content_id(a) != derive_strategy_signal_content_id(b)


def test_missing_configuration_hash_is_derived_deterministically():
    bars = _bars(_a_closes([96.0, 91.0]))
    one = _evaluate(_strategy(bars, _config(configuration_hash="", **A_ONLY)), bars)
    two = _evaluate(_strategy(bars, _config(configuration_hash="", **A_ONLY)), bars)
    assert one.configuration_hash and one.configuration_hash == two.configuration_hash


# ---- sizing and slots ------------------------------------------------------------------------

def test_position_size_risk_based():
    # 0.75% of 100000 = 750 at risk; (limit - stop) = 6 -> 125 shares; cap 10% = 10000/100 = 100
    assert position_size(Decimal("100000"), Decimal("100"), Decimal("94")) == 100
    # wide stop: risk-bound, 750 / 25 = 30 shares, under the cap of 100
    assert position_size(Decimal("100000"), Decimal("100"), Decimal("75")) == 30


def test_position_size_floors_and_skips_below_one_share():
    assert position_size(Decimal("25000"), Decimal("100"), Decimal("94")) == 25  # risk 31, cap 25
    assert position_size(Decimal("25000"), Decimal("100"), Decimal("1")) == 1  # risk 1.89 -> 1
    assert position_size(Decimal("25000"), Decimal("3000"), Decimal("2900")) == 0  # cap floor(2500/3000)
    assert position_size(Decimal("1000"), Decimal("100"), Decimal("99.9")) == 1  # cap 100 / 100


def test_position_size_honours_custom_fractions_and_rejects_bad_input():
    assert position_size(Decimal("10000"), Decimal("50"), Decimal("40"), risk_fraction=Decimal("0.01"),
                         max_symbol_equity_fraction=Decimal("0.5")) == 10
    for equity, limit, stop in ((0, 100, 90), (1000, 100, 100), (1000, 100, 110), (1000, 100, 0)):
        with pytest.raises(ValueError):
            position_size(Decimal(equity), Decimal(limit), Decimal(stop))


def test_cap_open_slots():
    assert cap_open_slots(0, 6) == 6 and cap_open_slots(4, 6) == 2
    assert cap_open_slots(6, 6) == 0 and cap_open_slots(9, 6) == 0
    with pytest.raises(ValueError):
        cap_open_slots(-1, 6)


def _eligible(symbol: str, setup: str, **factors: float) -> StrategySignal:
    close = Decimal("100")
    return StrategySignal(
        strategy_id="volatile_swing", strategy_version="1.0.0", symbol=symbol, signal_timestamp=NOW, data_as_of=NOW,
        status=StrategyStatus.ELIGIBLE, signal_strength=0.5, entry_reference=close, limit_reference=close,
        invalidation_price=Decimal("90"), initial_stop_reference=Decimal("90"), target_reference=None,
        expected_holding_period=5, reason_codes=(f"setup:{setup}",), factor_values=dict(factors),
        data_quality="complete", configuration_hash="h",
    )


def test_slot_ordering_setup_a_lowest_rsi2_first_ties_by_symbol():
    signals = [
        _eligible("CCC", "A", rsi2=4.0), _eligible("AAA", "A", rsi2=9.0),
        _eligible("BBB", "A", rsi2=4.0), _eligible("DDD", "A", rsi2=1.0),
    ]
    assert [s.symbol for s in order_candidates(signals, 3)] == ["DDD", "BBB", "CCC"]
    assert [s.symbol for s in order_candidates(signals, 10)] == ["DDD", "BBB", "CCC", "AAA"]
    assert order_candidates(signals, 0) == ()


def test_slot_ordering_setup_b_closest_to_range_bottom_first():
    signals = [
        _eligible("BBB", "B", range_position=0.10), _eligible("AAA", "B", range_position=0.10),
        _eligible("CCC", "B", range_position=0.02),
    ]
    assert [s.symbol for s in order_candidates(signals, 2)] == ["CCC", "AAA"]


def test_slot_ordering_is_input_order_independent_and_drops_ineligible():
    signals = [_eligible("AAA", "A", rsi2=3.0), _eligible("BBB", "B", range_position=0.01), _eligible("CCC", "A", rsi2=1.0)]
    ineligible = StrategySignal(
        strategy_id="volatile_swing", strategy_version="1.0.0", symbol="ZZZ", signal_timestamp=NOW, data_as_of=NOW,
        status=StrategyStatus.NOT_ELIGIBLE, signal_strength=0.0, entry_reference=None, limit_reference=None,
        invalidation_price=None, initial_stop_reference=None, target_reference=None, expected_holding_period=None,
        reason_codes=("x",), factor_values={}, data_quality="complete", configuration_hash="h",
    )
    forward = order_candidates([*signals, ineligible], 5)
    backward = order_candidates([ineligible, *reversed(signals)], 5)
    assert forward == backward
    assert [s.symbol for s in forward] == ["CCC", "AAA", "BBB"]  # setup A before B


# ---- config validation -----------------------------------------------------------------------

@pytest.mark.parametrize("override", [
    dict(setup_a_rsi2_entry=Decimal("0")), dict(setup_a_rsi2_entry=Decimal("100")),
    dict(setup_a_exit_sma_days=0), dict(setup_b_range_entry_fraction=Decimal("0")),
    dict(setup_b_range_entry_fraction=Decimal("1")), dict(setup_b_range_exit="bottom"),
    dict(atr_period=0), dict(atr_stop_multiple=Decimal("0")), dict(maximum_holding_days=0),
    dict(max_open_positions=0), dict(risk_fraction=Decimal("0")), dict(risk_fraction=Decimal("1.5")),
    dict(max_symbol_equity_fraction=Decimal("0")), dict(slippage_bps=Decimal("-1")),
    dict(stop_slippage_multiplier=Decimal("0.5")), dict(enabled_setups=()), dict(enabled_setups=("C",)),
    dict(enabled_setups=("A", "A")),
])
def test_config_rejects_out_of_range_values(override):
    with pytest.raises(StrategyConfigError):
        _config(**override)


def test_config_defaults_match_the_plan():
    cfg = _config()
    assert (cfg.atr_period, cfg.atr_stop_multiple, cfg.maximum_holding_days) == (14, Decimal("3"), 5)
    assert (cfg.max_open_positions, cfg.risk_fraction, cfg.max_symbol_equity_fraction) == (6, Decimal("0.0075"), Decimal("0.10"))
    assert (cfg.slippage_bps, cfg.stop_slippage_multiplier) == (Decimal("10"), Decimal("2"))
    assert cfg.enabled_setups == ("A", "B")
