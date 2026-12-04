"""volatile_swing baselines, acceptance gate and report (docs/volatile-swing-plan.md Step 4, section 6).

Offline: synthetic bars and the fixture history source only. No network, broker or model call.
"""
from __future__ import annotations

import ast
import json
from dataclasses import replace
from datetime import date, datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from tests.unit._backtest_history_helpers import make_bars, session_dates
from trading_research.backtesting import volatile_swing_baselines as vb
from trading_research.backtesting import volatile_swing_report as vr
from trading_research.backtesting.data_provider import FixtureHistoricalDataProvider
from trading_research.backtesting.models import BacktestError, BacktestFill
from trading_research.backtesting.volatile_swing_baselines import (
    GRID_IDS,
    equal_weight_universe_buy_and_hold,
    evaluate_gate,
    exit_reason_breakdown,
    grid_configuration,
    max_drawdown_fraction,
    percentile,
    random_entry_baseline,
    sharpe_ratio,
    spy_buy_and_hold,
    survivorship_coverage,
)
from trading_research.backtesting.volatile_universe import AssetMeta, UniverseSessionResult
from trading_research.strategies.config import StrategyConfigError, VolatileSwingConfig, DEFAULT_STRATEGY_CONFIG_PATH
from trading_research.strategies.volatile_swing import MAX_REPORT_GAP_DAYS, volatile_swing_backtest_configuration

D = Decimal
SRC = Path(__file__).resolve().parents[2] / "src" / "trading_research"


# ---- metrics ------------------------------------------------------------------------------------

def test_sharpe_matches_the_documented_formula():
    returns = [D("0.01"), D("-0.005"), D("0.02"), D("0.0"), D("0.004")]
    mean = sum(float(r) for r in returns) / 5
    std = (sum((float(r) - mean) ** 2 for r in returns) / 4) ** 0.5
    expected = mean / std * (252 ** 0.5)
    computed = sharpe_ratio(returns)
    assert computed is not None
    assert float(computed) == pytest.approx(expected, rel=1e-6)


@pytest.mark.parametrize("returns", [[], [D("0.01")], [D("0.01"), D("0.01"), D("0.01")]])
def test_sharpe_is_none_when_undefined(returns):
    assert sharpe_ratio(returns) is None


def test_max_drawdown_is_a_non_positive_fraction():
    assert max_drawdown_fraction([D(100), D(110), D(88), D(120)]) == D("-0.200000")
    assert max_drawdown_fraction([D(100), D(101), D(102)]) == D(0)


def test_percentile_is_nearest_rank_and_none_when_empty():
    values = [D(i) for i in range(1, 21)]
    assert percentile(values, 50) == D(10)
    assert percentile(values, 95) == D(19)
    assert percentile(reversed(values), 95) == D(19)
    assert percentile([], 95) is None


def test_exit_reason_breakdown_names_the_four_plan_reasons_even_when_zero():
    def fill(reason, side="SELL"):
        return BacktestFill(
            fill_id="f", order_id="o", symbol="AAA", side=side, quantity=D(1), fill_price=D(1), fees=D(0),
            slippage=D(0), market_date=date(2024, 1, 2), exit_reason=reason,
        )

    counts = exit_reason_breakdown([
        fill("HARD_OR_TRAILING_STOP"), fill("HARD_OR_TRAILING_STOP"), fill("STOP_GAP"),
        fill("MAXIMUM_HOLDING_PERIOD"), fill(None, side="BUY"),
    ])
    assert counts == {"SIGNAL_EXIT": 0, "STOP": 2, "STOP_GAP": 1, "TIME": 1}


# ---- buy-and-hold references --------------------------------------------------------------------

def _closes(symbol, closes, start=date(2023, 1, 3)):
    return make_bars(symbol, closes, start=start)


