"""Funnel, trade diagnostics, slices, bootstrap and the development gate (volatile-swing v2 plan R1/R3).

Offline: hand-built results, synthetic bars and the fixture engine only.
"""
from __future__ import annotations

import ast
import hashlib
import json
from dataclasses import replace
from datetime import date, datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from trading_research.backtesting import research_diagnostics as rd
from trading_research.backtesting import volatile_swing_report as vr
from trading_research.backtesting.configuration import BacktestConfiguration
from trading_research.backtesting.data_provider import FixtureHistoricalDataProvider
from trading_research.backtesting.engine import run_backtest
from trading_research.backtesting.models import (
    BacktestDailyState,
    BacktestError,
    BacktestFill,
    BacktestResult,
    EntrySignal,
    HistoricalBar,
)
from trading_research.backtesting.volatile_swing_baselines import GRID_IDS
from trading_research.backtesting.volatile_universe import AssetMeta, UniverseSessionResult
from trading_research.strategies.config import VolatileSwingConfig

D = Decimal
SRC = Path(__file__).resolve().parents[2] / "src" / "trading_research"


def _bar(symbol, day, open_, high, low, close):
    return HistoricalBar(
        symbol=symbol, session_date=day, open=D(open_), high=D(high), low=D(low), close=D(close), volume=1000,
        available_at=datetime(day.year, day.month, day.day, 21, tzinfo=timezone.utc),
    )


def _fill(symbol, side, day, price, quantity=10, *, reason=None, position=None, slippage="0", order=None, seq=1):
    return BacktestFill(
        fill_id=f"{symbol}-{side}-{day}", order_id=order or f"bt-order-{symbol}-{day}", symbol=symbol, side=side,
        quantity=D(quantity), fill_price=D(price), fees=D("0"), slippage=D(slippage), market_date=day,
        exit_reason=reason, fill_sequence=seq, position_id=position or f"p-{symbol}-{day}",
    )


def _result(days, equity, fills=(), *, invested=None, rejected=(), unresolved=(), breaches=()):
    invested = invested or [0] * len(days)
    states = tuple(
        BacktestDailyState(
            market_date=day, cash=D(value) - D(held), equity=D(value), realized_pnl=D(0), unrealized_pnl=D(0),
            drawdown_fraction=D(0),
        )
        for day, value, held in zip(days, equity, invested)
    )
    return BacktestResult(
        backtest_run_id="run", configuration_hash="hash", daily_states=states, fills=tuple(fills),
        rejected_entries=tuple(rejected), metrics={"initial_equity": D(equity[0])},
        unresolved_evaluations=tuple(unresolved), drawdown_breach_sessions=tuple(breaches),
    )


def _round_trip(symbol, entry_day, exit_day, entry, exit_, quantity=10, reason="SIGNAL_EXIT"):
    position = f"p-{symbol}-{entry_day}"
    return (
        _fill(symbol, "BUY", entry_day, entry, quantity, position=position),
        _fill(symbol, "SELL", exit_day, exit_, quantity, reason=reason, position=position, seq=2),
    )


DAYS = [date(2021, 12, 30), date(2021, 12, 31), date(2022, 1, 3), date(2022, 1, 4), date(2022, 1, 5)]


def _sliced_result():
    fills = (
        *_round_trip("AAA", DAYS[0], DAYS[1], "10", "13"),  # +30, 2021
        *_round_trip("BBB", DAYS[2], DAYS[3], "20", "19", reason="HARD_OR_TRAILING_STOP"),  # -10, 2022
        *_round_trip("CCC", DAYS[3], DAYS[4], "10", "12"),  # +20, 2022
    )
    return _result(DAYS, [1000, 1030, 1025, 1020, 1040], fills, invested=[100, 0, 200, 100, 0])


# ---- funnel -------------------------------------------------------------------------------------

def _universe():
    return {
        date(2022, 1, 3): UniverseSessionResult(
            session=date(2022, 1, 3), eligible=("AAA",), ranks={"AAA": 1, "DEAD": 2},
            exclusions={
                "DEAD": ("not_top_volatility",), "ETF": ("non_common_stock_name",),
                "GONE": ("no_bar",), "LOW": ("price_below_minimum",), "NEW": ("insufficient_history",),
                "THIN": ("dollar_volume_below_minimum",),
            },
        ),
    }


def _status(symbol):
    return "delisted" if symbol == "DEAD" else "active"


