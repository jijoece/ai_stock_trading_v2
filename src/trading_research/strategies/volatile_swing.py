"""volatile_swing deterministic candidate scanner (docs/volatile-swing-plan.md Step 2).

Unvalidated research strategy: long-only, daily bars, two pre-registered setups.

* Setup A (4.2): RSI(2) below `setup_a_rsi2_entry`, OR the close below the lower 20-session Bollinger
  band (2 population standard deviations). Signal exit: close above the `setup_a_exit_sma_days` SMA.
* Setup B (4.3): the prior 20 sessions' high/low form a steady range (neither extreme changed over the
  last 5 sessions, width <= 3 x ATR(14); both fixed, not tuned). Entry when the close lies inside the
  range, in its bottom `setup_b_range_entry_fraction`. Signal exit: close at or above the midpoint or
  the top. The exit level is frozen at the signal and carried as `exit_level`.

When both setups are enabled and both fire, setup A wins (a fixed, documented rule). Each tuning-grid
configuration enables a single setup via `enabled_setups`.

The signal carries the setup id and signal-exit rule as stable reason codes (`setup:A`,
`signal_exit:close_above_sma_5`, `signal_exit:range_midpoint`, ...) plus numeric factors, for the Step 3
engine option. The scanner is evaluated "as of" `context.now`: only the leading run of bars whose
`available_at` is not after `now` is visible, so appending later bars never changes a signal. Indicators
read a bounded trailing window (the same Wilder ATR convention as the universe screen).

Guards: the symbol must be in the T1 universe for the signal session; a symbol already held is
skipped; an earnings date inside the holding window, or no earnings coverage for the window (the symbol
has no rows, or the window is not bracketed by two recorded reports at most `MAX_REPORT_GAP_DAYS` apart),
blocks the entry. Sizing, slot capping and slot ordering are pure helpers. No broker, model or network import lives
here, and nothing registers this strategy with the selector or paper bridge.
"""
from __future__ import annotations

import math
from collections.abc import Collection, Iterable, Mapping, Sequence
from datetime import date, datetime, timezone
from decimal import Decimal
from statistics import pstdev

from ..analysis.indicators import IndicatorError, OHLCBar, average_true_range
from ..backtesting.configuration import BacktestConfiguration
from ..backtesting.models import HistoricalBar
from ..backtesting.volatile_universe import ATR_WINDOW_BARS, UniverseSessionResult
from ..evaluation.market_calendar import add_trading_days
from ..hashing import hash_config
from .config import VolatileSwingConfig
from .contracts import StrategyContext, StrategyMarketData, StrategySignal, StrategyStatus
from .earnings_surprise import EarningsSurprise
from .factors import rsi_wilder
from .safety_gates import classify_safety_status

STRATEGY_ID = "volatile_swing"
STRATEGY_VERSION = "1.0.0"

RSI_PERIOD = 2
BOLLINGER_SESSIONS = 20
BOLLINGER_STDEVS = 2.0
RANGE_SESSIONS = 20
RANGE_STEADY_SESSIONS = 5
RANGE_MAX_ATR_MULTIPLE = Decimal("3")
_PRICE_QUANTUM = Decimal("0.0001")
# Longest calendar gap between two consecutive recorded reports that still counts as continuous quarterly
# coverage (fixed, not tuned). Quarterly reports land ~91 days apart (the committed CSV's largest gap is
# 119 days); a missed quarter (~180 days) exceeds it and leaves the windows inside uncovered.
MAX_REPORT_GAP_DAYS = 130

REASON_SETUP_A = "setup:A"
REASON_SETUP_B = "setup:B"
REASON_NOT_IN_UNIVERSE = "not_in_volatile_universe"
REASON_UNIVERSE_MISSING = "universe_session_missing"
REASON_HELD = "already_held"
REASON_DISABLED = "strategy_disabled"
REASON_EARNINGS_WINDOW = "earnings_in_holding_window"
REASON_EARNINGS_UNCOVERED = "earnings_not_covered"

_SETUP_ORDER = {"A": 0, "B": 1}
_ORDER_FACTOR = {"A": "rsi2", "B": "range_position"}


class _SetupResult:
    """One setup's outcome. `triggered` signals carry reason codes and numeric factors."""

    __slots__ = ("setup", "triggered", "reasons", "factors", "strength")

    def __init__(self, setup: str, triggered: bool, reasons: tuple[str, ...],
                 factors: dict[str, float], strength: float = 0.0) -> None:
        self.setup = setup
        self.triggered = triggered
        self.reasons = reasons
        self.factors = factors
        self.strength = strength


