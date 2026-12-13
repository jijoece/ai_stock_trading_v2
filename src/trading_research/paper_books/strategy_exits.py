"""Backtest-matching exits for a position opened by a research strategy with its own paper book
(docs/volatile-swing-plan.md D9, Step 6A.4).

Pure functions over completed daily bars supplied by the caller: no network, wall-clock, broker or model.
`replay_strategy_exit` walks the sessions since the entry in the backtest engine's order. On every session after
the entry session:

1. open at or below the signal's stop: sell at the open (`STOP_GAP`), stop slippage;
2. low at or below the stop: sell at the stop (`HARD_OR_TRAILING_STOP`), stop slippage;
3. the signal exit was true on an earlier close: sell at the open (`SIGNAL_EXIT`), base slippage;
4. held the maximum number of sessions: sell at the open (`MAXIMUM_HOLDING_PERIOD`), base slippage.

A session that ends with the position still held, the entry session included, has its close tested against the
signal exit rule. The stop never moves and there is no target.

The replay is stateless, so a session the operator skipped is still judged on its own bar, and the first session
that would have exited decides the reason and price.
"""
from __future__ import annotations

from collections.abc import Collection, Sequence
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal

from ..backtesting.models import SignalExitRule, signal_exit_holds
from ..evaluation.market_calendar import is_trading_day
from .execution import DEFAULT_SLIPPAGE_BPS

# The backtest engine's own exit reason codes.
REASON_STOP_GAP = "STOP_GAP"
REASON_STOP = "HARD_OR_TRAILING_STOP"
REASON_SIGNAL_EXIT = "SIGNAL_EXIT"
REASON_MAXIMUM_HOLDING = "MAXIMUM_HOLDING_PERIOD"
STOP_REASONS = (REASON_STOP_GAP, REASON_STOP)


@dataclass(frozen=True)
class StrategyExitCosts:
    """Per-side slippage on an exit fill; stop exits pay the multiplier (plan D21)."""

    slippage_bps: Decimal = DEFAULT_SLIPPAGE_BPS
    stop_slippage_multiplier: Decimal = Decimal("2")

    def fill_price(self, price: Decimal, *, stop: bool = False) -> Decimal:
        bps = self.slippage_bps * self.stop_slippage_multiplier if stop else self.slippage_bps
        return price * (Decimal("1") - bps / Decimal("10000"))


@dataclass(frozen=True)
class StrategyExit:
    reason: str
    session: date
    reference_price: Decimal  # the open or the stop, before slippage
    fill_price: Decimal


@dataclass(frozen=True)
class StrategyExitReplay:
    exit: StrategyExit | None
    # True when the position is still held and its signal exit sells at the next session's open.
    signal_exit_pending: bool = False
    # True when the position is still held and has been held the maximum number of sessions: the time stop sells
    # it at the next session's open (unless that session reaches the stop first or a signal exit is pending).
    time_stop_due: bool = False


def replay_strategy_exit(
    *, bars: Sequence, entry_session: date, as_of_session: date, stop: Decimal, maximum_holding_sessions: int,
    rule: SignalExitRule | None, costs: StrategyExitCosts, recorded_signal_sessions: Collection[date] = (),
) -> StrategyExitReplay:
    """`bars` is one symbol's completed daily bars in session order, with `session_date`, `open`, `low` and
    `close`; nothing dated after `as_of_session` is read. `recorded_signal_sessions` are closes on which a
    signal exit was already recorded, which stays decided even if a later snapshot revises that close."""
    visible = tuple(bar for bar in bars if bar.session_date <= as_of_session)
    index_of = {bar.session_date: index for index, bar in enumerate(visible)}
    pending = False
    held = 0
    session = entry_session
    while session <= as_of_session:
        index = index_of.get(session)
        if index is not None and session > entry_session:
            bar = visible[index]
            reason, price = None, None
            if bar.open <= stop:
                reason, price = REASON_STOP_GAP, bar.open
            elif bar.low <= stop:
                reason, price = REASON_STOP, stop
            elif pending:
                reason, price = REASON_SIGNAL_EXIT, bar.open
            elif held >= maximum_holding_sessions:
                reason, price = REASON_MAXIMUM_HOLDING, bar.open
            if reason is not None:
                assert price is not None
                return StrategyExitReplay(StrategyExit(
                    reason=reason, session=session, reference_price=price,
                    fill_price=costs.fill_price(price, stop=reason in STOP_REASONS),
                ))
        if session in recorded_signal_sessions or (
            index is not None and rule is not None and signal_exit_holds(rule, visible, index)
        ):
            pending = True
        session += timedelta(days=1)
        while not is_trading_day(session):
            session += timedelta(days=1)
        held += 1
    return StrategyExitReplay(None, signal_exit_pending=pending, time_stop_due=held >= maximum_holding_sessions)
