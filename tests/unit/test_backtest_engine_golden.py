"""Byte-identical regression guard for the shared backtest engine (volatile-swing plan, Step 3).

The golden digests in `tests/fixtures/backtest_engine_golden.json` were captured from the engine
BEFORE the opt-in volatile-swing options were added. Any change that alters run IDs or result
payloads for strategies that do not use those options fails here.

Regenerate only for an intentional, reviewed engine change:
    .venv/bin/python -c "from tests.unit.test_backtest_engine_golden import write_golden; write_golden()"
"""
from __future__ import annotations

import dataclasses
import hashlib
import json
import pathlib
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

import pytest

from trading_research.backtesting.configuration import BacktestConfiguration
from trading_research.backtesting.data_provider import FixtureHistoricalDataProvider
from trading_research.backtesting.strategy_backtest_runner import run_strategy_backtest_report
from trading_research.paper_books.config import PartialProfitSection, PartialProfitStage
from trading_research.strategies.backtest_adapter import run_strategy_backtest
from trading_research.strategies.contracts import StrategySignal, StrategyStatus

from tests.unit._strategy_test_helpers import NOW, build_bars

GOLDEN_PATH = pathlib.Path(__file__).resolve().parents[1] / "fixtures" / "backtest_engine_golden.json"
STRATEGY_IDS = ("momentum_breakout", "mean_reversion", "event_catalyst")
SYMBOLS = ("AAA", "BBB", "CCC")
RUNNER_START, RUNNER_END = date(2023, 1, 3), date(2024, 12, 31)
# momentum_breakout's scanner hashes factor values from statistics.pstdev, whose last float digits differ
# between Python 3.10/3.11 (CI) and 3.14 (local), so its signal IDs and run ID are interpreter-specific.
# Its report minus the run ID is identical across interpreters, so that is what the runner check pins.
RUNNER_RUN_ID_STABLE = ("mean_reversion",)


def _default(value):
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, (date, datetime)):
        return value.isoformat()
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return dataclasses.asdict(value)
    raise TypeError(type(value).__name__)


def _digest(payload) -> str:
    text = json.dumps(payload, sort_keys=True, default=_default, separators=(",", ":"))
    return hashlib.sha256(text.encode()).hexdigest()


def _closes(seed: int, count: int) -> list[float]:
    """Deterministic pseudo-random walk (LCG), no `random` module so it is stable across versions."""
    state, price, out = seed, 100.0, []
    for _ in range(count):
        state = (state * 1103515245 + 12345) % 2**31
        price *= 1 + ((state % 1000) - 500) / 12500.0  # roughly +/-4% per day
        out.append(round(price, 4))
    return out


def _bars_by_symbol(count: int = 140):
    first = date(2024, 1, 1)
    return {
        symbol: build_bars(_closes(seed, count), symbol=symbol, start=first)
        for symbol, seed in zip(SYMBOLS, (11, 29, 47))
    }


def _signal(strategy_id, symbol, bar, *, stop, target, holding):
    limit = bar.close
    return StrategySignal(
        strategy_id=strategy_id, strategy_version="1.0.0", symbol=symbol, signal_timestamp=NOW,
        data_as_of=datetime.combine(bar.session_date, datetime.min.time(), tzinfo=timezone.utc) + timedelta(hours=21),
        status=StrategyStatus.ELIGIBLE, signal_strength=0.7, entry_reference=limit, limit_reference=limit,
        invalidation_price=stop, initial_stop_reference=stop, target_reference=target,
        expected_holding_period=holding, reason_codes=("golden",), factor_values={"x": 1.0},
        data_quality="complete", configuration_hash="golden-cfg",
    )


def _signals(strategy_id, bars):
    out = []
    for offset, symbol in enumerate(SYMBOLS):
        for index in range(20 + offset * 3, len(bars[symbol]) - 3, 9):
            bar = bars[symbol][index]
            variant = (index + offset) % 4
            stop = (bar.close * (Decimal("0.97"), Decimal("0.94"), Decimal("0.90"), Decimal("0.96"))[variant]).quantize(Decimal("0.0001"))
            target = (bar.close * Decimal("1.05")).quantize(Decimal("0.0001")) if variant in (1, 2) else None
            holding = (3, 6, 8, 10)[variant]
            out.append(_signal(strategy_id, symbol, bar, stop=stop, target=target, holding=holding))
    return tuple(out)