def _clip01(value: float) -> float:
    return max(0.0, min(1.0, value))


def derive_configuration_hash(config: VolatileSwingConfig) -> str:
    """The loader's per-section hash when present; otherwise a deterministic hash of the values."""
    if config.configuration_hash:
        return config.configuration_hash
    return hash_config({
        "volatile_swing": {
            "enabled": config.enabled,
            "setup_a_rsi2_entry": str(config.setup_a_rsi2_entry),
            "setup_a_exit_sma_days": config.setup_a_exit_sma_days,
            "setup_b_range_entry_fraction": str(config.setup_b_range_entry_fraction),
            "setup_b_range_exit": config.setup_b_range_exit,
            "atr_period": config.atr_period,
            "atr_stop_multiple": str(config.atr_stop_multiple),
            "maximum_holding_days": config.maximum_holding_days,
            "max_open_positions": config.max_open_positions,
            "risk_fraction": str(config.risk_fraction),
            "max_symbol_equity_fraction": str(config.max_symbol_equity_fraction),
            "slippage_bps": str(config.slippage_bps),
            "stop_slippage_multiplier": str(config.stop_slippage_multiplier),
            "enabled_setups": list(config.enabled_setups),
        }
    })


# ---- earnings guard ---------------------------------------------------------------------------

def earnings_inputs(rows: Iterable[EarningsSurprise]) -> tuple[dict[str, tuple[date, ...]], frozenset[str]]:
    """Scanner inputs from `load_earnings_csv` output: report dates per symbol, and the symbols with rows.

    A symbol with no row in the CSV is not covered and is never assumed clear. Having rows is necessary
    but not sufficient: each holding window must also be bracketed by recorded reports
    (`earnings_window_covered`), so dates outside or between the recorded reports are never read as
    "no earnings"."""
    dates: dict[str, set[date]] = {}
    for row in rows:
        dates.setdefault(row.symbol, set()).add(row.report_date)
    return {symbol: tuple(sorted(found)) for symbol, found in dates.items()}, frozenset(dates)


def _holding_window_end(session: date, maximum_holding_days: int) -> date:
    return add_trading_days(session, maximum_holding_days + 1)


def earnings_window_covered(session: date, earnings_dates: Iterable[date], maximum_holding_days: int) -> bool:
    """True only when the recorded reports demonstrably cover the holding window.

    The window (see `earnings_blocks_entry`) must lie strictly between two consecutive recorded reports
    no more than `MAX_REPORT_GAP_DAYS` calendar days apart. A window before the first recorded report,
    after the last one, or inside a longer gap (a missing quarter) is not covered: the CSV says nothing
    about whether a report fell there. A window containing a recorded report is handled by
    `earnings_blocks_entry`, which blocks it.

    Point in time: the bracketing report after the window is at most `MAX_REPORT_GAP_DAYS` after the
    last report before the decision, so a filing far in the future never establishes coverage. The
    dates are actual (filed) report dates standing in for the scheduled calendar a live process
    reads, so historical results carry that approximation."""
    end = _holding_window_end(session, maximum_holding_days)
    recorded = sorted(set(earnings_dates))
    before = [day for day in recorded if day < session]
    after = [day for day in recorded if day > end]
    if not before or not after:
        return False
    previous, following = before[-1], after[0]
    if any(previous < day < following for day in recorded):
        return False  # a recorded report inside the window: not "clear", whatever the gap
    return (following - previous).days <= MAX_REPORT_GAP_DAYS


def earnings_blocks_entry(session: date, earnings_dates: Iterable[date], maximum_holding_days: int) -> bool:
    """True when an earnings date falls inside the holding window.

    The window runs from the signal session itself (a report after that close lands on the entry day)
    to `maximum_holding_days + 1` trading sessions later, inclusive (the session whose open can be the
    time-stop exit, so a report after the last held close is also caught)."""
    end = _holding_window_end(session, maximum_holding_days)
    return any(session <= day <= end for day in earnings_dates)


def earnings_window_evidence(session: date, earnings_dates: Iterable[date], maximum_holding_days: int) -> dict:
    """The recorded report dates the earnings guard reads for one signal session, as ISO text: the last
    report before the session, every report inside the holding window, and the first one after it.
    A report outside those three cannot change the guard's verdict, so a record that binds this (and
    nothing wider) conflicts when the guard's inputs are revised but not when a later quarter is appended."""
    end = _holding_window_end(session, maximum_holding_days)
    recorded = sorted(set(earnings_dates))
    before = [day for day in recorded if day < session]
    after = [day for day in recorded if day > end]
    return {
        "previous": before[-1].isoformat() if before else None,
        "inside": [day.isoformat() for day in recorded if session <= day <= end],
        "following": after[0].isoformat() if after else None,
    }