def test_spy_buy_and_hold_uses_only_the_window_and_is_deterministic():
    closes = [100 + i for i in range(40)]
    bars = _closes("SPY", closes)
    provider = FixtureHistoricalDataProvider({"SPY": bars})
    start, end = bars[10].session_date, bars[30].session_date
    first = spy_buy_and_hold(provider, start, end)
    assert first == spy_buy_and_hold(provider, start, end)
    assert first["start"] == start and first["end"] == end
    assert first["sessions"] == 21
    assert first["total_return"] == ((D(130) / D(110)) - 1).quantize(D("0.000001"))
    assert first["max_drawdown"] == D(0)
    assert first["sharpe"] is not None and first["sharpe"] > 0


def test_spy_buy_and_hold_needs_two_bars():
    bars = _closes("SPY", [100.0] * 5)
    with pytest.raises(BacktestError, match="at least two bars"):
        spy_buy_and_hold(FixtureHistoricalDataProvider({"SPY": bars}), bars[0].session_date, bars[0].session_date)


def _screen(day, eligible):
    return UniverseSessionResult(
        session=day, eligible=tuple(eligible), ranks={s: i for i, s in enumerate(eligible, 1)}, exclusions={},
    )


def test_equal_weight_universe_keeps_a_delisted_name_at_its_last_close():
    alive = _closes("ALIVE", [100 + i for i in range(30)])
    dead = _closes("DEAD", [100.0 - 2 * i for i in range(10)])  # delisted after 10 sessions, down 18%
    days = [b.session_date for b in alive]
    universe = {days[0]: _screen(days[0], ["ALIVE", "DEAD"])}
    result = equal_weight_universe_buy_and_hold(universe, {"ALIVE": alive, "DEAD": dead}, days[0], days[-1])
    assert result["names"] == 2 and result["names_with_bars_ending_early"] == 1
    # (129/100 + 82/100) / 2 - 1
    assert result["total_return"] == D("0.055000")
    assert result["max_drawdown"] < 0  # the delisted name's fall shows up, it is not dropped


def test_equal_weight_universe_fails_without_a_session_in_the_window():
    bars = _closes("AAA", [10.0] * 5)
    with pytest.raises(BacktestError, match="no session"):
        equal_weight_universe_buy_and_hold({}, {"AAA": bars}, bars[0].session_date, bars[-1].session_date)


# ---- survivorship -------------------------------------------------------------------------------

def _meta(symbol, status="active", name="Acme Corp"):
    return AssetMeta(symbol=symbol, name=name, exchange="NYSE", status=status, captured_at="2026-11-28")


def test_survivorship_counts_delisted_names_with_bars_and_flags_thin_coverage():
    bars = _closes("GONEA", [10.0] * 30)
    meta = {"LIVE": _meta("LIVE"), "GONEA": _meta("GONEA", "inactive"), "GONEB": _meta("GONEB", "inactive"),
            "GONEC": _meta("GONEC", "inactive"), "ETFX": _meta("ETFX", "inactive", "Some ETF Fund")}
    start, end = bars[0].session_date, bars[-1].session_date
    thin = survivorship_coverage(meta, {"GONEA": bars}, start, end)
    assert thin["delisted_names_included"] == 1
    assert thin["inactive_common_stock_candidates"] == 3  # the ETF-named row is excluded
    assert thin["thin"] is True and "thin" in thin["caveat"].lower()
    covered = survivorship_coverage(
        meta, {s: _closes(s, [10.0] * 30) for s in ("GONEA", "GONEB")}, start, end,
        universe={bars[5].session_date: _screen(bars[5].session_date, ["GONEA", "LIVE"])},
    )
    assert covered["delisted_names_included"] == 2 and covered["thin"] is False
    assert covered["delisted_names_ever_in_universe"] == 1


def test_survivorship_with_no_delisted_data_is_thin():
    result = survivorship_coverage({"LIVE": _meta("LIVE")}, {}, date(2023, 1, 3), date(2023, 12, 29))
    assert result["delisted_names_included"] == 0 and result["thin"] is True
    assert result["coverage_fraction"] is None


# ---- the gate -----------------------------------------------------------------------------------

PASSING: dict[str, Any] = dict(
    setup="A", trades=150, expectancy=D("12.5"), sharpe=D("1.4"), max_drawdown=D("-0.15"),
    spy_sharpe=D("0.9"), random_p95_sharpe=D("1.1"), missing_position_bars=0,
)


