"""sector_reversal deterministic candidate scanner (docs/volatile-swing-v2-research-plan.md section 4, C2).

Unvalidated research strategy: long-only, daily bars, one fixed version.

* Relative return: the stock's `lookback_days` close-to-close return minus the median of the same returns
  of its same-sector peers, excluding the stock. Peers are the liquidity-eligible names (the D7 rules
  without the ATR rank), whatever the variant's `atr_screen`. A sector with fewer than `min_peers` peers is
  skipped and a symbol without a sector is excluded. Sectors are the current SIC classification applied
  historically (`backtesting.sector_data.SECTOR_BASIS`).
* Entry: the bottom `bottom_fraction` (ceil) of the ranked tradable set, own return below 0, and the close
  above SMA(`trend_sma_days`). The cut is taken before the other two filters.
* Exit: after a close on which the relative return is 0 or more, sell at the next open. A fixed ATR stop,
  no trailing stop, no target, and a time stop. On a session where the relative return is undefined (too few
  peers) the exit does not fire; the stop and time stop still apply.
* Slots: weakest relative return first, ties by symbol.

The raw-loser control (`raw_loser_signals`) differs only in ranking by the stock's own return.

Order of use: `sector_reversal_liquid_universe` -> `sector_reversal_cross_sections` -> the scanner and
`sector_reversal_exit_flags`, which the run passes to the engine as `signal_exit_flags`. The cross sections
must cover every session of the backtest window, not only signal sessions, or held positions get no
relative-return exit. Every value for a session uses only bars dated on or before it. The earnings guard is
volatile_swing's. No broker, model or network import lives here, and nothing registers this strategy with
the selector or paper bridge.
"""
from __future__ import annotations

import math
from bisect import bisect_left, bisect_right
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
from ..hashing import hash_config
from .config import SectorReversalConfig, VolatileSwingConfig
from .contracts import StrategyContext, StrategyMarketData, StrategySignal, StrategyStatus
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

STRATEGY_ID = "sector_reversal"
STRATEGY_VERSION = "1.0.0"

TOP_ATR_FRACTION = Decimal("0.20")
MAX_DRAWDOWN_FRACTION = Decimal("0.10")  # v2 plan section 4; the engine's own default is 0.15
_PRICE_QUANTUM = Decimal("0.0001")

RANK_RELATIVE = "relative"
RANK_RAW = "raw"

REASON_SETUP = "setup:sector_reversal"
REASON_RAW_CONTROL = "control:raw_loser"
REASON_SECTOR_UNKNOWN = "sector_unknown"
REASON_TOO_FEW_PEERS = "sector_too_few_peers"
REASON_NOT_BOTTOM = "sector_reversal_not_in_bottom_fraction"
REASON_OWN_RETURN = "sector_reversal_own_return_not_negative"
REASON_BELOW_TREND = "sector_reversal_close_not_above_trend_sma"
REASON_NO_HISTORY = "insufficient_factor_history"

__all__ = [
    "RANK_RAW", "RANK_RELATIVE", "STRATEGY_ID", "STRATEGY_VERSION", "SectorCrossSection",
    "SectorReversalConfig", "SectorReversalStrategy", "order_candidates", "rank_signals", "raw_loser_signals",
    "sector_reversal_backtest_configuration", "sector_reversal_control_config", "sector_reversal_cross_sections",
    "sector_reversal_eligible_predicate", "sector_reversal_exit_flags", "sector_reversal_liquid_universe",
]

_Series = Mapping[str, tuple[tuple[HistoricalBar, ...], list[date]]]


def _ordered(bars_by_symbol: Mapping[str, Iterable[HistoricalBar]]) -> _Series:
    ordered: dict[str, tuple[tuple[HistoricalBar, ...], list[date]]] = {}
    for symbol in sorted(bars_by_symbol):
        rows = tuple(sorted(bars_by_symbol[symbol], key=lambda bar: bar.session_date))
        ordered[symbol] = (rows, [bar.session_date for bar in rows])
    return ordered


def _above_trend(window: Sequence[HistoricalBar], days: int) -> tuple[bool, Decimal]:
    """(close above the trend SMA, that SMA). `window` ends on the signal session and holds `days` bars or
    more. The one definition: the scanner and the random-entry control both read it."""
    trend_sma = sum((bar.close for bar in window[-days:]), Decimal("0")) / Decimal(days)
    return window[-1].close > trend_sma, trend_sma


# ---- the cross section ------------------------------------------------------------------------

