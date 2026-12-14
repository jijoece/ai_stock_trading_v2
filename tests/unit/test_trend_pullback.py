"""trend_pullback scanner, config and trend-qualified random control (docs/volatile-swing-v2-research-plan.md C1).

Offline: synthetic bars and the fixture history source only. No network, broker or model call.
"""
from __future__ import annotations

from dataclasses import replace
from datetime import date, timedelta
from decimal import Decimal
from statistics import fmean, pstdev

import pytest
import yaml

from tests.unit._backtest_history_helpers import make_bars, session_dates
from tests.unit._strategy_test_helpers import failing_screening_result, passing_screening_result
from trading_research.backtesting import volatile_swing_baselines as vb
from trading_research.backtesting.data_provider import FixtureHistoricalDataProvider
from trading_research.backtesting.volatile_universe import AssetMeta, UniverseSessionResult
from trading_research.strategies.backtest_adapter import run_strategy_backtest, signal_exit_rule_from_signal
from trading_research.strategies.config import (
    DEFAULT_STRATEGY_CONFIG_PATH,
    StrategyConfigError,
    TrendPullbackConfig,
    load_strategy_config,
    load_trend_pullback_config,
)
from trading_research.strategies.contracts import StrategyContext, StrategyMarketData, StrategyStatus
from trading_research.strategies.controls import BACKTEST_ONLY_STRATEGY_IDS
from trading_research.strategies.trend_pullback import (
    REASON_BELOW_TREND,
    REASON_FAST_SMA,
    REASON_RSI,
    REASON_SETUP,
    TrendPullbackStrategy,
    order_candidates,
    rank_signals,
    trend_pullback_backtest_configuration,
    trend_pullback_control_config,
    trend_pullback_universe,
    trend_qualified_predicate,
)
from trading_research.strategies.volatile_swing import (
    REASON_EARNINGS_UNCOVERED,
    REASON_EARNINGS_WINDOW,
    REASON_NOT_IN_UNIVERSE,
)

D = Decimal
START = date(2023, 1, 3)

UPTREND = [50 + 0.2 * i for i in range(228)]
PULLBACK = UPTREND + [UPTREND[-1] - 1, UPTREND[-1] - 2]  # RSI(2) ~6, close far above SMA(200)
CRASH_BELOW_TREND = UPTREND + [70.0, 60.0]  # RSI(2) low, SMA(50) still above SMA(200)
FAST_BELOW_TREND = [100.0] * 180 + [80.0] * 43 + [180.0, 170.0, 160.0, 150.0, 140.0, 130.0, 120.0]


def _config(**changes) -> TrendPullbackConfig:
    return replace(TrendPullbackConfig(enabled=True), **changes)


def _bars(closes, symbol="TEST", **kwargs):
    return make_bars(symbol, closes, start=START, **kwargs)


def _screen(day, eligible):
    return UniverseSessionResult(
        session=day, eligible=tuple(eligible), ranks={s: i for i, s in enumerate(eligible, 1)}, exclusions={},
    )


def _covering_earnings(session: date):
    return (session - timedelta(days=40), session + timedelta(days=60))


def _evaluate(bars, *, session_index=-1, earnings=None, covered=("TEST",), eligible=("TEST",), config=None,
              screening=None):
    bar = bars[session_index]
    session = bar.session_date
    strategy = TrendPullbackStrategy(
        config or _config(), universe={session: _screen(session, eligible)},
        earnings={"TEST": _covering_earnings(session) if earnings is None else earnings}, earnings_covered=covered,
    )
    return strategy.evaluate(
        "TEST", StrategyMarketData(symbol="TEST", bars=bars),
        StrategyContext(now=bar.available_at, screening_result=screening or passing_screening_result()),
    )


# ---- config -------------------------------------------------------------------------------------

def test_committed_config_holds_the_pre_registered_values():
    config = load_trend_pullback_config()
    assert config == TrendPullbackConfig(
        enabled=True, rsi2_entry=D("10"), trend_sma_days=200, fast_sma_days=50, exit_sma_days=5, atr_period=14,
        atr_stop_multiple=D("3"), maximum_holding_days=5, risk_fraction=D("0.0075"), max_open_positions=6,
        max_symbol_equity_fraction=D("0.10"), slippage_bps=D("10"), stop_slippage_multiplier=D("2"),
        atr_screen="top20", entry_order="limit_at_signal_close",
    )
    loaded = load_strategy_config()
    assert loaded.trend_pullback == config
    assert "trend_pullback" in BACKTEST_ONLY_STRATEGY_IDS
    assert loaded.backtest_only_controls["trend_pullback"].mode == "backtest"
    assert "trend_pullback" not in loaded.controls and "trend_pullback" not in loaded.research_controls