def test_gate_passes_when_every_condition_holds():
    result = evaluate_gate(**PASSING)
    assert result.passed and result.failures == ()
    assert [c.name for c in result.checks] == list(vb.GATE_CHECK_NAMES)


@pytest.mark.parametrize("override, failed", [
    ({"trades": 99}, "min_trades"),
    ({"expectancy": D("0")}, "positive_expectancy"),
    ({"expectancy": D("-1")}, "positive_expectancy"),
    ({"sharpe": D("0.9")}, "sharpe_above_spy"),  # equal is not above
    ({"sharpe": D("1.1")}, "sharpe_above_random_p95"),  # above SPY, equal to random p95
    ({"max_drawdown": D("-0.2001")}, "max_drawdown"),
    ({"max_drawdown": D("0.25")}, "max_drawdown"),  # a magnitude is accepted too
])
def test_each_failing_condition_fails_the_gate_on_its_own(override, failed):
    kwargs = {**PASSING, **override}
    if failed == "sharpe_above_spy":
        kwargs["random_p95_sharpe"] = D("0.5")
    result = evaluate_gate(**kwargs)
    assert not result.passed
    assert result.failures == (failed,)


def test_gate_boundaries_pass_at_exactly_the_limits():
    result = evaluate_gate(**{**PASSING, "trades": 100, "max_drawdown": D("-0.20")})
    assert result.passed


@pytest.mark.parametrize("missing", [
    "expectancy", "sharpe", "max_drawdown", "spy_sharpe", "random_p95_sharpe", "missing_position_bars",
])
def test_gate_fails_closed_on_missing_values(missing):
    result = evaluate_gate(**{**PASSING, missing: None})
    assert not result.passed and result.failures


# Review finding (PR 47): an open position whose series ended (a delisted name) stayed valued at its last
# close and the gate never saw it. Any stale mark now fails the gate on its own.

def test_any_stale_position_mark_fails_the_gate_on_its_own():
    result = evaluate_gate(**{**PASSING, "missing_position_bars": 1})
    assert not result.passed and result.failures == ("no_stale_position_marks",)


def _terminating_run():
    """AAA trades all 12 sessions; DEL is entered at session 5 and its bars stop after session 7."""
    from trading_research.backtesting.configuration import BacktestConfiguration
    from trading_research.backtesting.engine import run_backtest
    from trading_research.backtesting.models import EntrySignal
    from trading_research.strategies.strategy_metrics import compute_strategy_metrics

    full = make_bars("AAA", [100.0] * 12)
    ended = make_bars("DEL", [50.0] * 8)
    days = session_dates(date(2024, 1, 2), 12)
    signal = EntrySignal(
        signal_id="sig-DEL", symbol="DEL", generated_after_session=days[4], limit_price=D("50"),
        quantity_hint=D("10"), initial_stop_reference=D("40"), maximum_holding_sessions=20,
    )
    config = BacktestConfiguration(
        start_date=days[0], end_date=days[-1], symbols=("AAA", "DEL"), initial_cash=D("100000"),
        atr_period=2, maximum_holding_market_days=20,
    )
    result = run_backtest(
        configuration=config, data_provider=FixtureHistoricalDataProvider({"AAA": full, "DEL": ended}),
        signals=(signal,),
    )
    return result, compute_strategy_metrics(result, (signal,))


def test_a_position_whose_series_ends_mid_window_is_counted_and_fails_the_gate():
    result, metrics = _terminating_run()
    assert any(fill.symbol == "DEL" and fill.side == "BUY" for fill in result.fills)
    summary = vb.summarize_backtest(result, metrics)
    assert summary["missing_position_bars"] == 4  # sessions 8-11 marked at the stale session-7 close
    assert summary["unresolved_count"] >= summary["missing_position_bars"]
    gate = evaluate_gate(**{**PASSING, "missing_position_bars": summary["missing_position_bars"]})
    assert "no_stale_position_marks" in gate.failures and not gate.passed


# ---- the ten grid configurations ----------------------------------------------------------------