@dataclass(frozen=True)
class SectorCrossSection:
    """One session's peer comparison.

    `tradable` is the variant's candidate set (ATR-screened, or every liquid name). `own` and `relative`
    cover every symbol with a sector and enough bars, tradable or not, so a held position that has left the
    screen still has a relative return. `relative` omits symbols whose sector has too few peers.
    `excluded` gives the reason for each tradable name that is not ranked."""

    session: date
    tradable: tuple[str, ...]
    own: Mapping[str, Decimal]
    relative: Mapping[str, Decimal]
    excluded: Mapping[str, str]

    def ranked(self, ranking: str = RANK_RELATIVE) -> tuple[str, ...]:
        """The ranked tradable set, weakest first, ties by symbol. Both rankings hold the same names."""
        if ranking not in (RANK_RELATIVE, RANK_RAW):
            raise ValueError(f"unknown ranking {ranking!r}")
        values = self.relative if ranking == RANK_RELATIVE else self.own
        names = (symbol for symbol in self.tradable if symbol in self.relative)
        return tuple(sorted(names, key=lambda symbol: (values[symbol], symbol)))

    def bottom(self, fraction: Decimal, ranking: str = RANK_RELATIVE) -> tuple[str, ...]:
        """The weakest `ceil(fraction * N)` names of the ranked tradable set."""
        ranked = self.ranked(ranking)
        return ranked[:math.ceil(fraction * len(ranked))]


def sector_reversal_liquid_universe(
    sessions: Iterable[date], bars_by_symbol: Mapping[str, tuple[HistoricalBar, ...]],
    asset_meta: Mapping[str, AssetMeta], *,
    price_bars_by_symbol: Mapping[str, tuple[HistoricalBar, ...]] | None = None,
    raw_closes: Mapping[str, Mapping[date, Decimal]] | None = None,
) -> dict[date, UniverseSessionResult]:
    """Every name passing the D7 liquidity rules per session (no ATR cut), ranked by ATR%. This is the peer
    set for both `atr_screen` variants."""
    return screen_universe(
        sessions, bars_by_symbol, asset_meta, top_fraction=Decimal("1"),
        price_bars_by_symbol=price_bars_by_symbol, raw_closes=raw_closes,
    )