# ---- sizing and slots (pure)------------------------------------------------------------------

def position_size(
    equity: Decimal, limit: Decimal, stop: Decimal, *,
    risk_fraction: Decimal = Decimal("0.0075"), max_symbol_equity_fraction: Decimal = Decimal("0.10"),
) -> int:
    """Shares = floor(risk_fraction x equity / (limit - stop)), capped so the position is at most
    `max_symbol_equity_fraction` of equity. Returns 0 (skip) when fewer than one share fits."""
    if equity <= 0 or limit <= 0 or stop <= 0:
        raise ValueError("equity, limit and stop must be positive")
    if stop >= limit:
        raise ValueError("stop must be below the entry limit")
    by_risk = math.floor(risk_fraction * equity / (limit - stop))
    by_cap = math.floor(max_symbol_equity_fraction * equity / limit)
    return max(0, min(by_risk, by_cap))


def cap_open_slots(open_positions: int, max_open_positions: int) -> int:
    """Entries still allowed given the positions already open."""
    if open_positions < 0:
        raise ValueError("open_positions must not be negative")
    return max(0, max_open_positions - open_positions)


def _setup_of(signal: StrategySignal) -> str:
    for code in signal.reason_codes:
        if code.startswith("setup:") and code[6:] in _SETUP_ORDER:
            return code[6:]
    raise ValueError(f"signal for {signal.symbol} carries no setup reason code")


def order_candidates(signals: Iterable[StrategySignal], open_slots: int) -> tuple[StrategySignal, ...]:
    """The ELIGIBLE signals to take, in order, limited to `open_slots`.

    Setup A first (lowest RSI(2) first), then setup B (closest to the range bottom first); ties by
    symbol. Independent of the input order."""
    if open_slots < 0:
        raise ValueError("open_slots must not be negative")
    eligible = [s for s in signals if s.status is StrategyStatus.ELIGIBLE]

    def key(signal: StrategySignal) -> tuple[int, float, str]:
        setup = _setup_of(signal)
        return _SETUP_ORDER[setup], signal.factor_values[_ORDER_FACTOR[setup]], signal.symbol

    return tuple(sorted(eligible, key=key)[:open_slots])


# ---- the scanner ------------------------------------------------------------------------------