def _write(tmp_path, mutate):
    raw = yaml.safe_load(DEFAULT_STRATEGY_CONFIG_PATH.read_text())
    mutate(raw)
    path = tmp_path / "strategies.yaml"
    path.write_text(yaml.safe_dump(raw))
    return path


@pytest.mark.parametrize("mode", ["shadow", "paper", "live"])
def test_loader_refuses_any_mode_but_backtest(tmp_path, mode):
    path = _write(tmp_path, lambda raw: raw["strategy_controls"]["trend_pullback"].update(mode=mode))
    with pytest.raises(StrategyConfigError, match="trend_pullback"):
        load_trend_pullback_config(path)
    with pytest.raises(StrategyConfigError, match="trend_pullback"):
        load_strategy_config(path)


@pytest.mark.parametrize("mutate, message", [
    (lambda raw: raw.pop("trend_pullback"), "no trend_pullback section"),
    (lambda raw: raw["trend_pullback"].update(bollinger=True), "unknown keys"),
    (lambda raw: raw["trend_pullback"].pop("rsi2_entry"), "missing keys"),
    (lambda raw: raw["trend_pullback"].update(atr_screen="top10"), "atr_screen"),
    (lambda raw: raw["trend_pullback"].update(entry_order="at_close"), "entry_order"),
    (lambda raw: raw["trend_pullback"].update(fast_sma_days=200), "fast_sma_days"),
])
def test_loader_fails_closed_on_a_bad_section(tmp_path, mutate, message):
    with pytest.raises(StrategyConfigError, match=message):
        load_trend_pullback_config(_write(tmp_path, mutate))


def test_each_variant_has_its_own_configuration_hash():
    hashes = {
        _config(atr_screen=screen, entry_order=order).configuration_hash
        for screen in ("top20", "none") for order in ("limit_at_signal_close", "next_open")
    }
    assert len(hashes) == 4


# ---- entry conditions ---------------------------------------------------------------------------

def test_a_pullback_in_an_uptrend_is_eligible():
    bars = _bars(PULLBACK)
    signal = _evaluate(bars)
    assert signal.status is StrategyStatus.ELIGIBLE
    assert signal.reason_codes == (
        REASON_SETUP, "entry:rsi2_below_threshold", "entry:uptrend", "signal_exit:close_above_sma_5",
    )
    assert signal.factor_values["rsi2"] < 10
    assert signal.limit_reference == bars[-1].close
    assert signal.initial_stop_reference is not None and signal.initial_stop_reference < bars[-1].close
    assert signal.target_reference is None
    assert signal.expected_holding_period == 5
    assert signal.data_as_of == bars[-1].available_at


@pytest.mark.parametrize("closes, reason", [
    (UPTREND + [UPTREND[-1] + 0.2, UPTREND[-1] + 0.4], REASON_RSI),
    (CRASH_BELOW_TREND, REASON_BELOW_TREND),
    (FAST_BELOW_TREND, REASON_FAST_SMA),
])
def test_each_entry_condition_blocks_on_its_own(closes, reason):
    signal = _evaluate(_bars(closes))
    assert signal.status is StrategyStatus.NOT_ELIGIBLE
    assert signal.reason_codes == (reason,)


def test_there_is_no_bollinger_branch():
    # A collapse below the lower 20-session band, which volatile_swing's setup A would buy, with RSI(2) kept
    # above a lowered threshold: nothing but the RSI branch can trigger an entry.
    closes = UPTREND + [UPTREND[-1] - 8]
    recent = closes[-20:]
    assert closes[-1] < fmean(recent) - 2 * pstdev(recent)
    signal = _evaluate(_bars(closes), config=_config(rsi2_entry=D("1")))
    assert signal.factor_values["rsi2"] > 1
    assert signal.reason_codes == (REASON_RSI,)


def test_too_little_history_is_incomplete():
    signal = _evaluate(_bars(PULLBACK[-199:]))
    assert signal.status is StrategyStatus.INCOMPLETE
    assert signal.reason_codes[0].startswith("insufficient_bar_history")