def _base() -> VolatileSwingConfig:
    return VolatileSwingConfig(
        enabled=True, setup_a_rsi2_entry=D("10"), setup_a_exit_sma_days=5, setup_b_range_entry_fraction=D("0.20"),
        setup_b_range_exit="midpoint",
    )


def test_grid_has_exactly_ten_unique_pre_registered_configurations():
    assert len(GRID_IDS) == 10 and len(set(GRID_IDS)) == 10
    assert sum(1 for g in GRID_IDS if g.startswith("A_")) == 6
    assert "A_rsi5_sma3" in GRID_IDS and "B_frac0.20_top" in GRID_IDS


def test_grid_configuration_changes_only_the_tuned_values_and_one_setup():
    a = grid_configuration(_base(), "A_rsi15_sma3")
    assert (a.setup_a_rsi2_entry, a.setup_a_exit_sma_days, a.enabled_setups) == (D("15"), 3, ("A",))
    b = grid_configuration(_base(), "B_frac0.10_top")
    assert (b.setup_b_range_entry_fraction, b.setup_b_range_exit, b.enabled_setups) == (D("0.10"), "top", ("B",))
    assert replace(a, setup_a_rsi2_entry=D("10"), setup_a_exit_sma_days=5, enabled_setups=("A", "B")) == _base()


def test_unknown_grid_id_is_refused():
    with pytest.raises(BacktestError, match="unknown volatile_swing grid"):
        grid_configuration(_base(), "A_rsi7_sma3")


# ---- random-entry baseline ----------------------------------------------------------------------

SYMBOLS = tuple(f"S{i:02d}" for i in range(12))
DAYS = session_dates(date(2023, 1, 3), 110)


def _wave(index: int) -> list[float]:
    period = 8 + index % 5
    out = []
    for t in range(len(DAYS)):
        phase = (t + index * 3) % period
        out.append(50.0 + index + 4.0 * (phase if phase <= period / 2 else period - phase))
    return out


BARS = {symbol: make_bars(symbol, _wave(i), start=DAYS[0], high_pad=1.03, low_pad=0.97) for i, symbol in enumerate(SYMBOLS)}
WINDOW = (DAYS[40], DAYS[-1])
UNIVERSE = {day: _screen(day, SYMBOLS) for day in DAYS}
COUNTS = {DAYS[i]: 2 for i in range(40, 100, 4)}


def _engine_config(strategy_config=None):
    return volatile_swing_backtest_configuration(
        strategy_config or _base(), start_date=WINDOW[0], end_date=WINDOW[1], symbols=SYMBOLS, initial_cash=D(100000),
    )


def _random(seed=7, runs=6, setup="A", counts=COUNTS, strategy_config=None):
    strategy_config = strategy_config or _base()
    return random_entry_baseline(
        UNIVERSE, BARS, counts, runs=runs, seed=seed, config=_engine_config(strategy_config),
        strategy_config=strategy_config, setup=setup, history_start=DAYS[0],
    )


def test_random_entry_baseline_is_deterministic_for_the_same_inputs():
    assert _random() == _random()


def test_different_seeds_draw_different_samples():
    assert _random(seed=7)["runs_digest"] != _random(seed=8)["runs_digest"]


def test_run_seed_derivation_is_stable_and_distinct():
    assert vb.derive_run_seed(7, 0) == vb.derive_run_seed(7, 0)
    assert len({vb.derive_run_seed(7, i) for i in range(200)}) == 200
    assert vb.derive_run_seed(7, 0) != vb.derive_run_seed(8, 0)
    assert isinstance(vb.derive_run_seed(1, 1), int)


def test_run_seed_value_is_pinned_so_stored_seeds_keep_reproducing():
    import hashlib

    expected = int(hashlib.sha256(b"volatile_swing_random_entry:7:3").hexdigest()[:16], 16)
    assert vb.derive_run_seed(7, 3) == expected


def test_random_entry_baseline_reports_percentiles_for_sharpe_and_expectancy():
    result = _random(runs=10)
    assert result["runs"] == 10 and result["seed"] == 7 and result["setup"] == "A"
    assert result["runs_with_trades"] > 0
    assert result["sharpe"]["p50"] <= result["sharpe"]["p95"]
    assert result["expectancy"]["p50"] <= result["expectancy"]["p95"]
    assert result["mean_trades_per_run"] <= D(sum(COUNTS.values()))  # the strategy's rate is a ceiling