def _median_without(ordered: Sequence[Decimal], index: int | None) -> Decimal:
    """Median of `ordered`, leaving out the element at `index` (None leaves nothing out)."""
    count = len(ordered) - (0 if index is None else 1)

    def item(k: int) -> Decimal:
        return ordered[k if index is None or k < index else k + 1]

    return (item((count - 1) // 2) + item(count // 2)) / 2


def sector_reversal_cross_sections(
    config: SectorReversalConfig, liquid_universe: Mapping[date, UniverseSessionResult],
    bars_by_symbol: Mapping[str, Iterable[HistoricalBar]], sectors: Mapping[str, str],
) -> dict[date, SectorCrossSection]:
    """The peer comparison for every session of `liquid_universe` (from `sector_reversal_liquid_universe`).

    `sectors` is `load_sector_csv`'s symbol -> 2-digit SIC group. Returns are over `lookback_days` of the
    symbol's own bars ending on the session; bars after the session are never read."""
    series = _ordered(bars_by_symbol)
    lookback = config.lookback_days
    result: dict[date, SectorCrossSection] = {}
    for session in sorted(liquid_universe):
        liquid = liquid_universe[session]
        # `eligible` is ranked by ATR% descending, so the screen's own top-fraction cut is a prefix of it.
        tradable = liquid.eligible
        if config.atr_screen == "top20":
            tradable = tradable[:math.ceil(TOP_ATR_FRACTION * len(tradable))]

        own: dict[str, Decimal] = {}
        for symbol, (bars, dates) in series.items():
            if symbol not in sectors:
                continue
            count = bisect_right(dates, session)
            if count > lookback and dates[count - 1] == session:
                own[symbol] = bars[count - 1].close / bars[count - 1 - lookback].close - 1

        peers: dict[str, list[Decimal]] = {}
        members = set(liquid.eligible)
        for symbol in liquid.eligible:
            if symbol in own:
                peers.setdefault(sectors[symbol], []).append(own[symbol])
        for values in peers.values():
            values.sort()

        relative: dict[str, Decimal] = {}
        for symbol, value in own.items():
            group = peers.get(sectors[symbol], [])
            index = bisect_left(group, value) if symbol in members else None
            if len(group) - (0 if index is None else 1) >= config.min_peers:
                relative[symbol] = value - _median_without(group, index)

        excluded: dict[str, str] = {}
        for symbol in sorted(tradable):
            if symbol not in sectors:
                excluded[symbol] = REASON_SECTOR_UNKNOWN
            elif symbol not in own:
                excluded[symbol] = REASON_NO_HISTORY
            elif symbol not in relative:
                excluded[symbol] = REASON_TOO_FEW_PEERS
        result[session] = SectorCrossSection(
            session=session, tradable=tradable, own=own, relative=relative, excluded=excluded,
        )
    return result


def sector_reversal_exit_flags(
    cross_sections: Mapping[date, SectorCrossSection],
) -> dict[str, frozenset[date]]:
    """symbol -> sessions on whose close the relative return is 0 or more (the engine's
    `signal_exit_flags`). The engine reads a session's flag only after that session's close."""
    flags: dict[str, set[date]] = {}
    for session, section in cross_sections.items():
        for symbol, value in section.relative.items():
            if value >= 0:
                flags.setdefault(symbol, set()).add(session)
    return {symbol: frozenset(flags[symbol]) for symbol in sorted(flags)}


# ---- random control ---------------------------------------------------------------------------

def sector_reversal_eligible_predicate(
    config: SectorReversalConfig, cross_sections: Mapping[date, SectorCrossSection],
    bars_by_symbol: Mapping[str, Iterable[HistoricalBar]],
) -> Callable[[date, str], bool]:
    """`eligible(session, symbol)` for `random_entry_baseline`: True when the stock-session is in the ranked
    tradable set and closes above the trend SMA. The bottom-fraction and own-return rules, the entry signal
    under test, are not applied. Pass the liquid universe as the baseline's `universe`."""
    series = _ordered(bars_by_symbol)
    tradable = {session: frozenset(section.ranked()) for session, section in cross_sections.items()}

    def eligible(session: date, symbol: str) -> bool:
        if symbol not in tradable.get(session, frozenset()):
            return False
        bars, dates = series.get(symbol, ((), []))
        count = bisect_right(dates, session)
        if count < config.trend_sma_days or dates[count - 1] != session:
            return False
        return _above_trend(bars[count - config.trend_sma_days:count], config.trend_sma_days)[0]

    return eligible


def sector_reversal_control_config(config: SectorReversalConfig) -> VolatileSwingConfig:
    """The `strategy_config` for this strategy's `random_entry_baseline` (run with `setup="A"` and
    `signal_exit_flags`): the same ATR stop and time stop. The volatile_swing entry thresholds and SMA exit
    it also carries are not read."""
    return VolatileSwingConfig(
        enabled=True, setup_a_rsi2_entry=Decimal("10"), setup_a_exit_sma_days=config.lookback_days,
        setup_b_range_entry_fraction=Decimal("0.20"), setup_b_range_exit="midpoint",
        atr_period=config.atr_period, atr_stop_multiple=config.atr_stop_multiple,
        maximum_holding_days=config.maximum_holding_days, max_open_positions=config.max_open_positions,
        risk_fraction=config.risk_fraction, max_symbol_equity_fraction=config.max_symbol_equity_fraction,
        slippage_bps=config.slippage_bps, stop_slippage_multiplier=config.stop_slippage_multiplier,
        enabled_setups=("A",),
    )


# ---- slots ------------------------------------------------------------------------------------

def order_candidates(signals: Iterable[StrategySignal], open_slots: int) -> tuple[StrategySignal, ...]:
    """The ELIGIBLE signals to take, limited to `open_slots`: weakest ranking return first (relative, or
    own return for the raw-loser control), ties by symbol."""
    if open_slots < 0:
        raise ValueError("open_slots must not be negative")
    eligible = [s for s in signals if s.status is StrategyStatus.ELIGIBLE]
    return tuple(sorted(eligible, key=lambda s: (s.factor_values["rank_return"], s.symbol))[:open_slots])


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

class SectorReversalStrategy:
    strategy_id = STRATEGY_ID
    strategy_version = STRATEGY_VERSION

    def __init__(
        self,
        config: SectorReversalConfig,
        *,
        cross_sections: Mapping[date, SectorCrossSection],
        earnings: Mapping[str, tuple[date, ...]],
        earnings_covered: Collection[str],
        ranking: str = RANK_RELATIVE,
    ) -> None:
        if ranking not in (RANK_RELATIVE, RANK_RAW):
            raise ValueError(f"unknown ranking {ranking!r}")
        self._config = config
        self._cross_sections = cross_sections
        self._earnings = earnings
        self._earnings_covered = frozenset(earnings_covered)
        self._ranking = ranking
        self._hash = (
            config.configuration_hash if ranking == RANK_RELATIVE
            else hash_config({"sector_reversal_raw_loser": config.configuration_hash})
        )
        self._window_bars = max(
            config.trend_sma_days, config.lookback_days + 1, ATR_WINDOW_BARS, 4 * config.atr_period,
        )
        self._bottom: dict[date, tuple[str, ...]] = {}

    def _bottom_of(self, section: SectorCrossSection) -> tuple[str, ...]:
        if section.session not in self._bottom:
            self._bottom[section.session] = section.bottom(self._config.bottom_fraction, self._ranking)
        return self._bottom[section.session]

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

        section = self._cross_sections.get(session)
        if section is None:
            return reject((REASON_UNIVERSE_MISSING,), status=StrategyStatus.INCOMPLETE, data_as_of=data_as_of)
        if symbol not in section.tradable:
            return reject((REASON_NOT_IN_UNIVERSE,), data_as_of=data_as_of)
        if symbol in section.excluded:
            return reject((section.excluded[symbol],), data_as_of=data_as_of)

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
        if atr is None or atr <= 0:
            return reject((REASON_NO_HISTORY,), status=StrategyStatus.INCOMPLETE, data_as_of=data_as_of)

        close = window[-1].close
        above_trend, trend_sma = _above_trend(window, cfg.trend_sma_days)
        own = section.own[symbol]
        relative = section.relative[symbol]
        factors = {
            "atr": float(atr), "close": float(close), "own_return": float(own),
            "relative_return": float(relative), "trend_sma": float(trend_sma),
            "rank_return": float(relative if self._ranking == RANK_RELATIVE else own),
        }
        bottom = self._bottom_of(section)
        failed: list[str] = []
        if symbol not in bottom:
            failed.append(REASON_NOT_BOTTOM)
        if not own < 0:
            failed.append(REASON_OWN_RETURN)
        if not above_trend:
            failed.append(REASON_BELOW_TREND)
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
        ranked_by = "relative" if self._ranking == RANK_RELATIVE else "own"
        reasons = [
            REASON_SETUP, f"entry:bottom_fraction_of_{ranked_by}_return", "entry:own_return_negative",
            "entry:above_trend_sma", "signal_exit:relative_return_non_negative",
        ]
        if self._ranking == RANK_RAW:
            reasons.append(REASON_RAW_CONTROL)
        return self._signal(
            symbol, now, StrategyStatus.ELIGIBLE, reasons, factors,
            signal_strength=round(1.0 - bottom.index(symbol) / len(bottom), 4),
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


# ---- raw-loser control ------------------------------------------------------------------------

def raw_loser_signals(
    config: SectorReversalConfig,
    requests: Iterable[tuple[str, StrategyMarketData, StrategyContext]],
    *,
    cross_sections: Mapping[date, SectorCrossSection],
    earnings: Mapping[str, tuple[date, ...]],
    earnings_covered: Collection[str],
) -> tuple[StrategySignal, ...]:
    """The raw-loser control (plan C2): the ELIGIBLE signals, in slot order, when the tradable set is ranked
    by each stock's own `lookback_days` return instead of its sector-relative return.

    `requests` are the (symbol, market_data, context) evaluations the strategy itself is run on. Filters,
    peer requirement, earnings guard, stop and exit are the strategy's, so the run uses the same engine
    configuration and `signal_exit_flags`."""
    strategy = SectorReversalStrategy(
        config, cross_sections=cross_sections, earnings=earnings, earnings_covered=earnings_covered,
        ranking=RANK_RAW,
    )
    return rank_signals(strategy.evaluate(*request) for request in requests)


# ---- backtest configuration builder -----------------------------------------------------------

def sector_reversal_backtest_configuration(
    config: SectorReversalConfig, *, start_date: date, end_date: date, symbols: tuple[str, ...],
    initial_cash: Decimal, benchmark_symbol: str | None = None,
    entry_slippage_on_clamped_limit: bool = True, drawdown_latch: bool = False,
) -> BacktestConfiguration:
    """Engine configuration for a `sector_reversal` run (v2 plan section 4).

    The shared rules of both v2 candidates: the variant's `entry_order`, slippage on every entry (a clamped
    limit fill included), a fixed ATR stop with no trailing stop or target, and a 10% drawdown breaker that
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