class VolatileSwingStrategy:
    strategy_id = STRATEGY_ID
    strategy_version = STRATEGY_VERSION

    def __init__(
        self,
        config: VolatileSwingConfig,
        *,
        universe: Mapping[date, UniverseSessionResult],
        earnings: Mapping[str, tuple[date, ...]],
        earnings_covered: Collection[str],
    ) -> None:
        self._config = config
        self._universe = universe
        self._earnings = earnings
        self._earnings_covered = frozenset(earnings_covered)
        self._hash = derive_configuration_hash(config)
        self._window_bars = max(
            ATR_WINDOW_BARS, 4 * config.atr_period, RANGE_SESSIONS + RANGE_STEADY_SESSIONS + 1,
            config.setup_a_exit_sma_days + 1,
        )

    def evaluate(
        self,
        symbol: str,
        market_data: StrategyMarketData,
        context: StrategyContext,
    ) -> StrategySignal:
        cfg = self._config
        if not cfg.enabled:
            return self._signal(symbol, context.now, StrategyStatus.NOT_ELIGIBLE, 0.0, (REASON_DISABLED,), {})

        visible: list[HistoricalBar] = []
        for bar in market_data.bars:
            if bar.available_at > context.now:
                break  # not yet knowable at `now`; this and every later bar is ignored
            visible.append(bar)

        safety = classify_safety_status(context.screening_result, tuple(visible), self._window_bars)
        if safety is not None:
            status, reasons = safety
            return self._signal(symbol, context.now, status, 0.0, reasons, {})

        window = tuple(visible[-self._window_bars:])
        data_as_of = max(bar.available_at for bar in window)
        session = window[-1].session_date

        screened = self._universe.get(session)
        if screened is None:
            return self._signal(symbol, context.now, StrategyStatus.INCOMPLETE, 0.0,
                                (REASON_UNIVERSE_MISSING,), {}, data_as_of=data_as_of)
        if symbol not in screened.eligible:
            return self._signal(symbol, context.now, StrategyStatus.NOT_ELIGIBLE, 0.0,
                                (REASON_NOT_IN_UNIVERSE,), {}, data_as_of=data_as_of)

        portfolio = context.portfolio
        if portfolio is not None and (portfolio.shares_held(symbol) or 0) > 0:
            return self._signal(symbol, context.now, StrategyStatus.NOT_ELIGIBLE, 0.0,
                                (REASON_HELD,), {}, data_as_of=data_as_of)

        try:
            atr = average_true_range(
                [OHLCBar(session_date=b.session_date, high=b.high, low=b.low, close=b.close) for b in window],
                period=cfg.atr_period,
            )
        except IndicatorError:
            atr = None
        if atr is None or atr <= 0:
            return self._signal(symbol, context.now, StrategyStatus.INCOMPLETE, 0.0,
                                ("insufficient_factor_history",), {}, data_as_of=data_as_of)

        results: list[_SetupResult] = []
        for setup in ("A", "B"):
            if setup not in cfg.enabled_setups:
                continue
            result = self._setup_a(window) if setup == "A" else self._setup_b(window, atr)
            results.append(result)
            if result.triggered:
                break
        winner = results[-1]
        close = window[-1].close
        factors = {"atr": float(atr), "close": float(close), **winner.factors}
        if not winner.triggered:
            reasons = tuple(code for result in results for code in result.reasons)
            return self._signal(symbol, context.now, StrategyStatus.NOT_ELIGIBLE, 0.0, reasons, factors,
                                data_as_of=data_as_of)

        if symbol not in self._earnings_covered:
            return self._signal(symbol, context.now, StrategyStatus.NOT_ELIGIBLE, 0.0,
                                (f"setup:{winner.setup}", REASON_EARNINGS_UNCOVERED), factors, data_as_of=data_as_of)
        reported = self._earnings.get(symbol, ())
        if earnings_blocks_entry(session, reported, cfg.maximum_holding_days):
            return self._signal(symbol, context.now, StrategyStatus.NOT_ELIGIBLE, 0.0,
                                (f"setup:{winner.setup}", REASON_EARNINGS_WINDOW), factors, data_as_of=data_as_of)
        if not earnings_window_covered(session, reported, cfg.maximum_holding_days):
            return self._signal(symbol, context.now, StrategyStatus.NOT_ELIGIBLE, 0.0,
                                (f"setup:{winner.setup}", REASON_EARNINGS_UNCOVERED), factors, data_as_of=data_as_of)

        entry = close.quantize(_PRICE_QUANTUM)
        stop = (close - cfg.atr_stop_multiple * atr).quantize(_PRICE_QUANTUM)
        if stop <= 0:
            return self._signal(symbol, context.now, StrategyStatus.NOT_ELIGIBLE, 0.0,
                                (f"setup:{winner.setup}", "stop_not_positive"), factors, data_as_of=data_as_of)
        return self._signal(
            symbol, context.now, StrategyStatus.ELIGIBLE, winner.strength, winner.reasons, factors,
            entry_reference=entry, limit_reference=entry, invalidation_price=stop, initial_stop_reference=stop,
            target_reference=None, expected_holding_period=cfg.maximum_holding_days, data_as_of=data_as_of,
        )

    # -- setups --

    def _setup_a(self, window: tuple[HistoricalBar, ...]) -> _SetupResult:
        cfg = self._config
        closes = [float(b.close) for b in window]
        close = closes[-1]
        rsi2 = rsi_wilder(closes, RSI_PERIOD)
        recent = closes[-BOLLINGER_SESSIONS:]
        mean = sum(recent) / len(recent)
        lower = mean - BOLLINGER_STDEVS * pstdev(recent)
        factors: dict[str, float] = {
            "bollinger_lower": lower, "exit_sma_days": float(cfg.setup_a_exit_sma_days),
        }
        if rsi2 is None:
            return _SetupResult("A", False, ("insufficient_factor_history",), factors)
        factors["rsi2"] = rsi2
        threshold = float(cfg.setup_a_rsi2_entry)
        rsi_hit = rsi2 < threshold
        band_hit = close < lower
        if not (rsi_hit or band_hit):
            return _SetupResult("A", False, ("setup_a_rsi2_not_oversold", "setup_a_above_lower_band"), factors)
        reasons = [REASON_SETUP_A]
        if rsi_hit:
            reasons.append("entry:rsi2_below_threshold")
        if band_hit:
            reasons.append("entry:below_lower_band")
        reasons.append(f"signal_exit:close_above_sma_{cfg.setup_a_exit_sma_days}")
        strength = max(_clip01((threshold - rsi2) / threshold) if rsi_hit else 0.0, 0.5 if band_hit else 0.0)
        return _SetupResult("A", True, tuple(reasons), factors, round(strength, 4))

    def _setup_b(self, window: tuple[HistoricalBar, ...], atr: Decimal) -> _SetupResult:
        cfg = self._config
        if len(window) < RANGE_SESSIONS + RANGE_STEADY_SESSIONS + 1:
            return _SetupResult("B", False, ("insufficient_factor_history",), {})

        def extremes(back: int) -> tuple[Decimal, Decimal]:
            # the 20 sessions ending `back` sessions before the signal session (back=1: the prior 20)
            end = len(window) - back
            sessions = window[end - RANGE_SESSIONS:end]
            return max(b.high for b in sessions), min(b.low for b in sessions)

        high, low = extremes(1)
        factors = {"range_high": float(high), "range_low": float(low)}
        reasons: list[str] = []
        if any(extremes(1 + k) != (high, low) for k in range(1, RANGE_STEADY_SESSIONS + 1)):
            reasons.append("setup_b_range_not_steady")
        width = high - low
        if width <= 0 or width > RANGE_MAX_ATR_MULTIPLE * atr:
            reasons.append("setup_b_range_too_wide")
        if reasons:
            return _SetupResult("B", False, tuple(reasons), factors)

        close = window[-1].close
        position = (close - low) / width
        factors["range_position"] = float(position)
        if position < 0:
            return _SetupResult("B", False, ("setup_b_close_below_range",), factors)
        fraction = cfg.setup_b_range_entry_fraction
        if position > fraction:
            return _SetupResult("B", False, ("setup_b_not_near_range_bottom",), factors)
        exit_level = (high + low) / 2 if cfg.setup_b_range_exit == "midpoint" else high
        factors["exit_level"] = float(exit_level)
        strength = round(_clip01(float(1 - position / fraction)), 4)
        return _SetupResult(
            "B", True,
            (REASON_SETUP_B, "entry:range_bottom_fraction", f"signal_exit:range_{cfg.setup_b_range_exit}"),
            factors, strength,
        )

    # -- construction --

    def _signal(
        self,
        symbol: str,
        now: datetime,
        status: StrategyStatus,
        signal_strength: float,
        reasons: Sequence[str],
        factor_values: dict[str, float],
        entry_reference: Decimal | None = None,
        limit_reference: Decimal | None = None,
        invalidation_price: Decimal | None = None,
        initial_stop_reference: Decimal | None = None,
        target_reference: Decimal | None = None,
        expected_holding_period: int | None = None,
        data_as_of: datetime | None = None,
    ) -> StrategySignal:
        data_quality = (
            "complete" if status in (StrategyStatus.ELIGIBLE, StrategyStatus.NOT_ELIGIBLE)
            else status.value.lower()
        )
        return StrategySignal(
            strategy_id=self.strategy_id,
            strategy_version=self.strategy_version,
            symbol=symbol,
            signal_timestamp=now if now.tzinfo else now.replace(tzinfo=timezone.utc),
            data_as_of=data_as_of,
            status=status,
            signal_strength=signal_strength,
            entry_reference=entry_reference,
            limit_reference=limit_reference,
            invalidation_price=invalidation_price,
            initial_stop_reference=initial_stop_reference,
            target_reference=target_reference,
            expected_holding_period=expected_holding_period,
            reason_codes=tuple(reasons),
            factor_values=factor_values,
            data_quality=data_quality,
            configuration_hash=self._hash,
        )