def test_random_entry_baseline_default_run_count_is_200():
    import inspect

    assert inspect.signature(random_entry_baseline).parameters["runs"].default == 200


def test_random_entry_baseline_supports_setup_b():
    result = _random(setup="B")
    assert result["setup"] == "B" and result["runs_with_trades"] > 0


def test_random_entries_carry_their_seeded_rank_into_the_engine(monkeypatch):
    captured: list = []
    real = vb.run_backtest

    def capture(**kwargs):
        captured.append(kwargs["signals"])
        return real(**kwargs)

    monkeypatch.setattr(vb, "run_backtest", capture)
    _random(runs=2)
    assert captured
    for signals in captured:
        by_session: dict = {}
        for signal in signals:
            by_session.setdefault(signal.generated_after_session, []).append(signal)
        for session, group in by_session.items():
            run_seed = int(group[0].signal_id.split("-")[1], 16)
            ranked = sorted(group, key=lambda s: vb._pick_key(run_seed, session, s.symbol))
            assert [s.entry_priority for s in ranked] == list(range(len(group)))
    # The engine now processes a session's entries in seeded order, not by signal id (the symbol).
    from trading_research.backtesting.engine import _entry_order
    for signals in captured:
        ordered = sorted(signals, key=_entry_order)
        for a, b in zip(ordered, ordered[1:]):
            if a.generated_after_session == b.generated_after_session:
                assert a.entry_priority < b.entry_priority


def test_a_random_run_with_a_stale_position_mark_invalidates_the_percentiles():
    # Half the names stop trading at the cut while the rest keep the calendar going; only the stopped names are
    # eligible on the entry sessions, so a random run can hold one past its last bar.
    cut = DAYS[60]
    stopped = SYMBOLS[:6]
    truncated = {
        symbol: tuple(bar for bar in bars if symbol not in stopped or bar.session_date <= cut)
        for symbol, bars in BARS.items()
    }
    universe = {day: _screen(day, stopped if day < cut else SYMBOLS[6:]) for day in DAYS}
    counts = {DAYS[i]: 2 for i in range(52, 60, 2)}
    strategy_config = _base()
    result = random_entry_baseline(
        universe, truncated, counts, runs=4, seed=7, config=_engine_config(strategy_config),
        strategy_config=strategy_config, setup="A", history_start=DAYS[0],
    )
    assert result["runs_with_stale_position_marks"] > 0
    assert result["sharpe"] == {"p50": None, "p95": None}
    assert result["expectancy"] == {"p50": None, "p95": None}
    gate = vb.evaluate_gate(
        setup="A", trades=200, expectancy=D("1"), sharpe=D("5"), max_drawdown=D("-0.01"), spy_sharpe=D("0"),
        random_p95_sharpe=result["sharpe"]["p95"], missing_position_bars=0,
    )
    assert not gate.passed
    assert [c.name for c in gate.checks if not c.passed] == ["sharpe_above_random_p95"]


def test_a_clean_random_baseline_reports_no_stale_runs():
    assert _random(runs=4)["runs_with_stale_position_marks"] == 0


def test_no_strategy_signals_means_no_trades_and_no_percentiles():
    result = _random(counts={})
    assert result["runs_with_trades"] == 0
    assert result["sharpe"] == {"p50": None, "p95": None}


@pytest.mark.parametrize("kwargs, message", [
    ({"runs": 0}, "runs must be at least 1"),
    ({"setup": "C"}, "unknown setup"),
    ({"counts": {DAYS[50]: -1}}, "must not be negative"),
])
def test_random_entry_baseline_validates_inputs(kwargs, message):
    with pytest.raises(BacktestError, match=message):
        _random(**kwargs)


# ---- report -------------------------------------------------------------------------------------

