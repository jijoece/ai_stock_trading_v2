"""Typed records for deterministic daily-bar control backtests."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, time
from decimal import Decimal
from typing import Literal
from zoneinfo import ZoneInfo


class BacktestError(ValueError):
    pass


@dataclass(frozen=True)
class HistoricalBar:
    symbol: str
    session_date: date
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal
    volume: int
    available_at: datetime
    point_in_time_safe: bool = True
    source_id: str = "fixture"

    def __post_init__(self) -> None:
        if self.available_at.tzinfo is None:
            raise BacktestError("bar available_at must be timezone-aware")
        if not self.point_in_time_safe:
            raise BacktestError("historical bar must be point-in-time safe")
        if min(self.open, self.high, self.low, self.close) <= 0 or self.high < self.low:
            raise BacktestError("bar OHLC values are invalid")
        if not (self.low <= self.open <= self.high and self.low <= self.close <= self.high):
            raise BacktestError("open and close must lie within the daily range")


_INTRADAY_SESSIONS = ("pre", "regular", "post")
_NY = ZoneInfo("America/New_York")
_EARLIEST_POST_START = time(13, 0)  # earliest scheduled (early) close


@dataclass(frozen=True)
class IntradayBar:
    """One session-tagged intraday bar. `start`/`end` are tz-aware; `available_at`
    equals `end` (a bar is knowable only once it has closed). Bars flagged
    `is_closing_print` carry closing-auction volume and are never tradable
    post-market liquidity."""

    symbol: str
    start: datetime
    end: datetime
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal
    volume: int
    session: Literal["pre", "regular", "post"]
    available_at: datetime
    source_id: str = "fixture"
    is_closing_print: bool = False

    def __post_init__(self) -> None:
        for name in ("start", "end", "available_at"):
            if getattr(self, name).tzinfo is None:
                raise BacktestError(f"intraday bar {name} must be timezone-aware")
        if self.end <= self.start:
            raise BacktestError("intraday bar end must be after start")
        if self.available_at != self.end:
            raise BacktestError("intraday bar available_at must equal end")
        if not all(v.is_finite() for v in (self.open, self.high, self.low, self.close)):
            raise BacktestError("intraday bar OHLC values must be finite")
        if min(self.open, self.high, self.low, self.close) <= 0 or self.high < self.low:
            raise BacktestError("intraday bar OHLC values are invalid")
        if not (self.low <= self.open <= self.high and self.low <= self.close <= self.high):
            raise BacktestError("intraday bar open and close must lie within its range")
        if self.volume < 0:
            raise BacktestError("intraday bar volume must not be negative")
        if self.session not in _INTRADAY_SESSIONS:
            raise BacktestError(f"unknown intraday session {self.session!r}")
        local = self.start.astimezone(_NY).time()
        if not (time(4, 0) <= local < time(20, 0)):
            raise BacktestError("intraday bar start must lie within 04:00-20:00 ET")
        if self.session == "pre" and local >= time(9, 30):
            raise BacktestError("pre-market bar must start before 09:30 ET")
        if self.session == "regular" and not (time(9, 30) <= local < time(16, 0)):
            raise BacktestError("regular-session bar must start in [09:30, 16:00) ET")
        if self.session == "post" and local < _EARLIEST_POST_START:
            raise BacktestError("post-market bar must start at or after the earliest early close")
        if self.is_closing_print and self.session != "post":
            raise BacktestError("only a post-market bar can be a closing print")


SIGNAL_EXIT_FLAGGED_SESSION = "flagged_session"
SIGNAL_EXIT_KINDS = ("close_above_sma", "close_at_or_above_level", SIGNAL_EXIT_FLAGGED_SESSION)


@dataclass(frozen=True)
class SignalExitRule:
    """A close-based exit condition, evaluated after each session's close while the position is open.

    When it is true the engine sells at the NEXT session's open with reason `SIGNAL_EXIT` (the stop and
    time exits keep their own precedence). `close_above_sma` is true when the close is strictly above the
    simple average of the last `sma_days` closes (including that close); `close_at_or_above_level` is true
    when the close is at or above `level`. Both use only bars up to and including the evaluated session.

    `flagged_session` is for conditions that need more than the symbol's own bars (a peer-relative
    return): the caller computes, per symbol, the sessions on whose close the condition holds and passes
    them to `run_backtest(signal_exit_flags=...)`. Only the engine can evaluate it.
    """

    kind: Literal["close_above_sma", "close_at_or_above_level", "flagged_session"]
    sma_days: int | None = None
    level: Decimal | None = None

    def __post_init__(self) -> None:
        if self.kind == "close_above_sma":
            if self.sma_days is None or self.sma_days <= 0 or self.level is not None:
                raise BacktestError("close_above_sma signal exit needs a positive sma_days and no level")
        elif self.kind == "close_at_or_above_level":
            if self.level is None or self.level <= 0 or self.sma_days is not None:
                raise BacktestError("close_at_or_above_level signal exit needs a positive level and no sma_days")
        elif self.kind == SIGNAL_EXIT_FLAGGED_SESSION:
            if self.sma_days is not None or self.level is not None:
                raise BacktestError("flagged_session signal exit takes no sma_days and no level")
        else:
            raise BacktestError(f"unknown signal exit kind {self.kind!r}; expected one of {SIGNAL_EXIT_KINDS}")


def signal_exit_holds(rule: SignalExitRule, bars, index: int) -> bool:
    """Whether `rule` is true on the close of `bars[index]`, reading only that bar and the ones before it.

    `bars` is one symbol's series in session order; only `.close` is read. The backtest engine and the paper
    lifecycle both call this, so a close-based exit means the same thing in each."""
    close = bars[index].close
    if rule.kind == "close_at_or_above_level":
        assert rule.level is not None
        return close >= rule.level
    if rule.kind == SIGNAL_EXIT_FLAGGED_SESSION:
        raise BacktestError("a flagged_session signal exit needs the run's exit flags; bars alone cannot decide it")
    assert rule.sma_days is not None
    if index + 1 < rule.sma_days:
        return False
    window = bars[index + 1 - rule.sma_days:index + 1]
    return close > sum((item.close for item in window), Decimal("0")) / Decimal(rule.sma_days)


@dataclass(frozen=True)
class EntrySignal:
    signal_id: str
    symbol: str
    generated_after_session: date
    limit_price: Decimal
    quantity_hint: Decimal
    initial_stop_reference: Decimal | None = None
    target_reference: Decimal | None = None
    maximum_holding_sessions: int | None = None
    strategy_signal_id: str | None = None
    # Opt-in close-based exit (volatile_swing). None => legacy behaviour, and the signal-set hash is unchanged.
    signal_exit: SignalExitRule | None = None
    # Opt-in strategy rank among signals generated after the same session (lower fills first, volatile_swing).
    # None => legacy signal-id order, and the signal-set hash is unchanged.
    entry_priority: int | None = None
    # Opt-in per-signal entry order ("limit_at_signal_close" | "next_open"), for a book that combines
    # candidates frozen under different conventions (volatile-swing v2). None => the configuration's
    # `entry_order`, and the signal-set hash is unchanged.
    entry_order: str | None = None

    def __post_init__(self) -> None:
        # The values of `configuration.ENTRY_ORDERS` (which imports this module).
        if self.entry_order not in (None, "limit_at_signal_close", "next_open"):
            raise BacktestError("entry signal entry_order must be limit_at_signal_close or next_open")
        if self.entry_priority is not None and (
            isinstance(self.entry_priority, bool) or not isinstance(self.entry_priority, int) or self.entry_priority < 0
        ):
            raise BacktestError("entry signal entry_priority must be a non-negative integer")
        if self.limit_price <= 0 or self.quantity_hint <= 0:
            raise BacktestError("entry signal price and quantity must be positive")
        if self.quantity_hint != self.quantity_hint.to_integral_value():
            raise BacktestError("backtests support whole-share signals only")
        if self.initial_stop_reference is not None and self.initial_stop_reference <= 0:
            raise BacktestError("entry signal initial_stop_reference must be positive")
        if self.target_reference is not None and self.target_reference <= 0:
            raise BacktestError("entry signal target_reference must be positive")
        if self.maximum_holding_sessions is not None and self.maximum_holding_sessions <= 0:
            raise BacktestError("entry signal maximum_holding_sessions must be positive")


@dataclass(frozen=True)
class BacktestFill:
    fill_id: str
    order_id: str
    symbol: str
    side: str
    quantity: Decimal
    fill_price: Decimal
    fees: Decimal
    slippage: Decimal
    market_date: date
    exit_reason: str | None = None
    # Monotonic engine execution order. None is reserved for legacy rows;
    # metric reconstruction then preserves the supplied tuple order.
    fill_sequence: int | None = None
    # Opening fill identity carried through every exit of the same lot.
    position_id: str | None = None

    def __post_init__(self) -> None:
        if self.fill_sequence is not None and self.fill_sequence < 1:
            raise BacktestError("fill_sequence must be positive when present")


@dataclass(frozen=True)
class BacktestDailyState:
    market_date: date
    cash: Decimal
    equity: Decimal
    realized_pnl: Decimal
    unrealized_pnl: Decimal
    drawdown_fraction: Decimal


@dataclass(frozen=True)
class BacktestResult:
    backtest_run_id: str
    configuration_hash: str
    daily_states: tuple[BacktestDailyState, ...]
    fills: tuple[BacktestFill, ...]
    rejected_entries: tuple[dict, ...]
    metrics: dict
    unresolved_evaluations: tuple[str, ...]
    # Sessions whose opening drawdown was at or beyond the limit, whether or not a signal arrived to be
    # rejected. Not persisted: it is derived from the same bars and configuration as the daily states.
    drawdown_breach_sessions: tuple[date, ...] = ()
    # Set only under `drawdown_latch`: the session from which every later entry was blocked. It also appears
    # in `metrics` as `drawdown_latched_session` (ISO date), and only when set.
    drawdown_latched_session: date | None = None