# ---- backtest configuration builder -----------------------------------------------------------

def volatile_swing_backtest_configuration(
    config: VolatileSwingConfig, *, start_date: date, end_date: date, symbols: tuple[str, ...],
    initial_cash: Decimal, benchmark_symbol: str | None = None,
) -> BacktestConfiguration:
    """Engine configuration for a `volatile_swing` run (plan 4.5-4.7).

    The strategy's own costs and limits live here and nowhere else: base slippage `slippage_bps` per
    side, `stop_slippage_multiplier` times that on STOP and STOP_GAP exits, a fixed ATR stop with no
    trailing ratchet and no target, the position-count and per-symbol caps, and the holding limit. The
    engine's defaults for every other strategy are untouched."""
    return BacktestConfiguration(
        start_date=start_date, end_date=end_date, symbols=symbols, initial_cash=initial_cash,
        atr_period=config.atr_period, initial_stop_multiple=config.atr_stop_multiple,
        risk_fraction=config.risk_fraction, slippage_bps=config.slippage_bps,
        maximum_holding_market_days=config.maximum_holding_days, benchmark_symbol=benchmark_symbol,
        trailing_stop=False, use_target=False, max_open_positions=config.max_open_positions,
        max_symbol_equity_fraction=config.max_symbol_equity_fraction,
        stop_slippage_multiplier=config.stop_slippage_multiplier,
    )