def _summary(run_id="run", trades=120, expectancy=D("5"), sharpe=D("1.2")):
    return {
        "backtest_run_id": run_id, "trades": trades, "signals": trades, "expectancy": expectancy,
        "win_rate": D("0.55"), "profit_factor": D("1.3"), "average_holding_sessions": D("3"), "exposure": D("0.4"),
        "total_return": D("0.12"), "max_drawdown": D("-0.10"), "sharpe": sharpe,
        "unresolved_count": 0, "missing_position_bars": 0,
        "exit_reasons": {"SIGNAL_EXIT": 70, "STOP": 20, "STOP_GAP": 2, "TIME": 28},
    }


def _random_block(setup, p95=D("0.8")):
    return {
        "setup": setup, "runs": 200, "seed": 1, "runs_with_trades": 200, "mean_trades_per_run": D("120"),
        "sharpe": {"p50": D("0.2"), "p95": p95}, "expectancy": {"p50": D("1"), "p95": D("4")},
        "runs_digest": "d", "seed_derivation": "x",
    }


def _grid():
    return {config_id: _summary(run_id=f"is-{config_id}", sharpe=D("0.5")) | {"exit_reasons": {}} for config_id in GRID_IDS}


def _report(**overrides):
    kwargs = dict(
        strategy_config=_base(), in_sample=(date(2018, 1, 1), date(2023, 12, 31)),
        out_of_sample=(date(2024, 1, 1), date(2026, 11, 27)),
        setups={"A": _summary("oos-a") | {"random_entry": _random_block("A")},
                "B": _summary("oos-b", trades=40) | {"random_entry": _random_block("B")}},
        spy={"symbol": "SPY", "total_return": D("0.3"), "sharpe": D("0.9"), "max_drawdown": D("-0.19")},
        context={"mean_reversion": {"status": "ok", "trades": 0, "note": "n"},
                 "equal_weight_universe": {"total_return": D("0.1"), "sharpe": D("0.3"), "max_drawdown": D("-0.3")}},
        survivorship={"delisted_names_included": 0, "inactive_common_stock_candidates": 10, "coverage_fraction": None,
                      "delisted_names_ever_in_universe": 0, "thin": True, "caveat": "Survivorship coverage is thin."},
        grid=_grid(), frozen_config_ids=("A_rsi10_sma5",),
    )
    kwargs.update(overrides)
    return vr.build_report(**kwargs)


def test_report_judges_each_setup_on_its_own():
    report = _report()
    assert report["gate"]["A"]["verdict"] == "PASS"
    assert report["gate"]["B"]["verdict"] == "FAIL" and report["gate"]["B"]["failures"] == ["min_trades"]


def test_report_gate_fails_a_setup_with_stale_position_marks_or_no_count():
    stale = _summary("a") | {"missing_position_bars": 3, "random_entry": _random_block("A")}
    assert _report(setups={"A": stale})["gate"]["A"]["failures"] == ["no_stale_position_marks"]
    unknown = {k: v for k, v in _summary("a").items() if k != "missing_position_bars"}
    unknown["random_entry"] = _random_block("A")
    assert _report(setups={"A": unknown})["gate"]["A"]["verdict"] == "FAIL"


def test_report_gate_uses_the_random_p95_of_the_same_setup():
    setups = {"A": _summary("a") | {"random_entry": _random_block("A", p95=D("1.5"))}}
    assert _report(setups=setups)["gate"]["A"]["failures"] == ["sharpe_above_random_p95"]


def test_report_lists_every_one_of_the_ten_grid_configurations_in_order():
    report = _report()
    assert [row["config_id"] for row in report["grid_in_sample"]] == list(GRID_IDS)
    assert all(row["meets_min_trades"] for row in report["grid_in_sample"])


def test_report_refuses_an_incomplete_or_extended_grid():
    grid = _grid()
    del grid[GRID_IDS[0]]
    with pytest.raises(BacktestError, match="exactly the ten"):
        _report(grid=grid)
    with pytest.raises(BacktestError, match="exactly the ten"):
        _report(grid=_grid() | {"A_rsi99_sma9": _summary()})


def test_report_needs_a_random_baseline_for_each_setup():
    with pytest.raises(BacktestError, match="random_entry"):
        _report(setups={"A": _summary()})


