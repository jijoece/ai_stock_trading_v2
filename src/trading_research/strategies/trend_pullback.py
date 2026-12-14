"""trend_pullback deterministic candidate scanner (docs/volatile-swing-v2-research-plan.md section 4, C1).

Unvalidated research strategy: long-only, daily bars, one fixed version.

* Entry: Wilder RSI(2) below `rsi2_entry`, AND the close above SMA(`trend_sma_days`), AND
  SMA(`fast_sma_days`) above SMA(`trend_sma_days`). No Bollinger branch and no market filter.
* Exit: after a close above SMA(`exit_sma_days`), sell at the next open, even below entry. A fixed
  ATR stop, no trailing stop, no target, and a time stop.
* Slots: lowest RSI(2) first, ties by symbol.

The universe is passed in: `trend_pullback_universe` builds it for the config's `atr_screen` (the
`top20` ATR screen, or the same D7 liquidity rules without the ATR rank). The earnings guard is
volatile_swing's, with the same reason codes. Like that scanner, this one is evaluated "as of"
`context.now`, so appending later bars never changes a signal. No broker, model or network import lives
here, and nothing registers this strategy with the selector or paper bridge.
"""
from __future__ import annotations

from bisect import bisect_right
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timezone
from decimal import Decimal

from ..analysis.indicators import IndicatorError, OHLCBar, average_true_range
from ..backtesting.configuration import BacktestConfiguration
from ..backtesting.models import HistoricalBar
from ..backtesting.volatile_universe import (
    ATR_WINDOW_BARS,
    AssetMeta,
    UniverseSessionResult,
    screen_universe,
)
from .config import TrendPullbackConfig, VolatileSwingConfig
from .contracts import StrategyContext, StrategyMarketData, StrategySignal, StrategyStatus
from .factors import rsi_wilder
from .safety_gates import classify_safety_status
from .volatile_swing import (
    REASON_DISABLED,
    REASON_EARNINGS_UNCOVERED,
    REASON_EARNINGS_WINDOW,
    REASON_HELD,
    REASON_NOT_IN_UNIVERSE,
    REASON_UNIVERSE_MISSING,
    earnings_blocks_entry,
    earnings_window_covered,
)

STRATEGY_ID = "trend_pullback"
STRATEGY_VERSION = "1.0.0"

RSI_PERIOD = 2
TOP_ATR_FRACTION = Decimal("0.20")
MAX_DRAWDOWN_FRACTION = Decimal("0.10")  # v2 plan section 4; the engine's own default is 0.15
_PRICE_QUANTUM = Decimal("0.0001")

REASON_SETUP = "setup:trend_pullback"
REASON_RSI = "trend_pullback_rsi2_not_oversold"
REASON_BELOW_TREND = "trend_pullback_close_not_above_trend_sma"
REASON_FAST_SMA = "trend_pullback_fast_sma_not_above_trend_sma"

__all__ = [
    "STRATEGY_ID", "STRATEGY_VERSION", "TrendPullbackConfig", "TrendPullbackStrategy",
    "order_candidates", "rank_signals", "trend_pullback_backtest_configuration",
    "trend_pullback_control_config", "trend_pullback_universe", "trend_qualified_predicate",
]


def _window_bars(config: TrendPullbackConfig) -> int:
    return max(config.trend_sma_days, config.fast_sma_days, config.exit_sma_days + 1,
               ATR_WINDOW_BARS, 4 * config.atr_period)


@dataclass(frozen=True)
class _Trend:
    close: Decimal
    trend_sma: Decimal
    fast_sma: Decimal

    def failures(self) -> tuple[str, ...]:
        """The trend filters that do not hold (empty = trend-qualified)."""
        reasons: list[str] = []
        if not self.close > self.trend_sma:
            reasons.append(REASON_BELOW_TREND)
        if not self.fast_sma > self.trend_sma:
            reasons.append(REASON_FAST_SMA)
        return tuple(reasons)