def _by_stage(counts):
    return {row["stage"]: row for row in counts}


def test_universe_stages_count_the_survivors_of_each_rule_by_year_and_status():
    counts = _by_stage(rd.funnel_counts(rd.universe_stage_rows(_universe(), _status)))
    totals = {name: counts[name]["total"] for name in rd.FUNNEL_STAGES[:5]}
    assert totals == {"listings": 6, "common_stock": 5, "price_liquidity": 3, "history": 2, "atr_rank": 1}
    assert counts["history"]["by_status"] == {"active": 1, "delisted": 1}
    assert counts["history"]["by_year"] == {2022: 2}
    assert counts["history"]["by_year_status"] == {2022: {"active": 1, "delisted": 1}}


def test_funnel_keeps_the_fixed_order_and_marks_unmeasured_stages():
    out = rd.funnel_counts([("exited", []), ("listings", [(date(2021, 1, 4), "A", "active")])])
    assert [row["stage"] for row in out] == list(rd.FUNNEL_STAGES)
    by_stage = _by_stage(out)
    assert by_stage["exited"]["total"] == 0 and by_stage["filled"]["total"] is None


@pytest.mark.parametrize("stages, message", [
    ([("mystery", [])], "unknown funnel stage"),
    ([("listings", []), ("listings", [])], "more than once"),
    ([("listings", [(date(2021, 1, 4), "A", "gone")])], "status"),
])
def test_funnel_rejects_bad_input(stages, message):
    with pytest.raises(BacktestError, match=message):
        rd.funnel_counts(stages)


def test_listing_status_reads_the_asset_export():
    meta = {"OLD": AssetMeta(symbol="OLD", name="Old Co", exchange="NYSE", status="inactive")}
    assert rd.listing_status(meta, "OLD") == "delisted"
    assert rd.listing_status(meta, "NOPE") == "active"


def test_scanner_stages_split_profile_failures_setups_and_earnings():
    day = date(2022, 1, 3)
    names = ("PRICE", "PLAIN", "OK", "BLOCK", "UNCOV")
    universe = {day: UniverseSessionResult(session=day, eligible=names, ranks={}, exclusions={})}
    evaluations = [
        (day, "PRICE", ("screener_gate_failed:max_share_price", "screener_gate_failed:max_realized_volatility")),
        (day, "PLAIN", ("setup_a_not_triggered",)),
        (day, "OK", ("setup:A", "entry:rsi2_below_threshold")),
        (day, "BLOCK", ("setup:A", "earnings_in_holding_window")),
        (day, "UNCOV", ("setup:A", "earnings_not_covered")),
        (day, "OUTSIDE", ("setup:A",)),  # not in the universe that session: not counted
    ]
    counts = rd.funnel_counts(rd.scanner_stage_rows(universe, evaluations, _status))
    totals = {row["stage"]: row["total"] for row in counts if row["total"] is not None}
    assert totals == {
        "screening_profile": 4, "screening_profile:max_realized_volatility": 1,
        "screening_profile:max_share_price": 1, "setup_signal": 3, "earnings_blocked": 1,
        "earnings_uncovered": 1, "earnings_clear": 1,
    }
    order = [row["stage"] for row in counts]
    assert order.index("screening_profile:max_share_price") < order.index("setup_signal")


def _signal(name, symbol, day=date(2021, 12, 31)):
    return EntrySignal(
        signal_id=name, symbol=symbol, generated_after_session=day, limit_price=D("10"), quantity_hint=D("1"),
    )


def test_engine_stages_follow_each_signal_and_date_it_by_the_signal_session():
    signals = [_signal(name, name.upper()) for name in ("held", "full", "halt", "miss", "open", "done")]
    fills = (
        _fill("DONE", "BUY", DAYS[2], "10", order="bt-order-done", position="p1"),
        _fill("DONE", "SELL", DAYS[3], "11", position="p1", reason="SIGNAL_EXIT", seq=2),
        _fill("OPEN", "BUY", DAYS[2], "10", order="bt-order-open", position="p2"),
    )
    rejected = (
        {"signal_id": "held", "reason": "POSITION_ALREADY_OPEN"},
        {"signal_id": "full", "reason": "MAX_OPEN_POSITIONS"},
        {"signal_id": "halt", "reason": "DRAWDOWN_LIMIT"},
        {"signal_id": "miss", "reason": "LIMIT_NOT_FILLED"},
    )
    result = _result(DAYS, [1000] * 5, fills, rejected=rejected)
    counts = _by_stage(rd.funnel_counts(rd.engine_stage_rows(result, signals, _status)))
    assert [counts[name]["total"] for name in ("capacity", "risk_halt", "accepted_order", "filled", "exited")] == [
        2, 1, 3, 2, 1,
    ]
    assert counts["accepted_order:LIMIT_NOT_FILLED"]["total"] == 1
    assert counts["capacity:MAX_OPEN_POSITIONS"]["total"] == 1
    assert counts["risk_halt:DRAWDOWN_LIMIT"]["total"] == 1
    assert counts["filled"]["by_year"] == {2021: 2}  # signal session year, though filled in 2022

    assert rd.limit_fill_summary(result) == {
        "orders": 3, "filled": 2, "limit_not_filled": 1, "limit_not_filled_rate": D("0.333333"),
    }