def test_report_exit_reasons_always_name_the_four_plan_reasons():
    setups = {"A": _summary("a") | {"exit_reasons": {"STOP": 3}, "random_entry": _random_block("A")}}
    assert _report(setups=setups)["setups"]["A"]["exit_reasons"] == {
        "SIGNAL_EXIT": 0, "STOP": 3, "STOP_GAP": 0, "TIME": 0,
    }


def test_report_json_and_markdown_are_deterministic_and_complete():
    first, second = _report(), _report()
    assert vr.render_json(first) == vr.render_json(second)
    assert vr.render_markdown(first) == vr.render_markdown(second)
    parsed = json.loads(vr.render_json(first))
    assert parsed["strategy_id"] == "volatile_swing" and parsed["stage"] == "research"
    assert parsed["survivorship"]["thin"] is True
    markdown = vr.render_markdown(first)
    for heading in ("## Acceptance gate", "## Per-setup metrics", "## Exit reasons", "## Random-entry baseline",
                    "## Baselines", "## Survivorship coverage", "## Tuning grid", "## Caveats"):
        assert heading in markdown
    for config_id in GRID_IDS:
        assert config_id in markdown
    assert "not financial advice" in markdown
    assert "SIGNAL_EXIT" in markdown and "STOP_GAP" in markdown
    assert "Survivorship coverage is thin." in parsed["caveats"]


def test_report_discloses_that_the_historical_earnings_guard_is_not_point_in_time():
    # PR 47 review: coverage comes from the first report filed after the window, a stand-in for the scheduled
    # calendar that need not have been announced by the signal session. Every report must say so.
    report = _report()
    (caveat,) = [text for text in report["caveats"] if text.startswith("Earnings guard:")]
    assert "filing dates standing in for the scheduled calendar" in caveat
    assert f"at most {MAX_REPORT_GAP_DAYS} days" in caveat
    assert "not necessarily announced by the signal session" in caveat
    assert caveat in vr.render_markdown(report)


# ---- runner entry (fixture data only) -----------------------------------------------------------

ASSET_HEADER = "symbol,name,exchange,status,class,tradable,marginable,shortable,fractionable,attributes,captured_at"
EARNINGS_HEADER = "symbol,fiscal_period,report_date,timing,release_time,eps_estimate,eps_actual,source,captured_at"


def _write_inputs(tmp_path):
    assets = tmp_path / "assets.csv"
    assets.write_text("\n".join([
        ASSET_HEADER,
        *(f"{s},{s} Corp,NYSE,active,us_equity,True,True,True,True,,2026-11-28T00:00:00+00:00" for s in ("AAA", "BBB", "CCC")),
        "DELI,Delisted Corp,NYSE,inactive,us_equity,False,False,False,False,,2026-11-28T00:00:00+00:00",
    ]) + "\n")
    earnings = tmp_path / "earnings.csv"
    earnings.write_text("\n".join([
        EARNINGS_HEADER,
        *(f"{s},2022Q3,2022-11-10,am,07:00,1.00,1.10,fixture,2022-11-10T10:00:00+00:00" for s in ("AAA", "BBB", "CCC")),
    ]) + "\n")
    return assets, earnings


RUN = dict(
    in_sample=(date(2023, 3, 1), date(2023, 12, 29)), out_of_sample=(date(2024, 1, 2), date(2024, 6, 28)),
    initial_cash=D("100000"), data_source="fixture", random_runs=3, random_seed=5,
    universe_options={"min_price": D("1"), "min_dollar_volume": D("1000000"), "min_history": 30,
                      "top_fraction": D("1")},
)


@pytest.fixture(scope="module")
def runner_report(tmp_path_factory):
    tmp_path = tmp_path_factory.mktemp("vs_runner")
    assets, earnings = _write_inputs(tmp_path)
    return vr.run_volatile_swing_report(
        strategy_config_path=None, symbols=("AAA", "BBB", "CCC", "DELI"), snapshot_path=tmp_path / "snap.json",
        asset_meta_path=assets, earnings_csv_path=earnings, env={},
        now=datetime(2026, 11, 28, tzinfo=timezone.utc), **RUN,
    )