def test_screening_universe_and_earnings_gates():
    bars = _bars(PULLBACK)
    session = bars[-1].session_date
    screened = _evaluate(bars, screening=failing_screening_result())
    assert screened.reason_codes == ("screener_gate_failed:min_market_cap",)
    assert _evaluate(bars, eligible=()).reason_codes == (REASON_NOT_IN_UNIVERSE,)

    blocked = _evaluate(bars, earnings=(session - timedelta(days=80), session + timedelta(days=2),
                                        session + timedelta(days=90)))
    assert blocked.reason_codes == (REASON_SETUP, REASON_EARNINGS_WINDOW)
    no_rows = _evaluate(bars, covered=())
    assert no_rows.reason_codes == (REASON_SETUP, REASON_EARNINGS_UNCOVERED)
    not_bracketed = _evaluate(bars, earnings=(session - timedelta(days=40),))
    assert not_bracketed.reason_codes == (REASON_SETUP, REASON_EARNINGS_UNCOVERED)
    assert {blocked.status, no_rows.status, not_bracketed.status} == {StrategyStatus.NOT_ELIGIBLE}


# ---- point in time and determinism --------------------------------------------------------------

def test_bars_after_the_signal_session_do_not_change_the_signal():
    base = _bars(PULLBACK)
    calm = _bars(PULLBACK + [120.0, 130.0, 140.0])
    crash = _bars(PULLBACK + [10.0, 5.0, 500.0])
    expected = _evaluate(base)
    assert expected.status is StrategyStatus.ELIGIBLE
    assert _evaluate(calm, session_index=len(base) - 1) == expected
    assert _evaluate(crash, session_index=len(base) - 1) == expected

    before = trend_qualified_predicate(_config(), {"TEST": base})
    after = trend_qualified_predicate(_config(), {"TEST": crash})
    assert before(base[-1].session_date, "TEST") is True and after(base[-1].session_date, "TEST") is True


def test_evaluation_is_deterministic_and_slots_go_to_the_lowest_rsi_then_symbol():
    first = _evaluate(_bars(PULLBACK))
    assert first == _evaluate(_bars(PULLBACK))

    def with_rsi(symbol, rsi2):
        return replace(first, symbol=symbol, factor_values={**first.factor_values, "rsi2": rsi2})

    signals = [with_rsi("CCC", 5.0), with_rsi("BBB", 2.0), with_rsi("AAA", 5.0)]
    for given in (signals, signals[::-1]):
        assert [s.symbol for s in order_candidates(given, 3)] == ["BBB", "AAA", "CCC"]
        assert [s.symbol for s in order_candidates(given, 2)] == ["BBB", "AAA"]
        assert [s.symbol for s in rank_signals(given)] == ["BBB", "AAA", "CCC"]


# ---- backtest -----------------------------------------------------------------------------------

def test_backtest_configuration_carries_the_shared_rules_and_entry_order():
    day = date(2023, 1, 3)
    built = trend_pullback_backtest_configuration(
        _config(entry_order="next_open"), start_date=day, end_date=day, symbols=("TEST",), initial_cash=D(100000),
    )
    assert built.entry_order == "next_open"
    assert built.trailing_stop is False and built.use_target is False
    assert (built.atr_period, built.initial_stop_multiple, built.maximum_holding_market_days) == (14, D("3"), 5)
    assert (built.risk_fraction, built.max_open_positions) == (D("0.0075"), 6)
    assert built.max_symbol_equity_fraction == D("0.10")
    assert (built.slippage_bps, built.stop_slippage_multiplier) == (D("10"), D("2"))
    assert built.max_drawdown_fraction == D("0.10")
    assert built.entry_slippage_on_clamped_limit is True and built.drawdown_latch is False


@pytest.mark.parametrize("entry_order", ["limit_at_signal_close", "next_open"])
def test_close_above_the_exit_sma_sells_at_the_next_open_even_below_entry(entry_order):
    # Signal at 85; entry at an 85 open; two weak sessions; then a close back above SMA(5), under the entry.
    closes = UPTREND + [90.0, 85.0, 80.0, 78.0, 78.0, 82.0, 81.0, 81.0]
    bars = list(_bars(closes, high_pad=1.03, low_pad=0.97))
    signal_index = len(UPTREND) + 1
    entry_index = signal_index + 1
    bars[entry_index] = replace(bars[entry_index], open=D("85"), high=D("86"))
    bars = tuple(bars)
    config = _config(entry_order=entry_order)
    signal = _evaluate(bars, session_index=signal_index, config=config)
    assert signal.status is StrategyStatus.ELIGIBLE
    rule = signal_exit_rule_from_signal(signal)
    assert rule is not None and (rule.kind, rule.sma_days) == ("close_above_sma", 5)

    built = trend_pullback_backtest_configuration(
        config, start_date=bars[entry_index].session_date, end_date=bars[-1].session_date, symbols=("TEST",),
        initial_cash=D(100000),
    )
    result = run_strategy_backtest(
        strategy_id="trend_pullback", signals=(signal,), configuration=built,
        data_provider=FixtureHistoricalDataProvider({"TEST": bars}), history_start=bars[0].session_date,
    ).backtest_result
    buy, sell = result.fills
    assert buy.market_date == bars[entry_index].session_date
    assert sell.exit_reason == "SIGNAL_EXIT"
    assert sell.market_date == bars[entry_index + 4].session_date  # the close above SMA(5) is at entry + 3
    assert sell.fill_price < buy.fill_price