# ---- excursions ---------------------------------------------------------------------------------

def _flat_history(symbol="AAA", count=16):
    # Constant range 9..11 around 10: ATR(14) is exactly 2.
    return [_bar(symbol, date(2022, 1, day), "10", "11", "9", "10") for day in range(1, count + 1)]


def test_excursions_are_in_entry_atr_and_stop_at_the_exit():
    entry_day, hold_day, exit_day = date(2022, 2, 1), date(2022, 2, 2), date(2022, 2, 3)
    bars = _flat_history() + [
        _bar("AAA", entry_day, "10", "12", "9", "11"),
        _bar("AAA", hold_day, "11", "15", "7", "12"),
        _bar("AAA", exit_day, "12", "30", "1", "20"),  # range after the next-open exit is ignored
    ]
    result = _result([entry_day, hold_day, exit_day], [1000, 1000, 1000], _round_trip("AAA", entry_day, exit_day,
                                                                                      "10", "12"))
    found = rd.trade_excursions(result, {"AAA": bars})
    trade = found["trades"][0]
    assert trade["atr_at_entry"] == D("2")
    assert (trade["mae_atr"], trade["mfe_atr"]) == (D("1.5"), D("2.5"))
    assert trade["holding_sessions"] == 2 and trade["exit_reason"] == "SIGNAL_EXIT"
    assert found["summary"]["mae_atr"]["p50"] == D("1.5")
    assert found["summary"]["by_exit_reason"]["SIGNAL_EXIT"]["trades"] == 1


def test_an_intraday_limit_entry_does_not_count_the_high_before_the_fill():
    entry_day, exit_day = date(2022, 2, 1), date(2022, 2, 2)
    bars = _flat_history() + [
        _bar("AAA", entry_day, "14", "16", "9", "11"),  # opened above the fill, so filled on the way down
        _bar("AAA", exit_day, "11", "11", "11", "11"),
    ]
    result = _result([entry_day, exit_day], [1000, 1000], _round_trip("AAA", entry_day, exit_day, "10", "11"))
    trade = rd.trade_excursions(result, {"AAA": bars})["trades"][0]
    assert (trade["mae_atr"], trade["mfe_atr"]) == (D("0.5"), D("0.5"))


def test_excursions_without_enough_history_are_unmeasured_not_zero():
    entry_day, exit_day = date(2022, 2, 1), date(2022, 2, 2)
    bars = [_bar("AAA", day, "10", "11", "9", "10") for day in (entry_day, exit_day)]
    result = _result([entry_day, exit_day], [1000, 1000], _round_trip("AAA", entry_day, exit_day, "10", "11"))
    found = rd.trade_excursions(result, {"AAA": bars})
    assert found["trades"][0]["mae_atr"] is None
    assert found["summary"]["trades"] == 1 and found["summary"]["trades_measured"] == 0
    assert found["summary"]["mae_atr"]["p50"] is None


def test_excursion_atr_matches_the_engine_stop_distance():
    days = [date(2022, 3, day) for day in range(1, 26)]
    bars = tuple(_bar("AAA", day, "10", str(10 + (i % 3) + 1), str(9 - (i % 2)), "10") for i, day in enumerate(days))
    config = BacktestConfiguration(start_date=days[0], end_date=days[-1], symbols=("AAA",), initial_cash=D("10000"))
    signal = EntrySignal(
        signal_id="s", symbol="AAA", generated_after_session=days[18], limit_price=D("10"), quantity_hint=D("10"),
        maximum_holding_sessions=2,
    )
    result = run_backtest(
        configuration=config, data_provider=FixtureHistoricalDataProvider({"AAA": bars}), signals=(signal,),
    )
    found = rd.trade_excursions(result, {"AAA": bars})["trades"][0]
    buy = next(fill for fill in result.fills if fill.side == "BUY")
    expected = rd.average_true_range(
        [rd.OHLCBar(b.session_date, b.high, b.low, b.close) for b in bars if b.session_date < buy.market_date],
    )
    assert found["atr_at_entry"] == expected