def _configs(bars):
    first, last = bars[SYMBOLS[0]][0].session_date, bars[SYMBOLS[0]][-1].session_date
    def make(**extra) -> BacktestConfiguration:
        return BacktestConfiguration(
            start_date=first, end_date=last, symbols=SYMBOLS, initial_cash=Decimal("100000"), atr_period=5, **extra,
        )

    return {
        "plain": make(),
        "costs": make(slippage_bps=Decimal("5"), fee_per_order=Decimal("1")),
        "partial": make(partial_profit=PartialProfitSection(
            enabled=True, stages=(
                PartialProfitStage(stage=1, trigger_r_multiple=Decimal("1"), close_fraction=Decimal("0.5")),
                PartialProfitStage(stage=2, trigger_r_multiple=Decimal("2"), close_fraction=Decimal("0.5")),
            ),
        )),
    }


def _engine_payload(result):
    br = result.backtest_result
    return {
        "run_id": br.backtest_run_id, "configuration_hash": br.configuration_hash,
        "fills": br.fills, "daily_states": br.daily_states, "rejected": br.rejected_entries,
        "metrics": br.metrics, "unresolved": br.unresolved_evaluations,
        "breaches": br.drawdown_breach_sessions, "strategy_metrics": result.metrics,
    }


def compute_golden() -> dict:
    bars = _bars_by_symbol()
    provider = FixtureHistoricalDataProvider(bars)
    golden: dict = {"engine": {}, "runner": {}}
    for strategy_id in STRATEGY_IDS:
        signals = _signals(strategy_id, bars)
        for name, configuration in _configs(bars).items():
            result = run_strategy_backtest(
                strategy_id=strategy_id, signals=signals, configuration=configuration, data_provider=provider,
            )
            exits = sorted({str(f.exit_reason) for f in result.backtest_result.fills if f.side == "SELL"})
            golden["engine"][f"{strategy_id}/{name}"] = {
                "run_id": result.backtest_result.backtest_run_id,
                "payload_sha256": _digest(_engine_payload(result)),
                "fills": len(result.backtest_result.fills), "exit_reasons": exits,
            }
    for strategy_id in ("momentum_breakout", "mean_reversion"):
        report = run_strategy_backtest_report(
            strategy_id=strategy_id, symbols=SYMBOLS, start=RUNNER_START, end=RUNNER_END,
            initial_cash=Decimal("100000"), data_source="fixture", snapshot_path=None, benchmark="SPY",
            env={}, now=datetime(2025, 1, 15, tzinfo=timezone.utc),
        )
        without_run_id = json.loads(json.dumps(report, default=_default))
        del without_run_id["run"]["backtest_run_id"]
        entry = {"report_sha256_without_run_id": _digest(without_run_id)}
        if strategy_id in RUNNER_RUN_ID_STABLE:
            entry["run_id"] = report["run"]["backtest_run_id"]
        golden["runner"][strategy_id] = entry
    return golden


def write_golden() -> None:
    GOLDEN_PATH.write_text(json.dumps(compute_golden(), indent=2, sort_keys=True) + "\n")


@pytest.fixture(scope="module")
def current():
    return compute_golden()


@pytest.fixture(scope="module")
def golden():
    return json.loads(GOLDEN_PATH.read_text())


def test_golden_scenarios_exercise_a_range_of_exits(golden):
    reasons = {r for row in golden["engine"].values() for r in row["exit_reasons"]}
    assert {"HARD_OR_TRAILING_STOP", "MAXIMUM_HOLDING_PERIOD"} <= reasons
    assert all(row["fills"] > 0 for row in golden["engine"].values())


@pytest.mark.parametrize("strategy_id", STRATEGY_IDS)
@pytest.mark.parametrize("config_name", ("plain", "costs", "partial"))
def test_engine_run_ids_and_payloads_are_byte_identical(current, golden, strategy_id, config_name):
    key = f"{strategy_id}/{config_name}"
    assert current["engine"][key] == golden["engine"][key]


@pytest.mark.parametrize("strategy_id", ("momentum_breakout", "mean_reversion"))
def test_runner_reports_are_byte_identical_and_stable_run_ids_unchanged(current, golden, strategy_id):
    assert current["runner"][strategy_id] == golden["runner"][strategy_id]