def _trend(window: Sequence[HistoricalBar], config: TrendPullbackConfig) -> _Trend:
    """The trend filter inputs. `window` ends on the signal session and holds `trend_sma_days` bars or more.
    The one definition: the scanner and the random-entry control both read it."""
    def sma(days: int) -> Decimal:
        return sum((bar.close for bar in window[-days:]), Decimal("0")) / Decimal(days)

    return _Trend(window[-1].close, sma(config.trend_sma_days), sma(config.fast_sma_days))


# ---- universe and random control --------------------------------------------------------------

def trend_pullback_universe(
    config: TrendPullbackConfig, sessions: Iterable[date],
    bars_by_symbol: Mapping[str, tuple[HistoricalBar, ...]], asset_meta: Mapping[str, AssetMeta], *,
    price_bars_by_symbol: Mapping[str, tuple[HistoricalBar, ...]] | None = None,
    raw_closes: Mapping[str, Mapping[date, Decimal]] | None = None,
) -> dict[date, UniverseSessionResult]:
    """The variant's eligible names per session. `atr_screen="none"` keeps every name that passes the D7
    liquidity rules (a top fraction of 1); `"top20"` keeps the most volatile fifth of them."""
    return screen_universe(
        sessions, bars_by_symbol, asset_meta,
        top_fraction=TOP_ATR_FRACTION if config.atr_screen == "top20" else Decimal("1"),
        price_bars_by_symbol=price_bars_by_symbol, raw_closes=raw_closes,
    )


def trend_qualified_predicate(
    config: TrendPullbackConfig, bars_by_symbol: Mapping[str, Iterable[HistoricalBar]],
) -> Callable[[date, str], bool]:
    """`eligible(session, symbol)` for `random_entry_baseline`: True when the stock-session passes the same
    trend filters as the scanner, on bars dated on or before the session. The screen is the baseline's
    `universe` argument; RSI(2), the entry signal under test, is not applied."""
    ordered: dict[str, tuple[tuple[HistoricalBar, ...], list[date]]] = {}
    for symbol, bars in bars_by_symbol.items():
        rows = tuple(sorted(bars, key=lambda bar: bar.session_date))
        ordered[symbol] = (rows, [bar.session_date for bar in rows])
    size = _window_bars(config)
    cache: dict[tuple[date, str], bool] = {}

    def eligible(session: date, symbol: str) -> bool:
        key = (session, symbol)
        if key not in cache:
            rows, dates = ordered.get(symbol, ((), []))
            count = bisect_right(dates, session)
            cache[key] = (
                count >= size and dates[count - 1] == session
                and not _trend(rows[count - size:count], config).failures()
            )
        return cache[key]

    return eligible


def trend_pullback_control_config(config: TrendPullbackConfig) -> VolatileSwingConfig:
    """The `strategy_config` for this strategy's `random_entry_baseline` (run with `setup="A"`): the same
    ATR stop, SMA exit and time stop. The volatile_swing entry thresholds it also carries are not read."""
    return VolatileSwingConfig(
        enabled=True, setup_a_rsi2_entry=config.rsi2_entry, setup_a_exit_sma_days=config.exit_sma_days,
        setup_b_range_entry_fraction=Decimal("0.20"), setup_b_range_exit="midpoint",
        atr_period=config.atr_period, atr_stop_multiple=config.atr_stop_multiple,
        maximum_holding_days=config.maximum_holding_days, max_open_positions=config.max_open_positions,
        risk_fraction=config.risk_fraction, max_symbol_equity_fraction=config.max_symbol_equity_fraction,
        slippage_bps=config.slippage_bps, stop_slippage_multiplier=config.stop_slippage_multiplier,
        enabled_setups=("A",),
    )


# ---- slots ------------------------------------------------------------------------------------