def test_drawdown_breaches_list_the_positions_carried_into_the_session():
    fills = (*_round_trip("AAA", DAYS[0], DAYS[2], "10", "9"), _fill("BBB", "BUY", DAYS[1], "10"))
    result = _result(DAYS, [1000] * 5, fills, breaches=(DAYS[2], DAYS[4]))
    assert rd.drawdown_breaches(result) == [
        {"session": DAYS[2], "open_symbols": ["AAA", "BBB"]},
        {"session": DAYS[4], "open_symbols": ["BBB"]},
    ]


# ---- exposure and slices ------------------------------------------------------------------------

def test_exposure_metrics():
    result = _sliced_result()
    found = rd.exposure_metrics(result)
    gross = (D(100) / 1000 + D(200) / 1025 + D(100) / 1020) / 5
    assert found["average_gross_exposure"] == gross.quantize(D("0.000001"))
    assert found["time_in_market"] == D("1")  # exit sessions count as in the market
    notional = D(10) * (10 + 13 + 20 + 19 + 10 + 12)
    average_equity = D(1000 + 1030 + 1025 + 1020 + 1040) / 5
    assert found["turnover_per_year"] == (notional / average_equity * 252 / 5).quantize(D("0.000001"))
    assert found["average_invested_capital"] == D("80")
    assert found["return_on_invested_capital"] == D("0.5")


def test_exposure_of_an_idle_run_has_no_return_on_capital():
    found = rd.exposure_metrics(_result(DAYS, [1000] * 5))
    assert found["time_in_market"] == 0 and found["return_on_invested_capital"] is None


def test_per_year_metrics_attribute_trades_by_exit_year():
    found = rd.per_year_metrics(_sliced_result())
    assert sorted(found) == [2021, 2022]
    assert found[2021]["trades"] == 1 and found[2021]["expectancy"] == D("30")
    assert found[2022]["trades"] == 2 and found[2022]["expectancy"] == D("5")
    assert found[2021]["sharpe"] is None  # one return only
    assert found[2022]["sharpe"] is not None


def test_concentration_by_stock_sector_and_year():
    found = rd.concentration(_sliced_result(), {"AAA": "tech", "CCC": "tech"})
    assert found["net_profit"] == D("40")
    assert (found["top_stock"], found["top_stock_share"]) == ("AAA", D("0.75"))
    assert found["top_5_share"] == D("1")
    assert found["by_sector"]["tech"]["share"] == D("1.25")
    assert found["by_sector"]["unknown"]["net_pnl"] == D("-10")
    assert found["by_year"][2021]["share"] == D("0.75")
    assert rd.concentration(_sliced_result())["by_sector"] is None


def test_concentration_shares_are_undefined_without_a_net_profit():
    result = _result(DAYS, [1000] * 5, _round_trip("AAA", DAYS[0], DAYS[1], "10", "9"))
    found = rd.concentration(result)
    assert found["top_stock_share"] is None and found["by_year"][2021]["share"] is None


# ---- bootstrap ----------------------------------------------------------------------------------

RETURNS = [D(((i * 7) % 11) - 4) / D(1000) for i in range(100)]


def test_block_bootstrap_is_deterministic_for_a_seed():
    first = rd.block_bootstrap(RETURNS, block=7, draws=200, seed=3)
    assert first == rd.block_bootstrap(RETURNS, block=7, draws=200, seed=3)
    assert first != rd.block_bootstrap(RETURNS, block=7, draws=200, seed=4)
    for key in ("mean_daily_return", "sharpe"):
        assert first[key]["low"] < first[key]["high"]


def test_block_bootstrap_of_a_constant_series_has_no_sharpe():
    found = rd.block_bootstrap([D("0.001")] * 30, draws=50, seed=1)
    assert found["mean_daily_return"] == {"low": D("0.001"), "high": D("0.001")}
    assert found["sharpe"] is None