# ---- universe and random control ----------------------------------------------------------------

def test_atr_screen_none_keeps_every_liquid_name_and_top20_keeps_the_most_volatile():
    symbols = ("AAA", "BBB", "CCC", "DDD", "EEE")
    bars = {
        s: _bars([50.0] * 230, symbol=s, high_pad=1.01 + 0.01 * i, volumes=[2_000_000] * 230)
        for i, s in enumerate(symbols)
    }
    meta = {s: AssetMeta(symbol=s, name=f"{s} Inc", exchange="NYSE", status="active") for s in symbols}
    session = bars["AAA"][-1].session_date
    everyone = trend_pullback_universe(_config(atr_screen="none"), [session], bars, meta)[session]
    top = trend_pullback_universe(_config(atr_screen="top20"), [session], bars, meta)[session]
    assert sorted(everyone.eligible) == list(symbols)
    assert top.eligible == ("EEE",)


UP = tuple(f"U{i}" for i in range(4))
DOWN = tuple(f"W{i}" for i in range(8))
DAYS = session_dates(START, 250)


def _wave(t: int) -> float:
    return 2.0 * (t % 8 if t % 8 <= 4 else 8 - t % 8)


CONTROL_BARS = {
    **{s: _bars([50 + 0.3 * t + _wave(t + i) for t in range(250)], symbol=s, high_pad=1.03, low_pad=0.97)
       for i, s in enumerate(UP)},
    **{s: _bars([200 - 0.3 * t + _wave(t + i) for t in range(250)], symbol=s, high_pad=1.03, low_pad=0.97)
       for i, s in enumerate(DOWN)},
}
CONTROL_UNIVERSE = {day: _screen(day, UP + DOWN) for day in DAYS}
COUNTS = {DAYS[i]: 2 for i in range(205, 245, 4)}


def _control(monkeypatch, eligible):
    drawn: list = []
    real = vb.run_backtest

    def capture(**kwargs):
        drawn.extend(kwargs["signals"])
        return real(**kwargs)

    monkeypatch.setattr(vb, "run_backtest", capture)
    config = _config()
    result = vb.random_entry_baseline(
        CONTROL_UNIVERSE, CONTROL_BARS, COUNTS, runs=4, seed=7,
        config=trend_pullback_backtest_configuration(
            config, start_date=DAYS[205], end_date=DAYS[-1], symbols=UP + DOWN, initial_cash=D(100000),
        ),
        strategy_config=trend_pullback_control_config(config), history_start=DAYS[0], eligible=eligible,
    )
    monkeypatch.setattr(vb, "run_backtest", real)
    return result, drawn


def test_random_control_draws_only_trend_qualified_stock_sessions(monkeypatch):
    predicate = trend_qualified_predicate(_config(), CONTROL_BARS)
    _, unrestricted = _control(monkeypatch, None)
    assert any(s.symbol in DOWN for s in unrestricted)  # without the predicate the downtrends are drawn
    result, drawn = _control(monkeypatch, predicate)
    assert drawn and {s.symbol for s in drawn} <= set(UP)
    assert all(predicate(s.generated_after_session, s.symbol) for s in drawn)
    assert len(drawn) == 4 * sum(COUNTS.values())  # the strategy's rate, filled from the qualified names
    assert all(s.signal_exit.sma_days == 5 and s.maximum_holding_sessions == 5 for s in drawn)
    assert result["runs_with_trades"] == 4


def test_an_always_true_predicate_is_the_default_behaviour(monkeypatch):
    assert _control(monkeypatch, None)[0] == _control(monkeypatch, lambda session, symbol: True)[0]


def test_predicate_is_false_without_a_bar_or_enough_history():
    bars = _bars(PULLBACK)
    predicate = trend_qualified_predicate(_config(), {"TEST": bars})
    assert predicate(bars[-1].session_date, "TEST") is True
    assert predicate(bars[198].session_date, "TEST") is False
    assert predicate(bars[-1].session_date + timedelta(days=30), "TEST") is False
    assert predicate(bars[-1].session_date, "MISSING") is False