def order_candidates(signals: Iterable[StrategySignal], open_slots: int) -> tuple[StrategySignal, ...]:
    """The ELIGIBLE signals to take, limited to `open_slots`: lowest RSI(2) first, ties by symbol."""
    if open_slots < 0:
        raise ValueError("open_slots must not be negative")
    eligible = [s for s in signals if s.status is StrategyStatus.ELIGIBLE]
    return tuple(sorted(eligible, key=lambda s: (s.factor_values["rsi2"], s.symbol))[:open_slots])


def rank_signals(signals: Iterable[StrategySignal]) -> tuple[StrategySignal, ...]:
    """Every ELIGIBLE signal grouped by signal session and ranked within it, uncapped: the engine, given
    this order (`preserve_signal_order=True`), fills the free slots."""
    groups: dict[date, list[StrategySignal]] = {}
    for signal in signals:
        if signal.data_as_of is not None:
            groups.setdefault(signal.data_as_of.date(), []).append(signal)
    ranked: list[StrategySignal] = []
    for day in sorted(groups):
        ranked.extend(order_candidates(groups[day], len(groups[day])))
    return tuple(ranked)


# ---- the scanner ------------------------------------------------------------------------------

class TrendPullbackStrategy:
    strategy_id = STRATEGY_ID
    strategy_version = STRATEGY_VERSION

    def __init__(
        self,
        config: TrendPullbackConfig,
        *,
        universe: Mapping[date, UniverseSessionResult],
        earnings: Mapping[str, tuple[date, ...]],
        earnings_covered: Collection[str],
    ) -> None:
        self._config = config
        self._universe = universe
        self._earnings = earnings
        self._earnings_covered = frozenset(earnings_covered)
        self._hash = config.configuration_hash
        self._window_bars = _window_bars(config)

    def evaluate(
        self,
        symbol: str,
        market_data: StrategyMarketData,
        context: StrategyContext,
    ) -> StrategySignal:
        cfg = self._config
        now = context.now

        def reject(reasons: Sequence[str], factors: dict[str, float] | None = None, *,
                   status: StrategyStatus = StrategyStatus.NOT_ELIGIBLE,
                   data_as_of: datetime | None = None) -> StrategySignal:
            return self._signal(symbol, now, status, reasons, factors or {}, data_as_of=data_as_of)

        if not cfg.enabled:
            return reject((REASON_DISABLED,))

        visible: list[HistoricalBar] = []
        for bar in market_data.bars:
            if bar.available_at > now:
                break  # not yet knowable at `now`; this and every later bar is ignored
            visible.append(bar)

        safety = classify_safety_status(context.screening_result, tuple(visible), self._window_bars)
        if safety is not None:
            status, reasons = safety
            return reject(reasons, status=status)

        window = tuple(visible[-self._window_bars:])
        data_as_of = max(bar.available_at for bar in window)
        session = window[-1].session_date

        screened = self._universe.get(session)
        if screened is None:
            return reject((REASON_UNIVERSE_MISSING,), status=StrategyStatus.INCOMPLETE, data_as_of=data_as_of)
        if symbol not in screened.eligible:
            return reject((REASON_NOT_IN_UNIVERSE,), data_as_of=data_as_of)

        portfolio = context.portfolio
        if portfolio is not None and (portfolio.shares_held(symbol) or 0) > 0:
            return reject((REASON_HELD,), data_as_of=data_as_of)

        try:
            atr = average_true_range(
                [OHLCBar(session_date=b.session_date, high=b.high, low=b.low, close=b.close)
                 for b in window[-max(ATR_WINDOW_BARS, 4 * cfg.atr_period):]],
                period=cfg.atr_period,
            )
        except IndicatorError:
            atr = None
        rsi2 = rsi_wilder([float(b.close) for b in window], RSI_PERIOD)
        if atr is None or atr <= 0 or rsi2 is None:
            return reject(("insufficient_factor_history",), status=StrategyStatus.INCOMPLETE,
                          data_as_of=data_as_of)

        trend = _trend(window, cfg)
        close = trend.close
        factors = {
            "atr": float(atr), "close": float(close), "rsi2": rsi2, "trend_sma": float(trend.trend_sma),
            "fast_sma": float(trend.fast_sma), "exit_sma_days": float(cfg.exit_sma_days),
        }
        threshold = float(cfg.rsi2_entry)
        failed = (() if rsi2 < threshold else (REASON_RSI,)) + trend.failures()
        if failed:
            return reject(failed, factors, data_as_of=data_as_of)

        if symbol not in self._earnings_covered:
            return reject((REASON_SETUP, REASON_EARNINGS_UNCOVERED), factors, data_as_of=data_as_of)
        reported = self._earnings.get(symbol, ())
        if earnings_blocks_entry(session, reported, cfg.maximum_holding_days):
            return reject((REASON_SETUP, REASON_EARNINGS_WINDOW), factors, data_as_of=data_as_of)
        if not earnings_window_covered(session, reported, cfg.maximum_holding_days):
            return reject((REASON_SETUP, REASON_EARNINGS_UNCOVERED), factors, data_as_of=data_as_of)

        entry = close.quantize(_PRICE_QUANTUM)
        stop = (close - cfg.atr_stop_multiple * atr).quantize(_PRICE_QUANTUM)
        if stop <= 0:
            return reject((REASON_SETUP, "stop_not_positive"), factors, data_as_of=data_as_of)
        return self._signal(
            symbol, now, StrategyStatus.ELIGIBLE,
            (REASON_SETUP, "entry:rsi2_below_threshold", "entry:uptrend",
             f"signal_exit:close_above_sma_{cfg.exit_sma_days}"),
            factors, signal_strength=round(max(0.0, min(1.0, (threshold - rsi2) / threshold)), 4),
            entry_reference=entry, stop=stop, data_as_of=data_as_of,
        )

    def _signal(
        self,
        symbol: str,
        now: datetime,
        status: StrategyStatus,
        reasons: Sequence[str],
        factor_values: dict[str, float],
        *,
        signal_strength: float = 0.0,
        entry_reference: Decimal | None = None,
        stop: Decimal | None = None,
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
            limit_reference=entry_reference,
            invalidation_price=stop,
            initial_stop_reference=stop,
            target_reference=None,
            expected_holding_period=self._config.maximum_holding_days if status is StrategyStatus.ELIGIBLE else None,
            reason_codes=tuple(reasons),
            factor_values=factor_values,
            data_quality=data_quality,
            configuration_hash=self._hash,
        )


