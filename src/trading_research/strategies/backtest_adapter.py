"""Per-strategy backtests built on the existing point-in-time engine
(Milestone 23, B8).

Reuses `backtesting.engine.run_backtest` rather than building a second
execution engine: a `StrategySignal` is translated into the same
`EntrySignal` contract the engine already enforces (next-session entry,
limit-order fill, ATR stop/target, transaction costs, maximum holding
period, no future data). Zero LLM calls — this module only imports other
deterministic modules.
"""
from __future__ import annotations

from collections.abc import Collection, Mapping
from dataclasses import dataclass
from datetime import date
from decimal import Decimal

from ..backtesting.configuration import BacktestConfiguration
from ..backtesting.data_provider import HistoricalDataProvider
from ..backtesting.engine import run_backtest
from ..backtesting.models import (
    SIGNAL_EXIT_FLAGGED_SESSION,
    BacktestError,
    BacktestResult,
    EntrySignal,
    SignalExitRule,
)
from .contracts import StrategySignal, StrategyStatus, derive_strategy_signal_content_id
from .strategy_metrics import StrategyBacktestMetrics, compute_strategy_metrics

# The shared engine caps quantity by risk-fraction and available cash
# (`min(signal.quantity_hint, risk_qty, cash_qty)`); this ceiling only
# exists so a strategy backtest is never itself the binding constraint.
DEFAULT_QUANTITY_HINT = Decimal("1000000")


SIGNAL_EXIT_PREFIX = "signal_exit:"
_SMA_EXIT_PREFIX = "close_above_sma_"
_RANGE_EXIT_CODES = ("range_midpoint", "range_top")
# Needs peers as well as the symbol's own bars, so the run supplies the sessions (`signal_exit_flags`).
_FLAGGED_EXIT_CODES = ("relative_return_non_negative",)


def signal_exit_rule_from_signal(signal: StrategySignal) -> SignalExitRule | None:
    """Translate a strategy's `signal_exit:*` reason code into an engine `SignalExitRule`.

    Strategies without such a code (every strategy except `volatile_swing`) get None, so their
    `EntrySignal` is unchanged. A malformed or ambiguous code fails closed rather than being ignored,
    because silently dropping it would turn a close-based exit into a plain time exit."""
    codes = [code for code in signal.reason_codes if code.startswith(SIGNAL_EXIT_PREFIX)]
    if not codes:
        return None
    if len(codes) > 1:
        raise BacktestError(f"signal carries more than one signal exit code: {codes}")
    name = codes[0][len(SIGNAL_EXIT_PREFIX):]
    if name.startswith(_SMA_EXIT_PREFIX):
        digits = name[len(_SMA_EXIT_PREFIX):]
        if not digits.isdecimal() or int(digits) <= 0:
            raise BacktestError(f"invalid signal exit code {codes[0]!r}")
        return SignalExitRule(kind="close_above_sma", sma_days=int(digits))
    if name in _RANGE_EXIT_CODES:
        level = signal.factor_values.get("exit_level")
        if level is None or level <= 0:
            raise BacktestError(f"signal exit code {codes[0]!r} needs a positive exit_level factor")
        return SignalExitRule(kind="close_at_or_above_level", level=Decimal(repr(float(level))))
    if name in _FLAGGED_EXIT_CODES:
        return SignalExitRule(kind=SIGNAL_EXIT_FLAGGED_SESSION)
    raise BacktestError(f"unknown signal exit code {codes[0]!r}")


def strategy_signal_to_entry_signal(
    signal: StrategySignal, *, quantity_hint: Decimal = DEFAULT_QUANTITY_HINT, entry_priority: int | None = None,
) -> EntrySignal:
    if signal.status != StrategyStatus.ELIGIBLE:
        raise BacktestError(f"only ELIGIBLE signals can be backtested, got {signal.status}")
    if signal.data_as_of is None:
        raise BacktestError("signal is missing data_as_of — cannot anchor a point-in-time entry session")
    limit_price = signal.limit_reference or signal.entry_reference
    if limit_price is None:
        raise BacktestError("signal is missing both limit_reference and entry_reference")
    # Milestone 25 Part B10: the same content-identity ID used by the
    # execution boundary — never a second, independently-derived ID.
    signal_id = derive_strategy_signal_content_id(signal)
    return EntrySignal(
        signal_id=signal_id, symbol=signal.symbol,
        generated_after_session=signal.data_as_of.date(),
        limit_price=limit_price, quantity_hint=quantity_hint,
        # Milestone 24 Part C3: carry the strategy's own exit levels through
        # to the shared engine so it never silently substitutes its generic
        # ATR default for what the strategy actually decided.
        initial_stop_reference=signal.initial_stop_reference,
        target_reference=signal.target_reference,
        maximum_holding_sessions=signal.expected_holding_period,
        strategy_signal_id=signal_id,
        signal_exit=signal_exit_rule_from_signal(signal),
        entry_priority=entry_priority,
    )


@dataclass(frozen=True)
class StrategyBacktestResult:
    strategy_id: str
    backtest_result: BacktestResult
    metrics: StrategyBacktestMetrics


def run_strategy_backtest(
    *, strategy_id: str, signals: tuple[StrategySignal, ...], configuration: BacktestConfiguration,
    data_provider: HistoricalDataProvider, regime_by_date: dict | None = None, conn=None,
    run_context: dict | None = None, history_start: date | None = None, preserve_signal_order: bool = False,
    signal_exit_flags: Mapping[str, Collection[date]] | None = None,
) -> StrategyBacktestResult:
    """Backtest one strategy's ELIGIBLE signals on the shared engine.

    `preserve_signal_order=True` passes each signal's position in `signals` to the engine as its
    `entry_priority`, so among signals generated after the same session the earlier one takes a
    contested open slot (the caller's ranking, e.g. `volatile_swing.order_candidates`). The default
    keeps the engine's legacy signal-id order and run IDs."""
    strategy_signals = tuple(
        s for s in signals if s.strategy_id == strategy_id and s.status == StrategyStatus.ELIGIBLE
    )
    # Milestone 24 Part C2: one strategy backtest must not silently blend
    # signals produced under different strategy versions/configurations —
    # a mixed set would make the resulting metrics unattributable to any
    # single, reproducible strategy definition.
    versions = {s.strategy_version for s in strategy_signals}
    config_hashes = {s.configuration_hash for s in strategy_signals}
    if len(versions) > 1 or len(config_hashes) > 1:
        raise BacktestError(
            f"strategy backtest for {strategy_id!r} received mixed strategy definitions: "
            f"versions={sorted(versions)} configuration_hashes={sorted(config_hashes)}"
        )
    strategy_version = next(iter(versions), None)
    strategy_config_hash = next(iter(config_hashes), None)
    entry_signals = tuple(
        strategy_signal_to_entry_signal(s, entry_priority=index if preserve_signal_order else None)
        for index, s in enumerate(strategy_signals)
    )
    result = run_backtest(
        configuration=configuration, data_provider=data_provider, signals=entry_signals, conn=conn,
        strategy_id=strategy_id, strategy_version=strategy_version, strategy_config_hash=strategy_config_hash,
        run_context=run_context, history_start=history_start, signal_exit_flags=signal_exit_flags,
    )
    metrics = compute_strategy_metrics(result, entry_signals, regime_by_date=regime_by_date)
    return StrategyBacktestResult(strategy_id=strategy_id, backtest_result=result, metrics=metrics)