def test_block_bootstrap_needs_two_returns():
    found = rd.block_bootstrap([D("0.01")], seed=1)
    assert found["draws"] == 2000 and found["block"] == 20
    assert found["mean_daily_return"] is None and found["sharpe"] is None
    with pytest.raises(BacktestError):
        rd.block_bootstrap(RETURNS, block=0, seed=1)


def test_trade_expectancy_bootstrap_resamples_sessions_deterministically():
    result = _sliced_result()
    first = rd.trade_expectancy_bootstrap(result, block=1, draws=300, seed=5)
    assert first == rd.trade_expectancy_bootstrap(result, block=1, draws=300, seed=5)
    assert D("-10") <= first["expectancy"]["low"] <= first["expectancy"]["high"] <= D("30")
    # One block covering every session is a rotation of the sample: always the sample expectancy.
    whole = rd.trade_expectancy_bootstrap(result, block=20, draws=50, seed=5)["expectancy"]
    assert whole["low"] == whole["high"] == (D(40) / 3).quantize(D("0.000001"))


# ---- costs and gate -----------------------------------------------------------------------------

def test_cost_stress_sets_only_the_two_cost_levels():
    base = BacktestConfiguration(
        start_date=DAYS[0], end_date=DAYS[-1], symbols=("AAA",), initial_cash=D("1000"),
        entry_slippage_on_clamped_limit=True,
    )
    pair = rd.cost_stress(base)
    assert (pair["base"].slippage_bps, pair["base"].stop_slippage_multiplier) == (D("10"), D("2"))
    assert (pair["stress"].slippage_bps, pair["stress"].stop_slippage_multiplier) == (D("20"), D("2"))
    assert replace(pair["stress"], slippage_bps=D("10")) == pair["base"]
    assert pair["stress"].entry_slippage_on_clamped_limit


def _gate(**overrides):
    kwargs: dict[str, Any] = dict(
        label="trend_pullback.atr_none.limit", trades=100, expectancy=D("1"),
        per_year_expectancy={2021: D("1"), 2022: D("-1"), 2023: D("1")}, stress_expectancy=D("0.1"),
        sharpe=D("1.0"), random_p95_sharpe=D("0.9"), top_stock_share=D("0.20"), max_drawdown=D("-0.20"),
        missing_position_bars=0,
    )
    kwargs.update(overrides)
    return rd.evaluate_development_gate(**kwargs)


def test_development_gate_passes_at_the_limits():
    result = _gate()
    assert result.passed and result.failures == () and result.setup == "trend_pullback.atr_none.limit"


@pytest.mark.parametrize("override, failed", [
    ({"trades": 99}, "min_trades"),
    ({"expectancy": D("0")}, "positive_expectancy"),
    ({"expectancy": None}, "positive_expectancy"),
    ({"per_year_expectancy": {2021: D("1"), 2022: D("0"), 2023: D("-1"), 2020: D("5")}}, "positive_expectancy_years"),
    ({"per_year_expectancy": {2021: D("1")}}, "positive_expectancy_years"),
    ({"stress_expectancy": D("-0.1")}, "positive_expectancy_stress_costs"),
    ({"stress_expectancy": None}, "positive_expectancy_stress_costs"),
    ({"sharpe": D("0.9")}, "sharpe_above_random_p95"),
    ({"random_p95_sharpe": None}, "sharpe_above_random_p95"),
    ({"top_stock_share": D("0.2001")}, "top_stock_concentration"),
    ({"top_stock_share": None}, "top_stock_concentration"),
    ({"max_drawdown": D("-0.2001")}, "max_drawdown"),
    ({"max_drawdown": None}, "max_drawdown"),
    ({"missing_position_bars": 1}, "no_stale_position_marks"),
    ({"missing_position_bars": None}, "no_stale_position_marks"),
])
def test_each_development_criterion_fails_on_its_own(override, failed):
    result = _gate(**override)
    assert not result.passed and result.failures == (failed,)


# ---- report wiring ------------------------------------------------------------------------------

def _summary(run_id, trades=120):
    return {
        "backtest_run_id": run_id, "trades": trades, "signals": trades, "expectancy": D("5"),
        "win_rate": D("0.55"), "total_return": D("0.12"), "max_drawdown": D("-0.10"), "sharpe": D("1.2"),
        "missing_position_bars": 0, "exit_reasons": {"SIGNAL_EXIT": 70},
    }