# ---- backtest configuration builder -----------------------------------------------------------

def trend_pullback_backtest_configuration(
    config: TrendPullbackConfig, *, start_date: date, end_date: date, symbols: tuple[str, ...],
    initial_cash: Decimal, benchmark_symbol: str | None = None,
    entry_slippage_on_clamped_limit: bool = True, drawdown_latch: bool = False,
) -> BacktestConfiguration:
    """Engine configuration for a `trend_pullback` run (v2 plan section 4).

    As `volatile_swing_backtest_configuration`, plus the variant's `entry_order`. Every entry pays the
    configured slippage, a clamped limit fill included (plan R3). The drawdown breaker is set at 10% and
    does not latch unless `drawdown_latch` is set."""
    return BacktestConfiguration(
        start_date=start_date, end_date=end_date, symbols=symbols, initial_cash=initial_cash,
        atr_period=config.atr_period, initial_stop_multiple=config.atr_stop_multiple,
        risk_fraction=config.risk_fraction, slippage_bps=config.slippage_bps,
        max_drawdown_fraction=MAX_DRAWDOWN_FRACTION,
        maximum_holding_market_days=config.maximum_holding_days, benchmark_symbol=benchmark_symbol,
        trailing_stop=False, use_target=False, max_open_positions=config.max_open_positions,
        max_symbol_equity_fraction=config.max_symbol_equity_fraction,
        stop_slippage_multiplier=config.stop_slippage_multiplier, entry_order=config.entry_order,
        entry_slippage_on_clamped_limit=entry_slippage_on_clamped_limit, drawdown_latch=drawdown_latch,
    )