def test_runner_entry_produces_a_full_report_from_fixture_data(runner_report):
    report = runner_report
    assert report["strategy_id"] == "volatile_swing" and report["data"]["provider"] == "fixture"
    assert set(report["setups"]) == {"A", "B"}
    assert [row["config_id"] for row in report["grid_in_sample"]] == list(GRID_IDS)
    assert report["baselines"]["spy_buy_and_hold"]["symbol"] == "SPY"
    assert set(report["baselines"]["context"]) == {"mean_reversion", "equal_weight_universe"}
    assert report["baselines"]["context"]["mean_reversion"]["trades"] == 0  # needs point-in-time risk data
    assert report["survivorship"]["delisted_names_included"] == 1
    for setup in ("A", "B"):
        assert report["setups"][setup]["random_entry"]["runs"] == 3
        assert report["gate"][setup]["verdict"] in ("PASS", "FAIL")
    json.loads(vr.render_json(report))
    assert "## Tuning grid" in vr.render_markdown(report)


def test_runner_entry_is_repeatable(tmp_path, runner_report):
    assets, earnings = _write_inputs(tmp_path)
    again = vr.run_volatile_swing_report(
        strategy_config_path=None, symbols=("AAA", "BBB", "CCC", "DELI"), snapshot_path=tmp_path / "snap.json",
        asset_meta_path=assets, earnings_csv_path=earnings, env={},
        now=datetime(2026, 11, 28, tzinfo=timezone.utc), **RUN,
    )
    assert vr.render_json(again) == vr.render_json(runner_report)


def test_runner_entry_is_a_backtest_whatever_the_configured_mode_says(tmp_path):
    # Step 6 (amendment A1): the controls entry may be shadow or paper, and the report runner neither refuses
    # nor acts on it. With the asset export missing it stops there, before any snapshot is touched.
    text = DEFAULT_STRATEGY_CONFIG_PATH.read_text().replace(
        "  volatile_swing:\n    mode: backtest", "  volatile_swing:\n    mode: paper", 1,
    )
    path = tmp_path / "strategies.yaml"
    path.write_text(text)
    with pytest.raises(BacktestError, match="cannot read asset export"):
        vr.run_volatile_swing_report(
            strategy_config_path=path, symbols=("AAA",), snapshot_path=tmp_path / "never.json",
            asset_meta_path=tmp_path / "missing-assets.csv", earnings_csv_path=tmp_path / "missing.csv", env={},
            **RUN,
        )
    assert not (tmp_path / "never.json").exists()


def test_runner_entry_rejects_two_frozen_configurations_for_one_setup(tmp_path):
    with pytest.raises(BacktestError, match="more than one frozen"):
        vr.run_volatile_swing_report(
            strategy_config_path=None, symbols=("AAA",), snapshot_path=tmp_path / "never.json",
            asset_meta_path=tmp_path / "x.csv", earnings_csv_path=tmp_path / "y.csv", env={},
            frozen_config_ids=("A_rsi5_sma3", "A_rsi10_sma5"), **RUN,
        )


def test_volatile_swing_is_not_a_supported_strategy_of_the_generic_runner():
    from trading_research.backtesting.strategy_backtest_runner import SUPPORTED_STRATEGIES

    assert "volatile_swing" not in SUPPORTED_STRATEGIES


# ---- safety boundary ----------------------------------------------------------------------------

FORBIDDEN_IMPORT_PARTS = (
    "anthropic", "openai", "requests", "httpx", "urllib", "socket", "subprocess", "broker", "scheduler",
    "forward_testing", "runtime", "llm",
)


@pytest.mark.parametrize("module", ["volatile_swing_baselines.py", "volatile_swing_report.py"])
def test_new_modules_import_no_broker_model_scheduler_or_network_code(module):
    tree = ast.parse((SRC / "backtesting" / module).read_text())
    imported = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported += [alias.name for alias in node.names]
        elif isinstance(node, ast.ImportFrom):
            imported.append(("." * node.level) + (node.module or ""))
            imported += [alias.name for alias in node.names]
    offending = [name for name in imported if any(part in name.lower() for part in FORBIDDEN_IMPORT_PARTS)]
    assert offending == []