def _report(**extra):
    random_entry = {
        "runs": 200, "seed": 1, "runs_with_trades": 200, "sharpe": {"p50": D("0.2"), "p95": D("0.8")},
        "expectancy": {"p50": D("1"), "p95": D("4")},
    }
    return vr.build_report(
        strategy_config=VolatileSwingConfig(
            enabled=True, setup_a_rsi2_entry=D("10"), setup_a_exit_sma_days=5,
            setup_b_range_entry_fraction=D("0.10"), setup_b_range_exit="midpoint", configuration_hash="pinned",
        ),
        in_sample=(date(2018, 1, 1), date(2023, 12, 31)), out_of_sample=(date(2024, 1, 1), date(2026, 11, 27)),
        setups={"A": _summary("oos-a") | {"random_entry": random_entry}},
        spy={"total_return": D("0.3"), "sharpe": D("0.9"), "max_drawdown": D("-0.19")},
        context={"mean_reversion": {"trades": 0, "note": "n"}},
        survivorship={
            "delisted_names_included": 0, "inactive_common_stock_candidates": 10, "coverage_fraction": None,
            "delisted_names_ever_in_universe": 0, "thin": True, "caveat": "Thin.",
        },
        grid={config_id: _summary(f"is-{config_id}") for config_id in GRID_IDS}, **extra,
    )


# Digests of the two renderings of `_report()` without diagnostics, as the report code produced them before
# the diagnostics section existed. A change here means v1 reports are no longer byte-identical.
V1_JSON_SHA256 = "7abe95cb68c345c916c5243f196dc181d6a0e1e21d8bc38c61f4c6b7b2a9a9b9"
V1_MARKDOWN_SHA256 = "ffa10b434f2584220714b7891b1984bd8fd2dfe02d9b0b85aca73299857caf21"


@pytest.mark.parametrize("extra", [{}, {"diagnostics": None}, {"diagnostics": {}}])
def test_v1_report_without_diagnostics_is_byte_identical(extra):
    report = _report(**extra)
    assert "diagnostics" not in report
    assert hashlib.sha256(vr.render_json(report).encode()).hexdigest() == V1_JSON_SHA256
    assert hashlib.sha256(vr.render_markdown(report).encode()).hexdigest() == V1_MARKDOWN_SHA256


def test_diagnostics_section_is_rendered_when_supplied():
    result = _sliced_result()
    bars = {symbol: [_bar(symbol, day, "10", "11", "9", "10") for day in DAYS] for symbol in ("AAA", "BBB", "CCC")}
    block = rd.diagnostics_block(
        result, bars, seed=1, entry_order="next_open", sector_of={"AAA": "tech"},
    )
    block["funnel"] = rd.funnel_counts(rd.universe_stage_rows(_universe(), _status))
    block["gate"] = _gate(trades=3)
    report = _report(diagnostics={"v2.variant": block, "a.control": {"entry_order": "limit_at_signal_close"}})
    assert list(report["diagnostics"]) == ["a.control", "v2.variant"]
    assert report["diagnostics"]["v2.variant"]["gate"]["failures"] == ["min_trades"]
    assert json.loads(vr.render_json(report))["diagnostics"]["v2.variant"]["per_year"]["2021"]["trades"] == 1
    text = vr.render_markdown(report)
    assert text == vr.render_markdown(report)
    for heading in (
        "## Diagnostics", "### v2.variant", "Development gate: FAIL (failed: min_trades)", "#### Funnel",
        "#### Trade excursions", "#### Exposure", "#### Per year", "#### Concentration", "#### Block bootstrap",
        "#### Drawdown breach sessions",
    ):
        assert heading in text
    assert "| history | 2 | 1 | 1 | 2 |" in text
    assert "| filled | n/a | n/a | n/a | n/a |" in text
    assert text.index("## Diagnostics") < text.index("## Caveats")


def test_research_diagnostics_imports_no_broker_model_scheduler_or_network_code():
    tree = ast.parse((SRC / "backtesting" / "research_diagnostics.py").read_text())
    imported = [
        node.module or "" for node in ast.walk(tree) if isinstance(node, ast.ImportFrom)
    ] + [alias.name for node in ast.walk(tree) if isinstance(node, ast.Import) for alias in node.names]
    banned = ("broker", "research.", "model", "scheduler", "shadow", "requests", "httpx", "socket", "urllib")
    assert not [name for name in imported if name != "models" and any(word in name for word in banned)]
