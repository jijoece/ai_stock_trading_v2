"""Baselines, metrics and the acceptance gate for volatile_swing (docs/volatile-swing-plan.md Step 4, section 6).

Research / backtest only: everything here is arithmetic over bars and engine results already in memory.
No broker, model, scheduler or network call lives in this module.

* `spy_buy_and_hold`, `equal_weight_universe_buy_and_hold`: buy-and-hold reference curves.
* `random_entry_baseline`: seeded runs that enter random eligible stock-sessions from the universe
  screen at the strategy's own per-session rate, through the same engine, exits, sizing and costs.
* `evaluate_gate`: the per-setup out-of-sample acceptance gate as a pure function.
* `grid_configuration`: the ten pre-registered tuning configurations (plan 4.4).

Sharpe convention (one definition for every curve compared in the gate): the mean over the sample
standard deviation of consecutive-session equity returns, times sqrt(252), risk-free rate zero. A curve with
fewer than two returns or zero variance has no Sharpe (None), and the gate fails closed on None.

Random-entry exits are "identical" to the setup's: stop = close - atr_stop_multiple x ATR(period), the
same time limit, no target, no trailing ratchet, the engine's costs and sizing. Setup A uses the same SMA
signal exit. Setup B's exit level is a property of a trading range, so a random entry gets the level from
its own prior 20-session range (midpoint or top, as configured); when the entry close is already at or
above that level it has no signal exit and leaves by stop or time. Earnings guards are not applied to
random entries.
"""
from __future__ import annotations

import hashlib
import math
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import date, datetime, time, timezone
from decimal import Decimal, localcontext
from typing import Any

from ..analysis.indicators import IndicatorError, OHLCBar, average_true_range
from ..strategies.backtest_adapter import DEFAULT_QUANTITY_HINT
from ..strategies.config import VolatileSwingConfig
from ..strategies.strategy_metrics import StrategyBacktestMetrics, compute_strategy_metrics
from .alpaca_history import warmup_start
from .configuration import BacktestConfiguration
from .data_provider import FixtureHistoricalDataProvider, HistoricalDataProvider
from .engine import run_backtest
from .models import (
    SIGNAL_EXIT_FLAGGED_SESSION,
    BacktestError,
    BacktestFill,
    BacktestResult,
    EntrySignal,
    HistoricalBar,
    SignalExitRule,
)
from .volatile_universe import (
    ATR_WINDOW_BARS,
    AssetMeta,
    UniverseSessionResult,
    inactive_common_stock_candidates,
)

TRADING_DAYS_PER_YEAR = 252
PRICE_QUANTUM = Decimal("0.0001")
METRIC_QUANTUM = Decimal("0.000001")
RANGE_SESSIONS = 20  # setup B's range, as in strategies/volatile_swing.py

# Plan section 6.
GATE_MIN_TRADES = 100
GATE_MAX_DRAWDOWN = Decimal("0.20")

# Engine exit reasons mapped to the plan's names (4.7). Any other reason keeps its engine name.
EXIT_REASON_LABELS = {
    "STOP_GAP": "STOP_GAP",
    "HARD_OR_TRAILING_STOP": "STOP",
    "SIGNAL_EXIT": "SIGNAL_EXIT",
    "MAXIMUM_HOLDING_PERIOD": "TIME",
}
REPORTED_EXIT_REASONS = ("SIGNAL_EXIT", "STOP", "STOP_GAP", "TIME")

# Fewer included delisted names than this share of the export's inactive common-stock candidates is "thin".
THIN_COVERAGE_FRACTION = Decimal("0.5")

SETUPS = ("A", "B")

# Plan 4.4: the ten pre-registered configurations. Setup A: RSI(2) entry x signal-exit SMA (3 x 2 = 6);
# setup B: range-bottom fraction x exit level (2 x 2 = 4).
GRID_A_RSI = (Decimal("5"), Decimal("10"), Decimal("15"))
GRID_A_SMA = (3, 5)
GRID_B_FRACTIONS = (Decimal("0.10"), Decimal("0.20"))
GRID_B_EXITS = ("midpoint", "top")


def _grid_ids() -> tuple[str, ...]:
    ids = [f"A_rsi{int(rsi)}_sma{sma}" for rsi in GRID_A_RSI for sma in GRID_A_SMA]
    ids += [f"B_frac{fraction:.2f}_{exit_}" for fraction in GRID_B_FRACTIONS for exit_ in GRID_B_EXITS]
    return tuple(ids)


GRID_IDS = _grid_ids()


def setup_of_grid_id(config_id: str) -> str:
    if config_id not in GRID_IDS:
        raise BacktestError(f"unknown volatile_swing grid configuration {config_id!r}; expected one of {GRID_IDS}")
    return config_id[0]


def grid_configuration(base: VolatileSwingConfig, config_id: str) -> VolatileSwingConfig:
    """`base` with one grid point applied: only that setup is enabled, and only its two tuned values change."""
    setup = setup_of_grid_id(config_id)
    if setup == "A":
        rsi, sma = config_id[len("A_rsi"):].split("_sma")
        return replace(
            base, setup_a_rsi2_entry=Decimal(rsi), setup_a_exit_sma_days=int(sma), enabled_setups=("A",),
            configuration_hash="",
        )
    fraction, exit_ = config_id[len("B_frac"):].split("_")
    return replace(
        base, setup_b_range_entry_fraction=Decimal(fraction), setup_b_range_exit=exit_, enabled_setups=("B",),
        configuration_hash="",
    )


# ---- equity-curve statistics --------------------------------------------------------------------

def daily_returns(equity: Sequence[Decimal]) -> list[Decimal]:
    return [
        equity[index] / equity[index - 1] - Decimal(1)
        for index in range(1, len(equity)) if equity[index - 1] > 0
    ]


def sharpe_ratio(returns: Sequence[Decimal]) -> Decimal | None:
    """Annualised Sharpe (risk-free 0, sample standard deviation); None when undefined."""
    count = len(returns)
    if count < 2:
        return None
    with localcontext() as ctx:
        ctx.prec = 28
        mean = sum(returns, Decimal(0)) / count
        variance = sum(((r - mean) ** 2 for r in returns), Decimal(0)) / (count - 1)
        if variance <= 0:
            return None
        value = mean / variance.sqrt() * Decimal(TRADING_DAYS_PER_YEAR).sqrt()
        return value.quantize(METRIC_QUANTUM)


def max_drawdown_fraction(equity: Sequence[Decimal]) -> Decimal:
    """Worst peak-to-trough fall as a non-positive fraction (0 when the curve never falls)."""
    peak: Decimal | None = None
    worst = Decimal(0)
    for value in equity:
        peak = value if peak is None or value > peak else peak
        if peak > 0:
            worst = min(worst, value / peak - Decimal(1))
    return worst.quantize(METRIC_QUANTUM)


def equity_statistics(equity: Sequence[Decimal]) -> dict[str, Any]:
    if len(equity) < 2 or equity[0] <= 0:
        raise BacktestError("an equity curve needs at least two positive-start points")
    return {
        "sessions": len(equity),
        "total_return": (equity[-1] / equity[0] - Decimal(1)).quantize(METRIC_QUANTUM),
        "sharpe": sharpe_ratio(daily_returns(equity)),
        "max_drawdown": max_drawdown_fraction(equity),
    }


def percentile(values: Iterable[Decimal], pct: int) -> Decimal | None:
    """Nearest-rank percentile (no interpolation), so the value is always one of the inputs."""
    ordered = sorted(values)
    if not ordered:
        return None
    rank = max(1, math.ceil(Decimal(pct) * len(ordered) / Decimal(100)))
    return ordered[rank - 1]


# ---- buy-and-hold references --------------------------------------------------------------------

def _end_of_day(day: date) -> datetime:
    return datetime.combine(day, time(23, 59, 59), tzinfo=timezone.utc)


def spy_buy_and_hold(
    provider: HistoricalDataProvider, start: date, end: date, *, symbol: str = "SPY",
) -> dict[str, Any]:
    """Buy the benchmark at the first session's close in `start..end` and hold to the last."""
    if end < start:
        raise BacktestError("end must not precede start")
    bars = provider.bars(symbol=symbol, start=start, end=end, as_of=_end_of_day(end))
    if len(bars) < 2:
        raise BacktestError(f"{symbol} needs at least two bars in {start}..{end} for a buy-and-hold baseline")
    stats = equity_statistics([bar.close / bars[0].close for bar in bars])
    return {
        "symbol": symbol, "start": bars[0].session_date, "end": bars[-1].session_date,
        **stats,
    }


def equal_weight_universe_buy_and_hold(
    universe: Mapping[date, UniverseSessionResult], bars: Mapping[str, Sequence[HistoricalBar]],
    start: date, end: date,
) -> dict[str, Any]:
    """Equal-weight buy-and-hold of the names in the volatile universe on its first session in the window.

    Bought at that session's close and never rebalanced. A name whose bars end early (delisted) keeps its
    last close, so the baseline carries survivorship losses rather than dropping them."""
    entry_session = next((day for day in sorted(universe) if start <= day <= end), None)
    if entry_session is None:
        raise BacktestError(f"the universe has no session in {start}..{end}")
    ordered = {symbol: sorted(rows, key=lambda bar: bar.session_date) for symbol, rows in bars.items()}
    held: dict[str, list[HistoricalBar]] = {}
    for symbol in universe[entry_session].eligible:
        series = ordered.get(symbol, [])
        if any(bar.session_date == entry_session for bar in series):
            held[symbol] = series
    if not held:
        raise BacktestError(f"no eligible name has a bar on {entry_session}")
    sessions = sorted({
        bar.session_date for series in held.values() for bar in series if entry_session <= bar.session_date <= end
    })
    if len(sessions) < 2:
        raise BacktestError("an equal-weight baseline needs at least two sessions")
    last_bar_before_end = 0
    curve: list[Decimal] = []
    values: dict[str, Decimal] = {}
    base = {s: next(b.close for b in series if b.session_date == entry_session) for s, series in held.items()}
    cursor = {symbol: 0 for symbol in held}
    for day in sessions:
        for symbol, series in held.items():
            while cursor[symbol] < len(series) and series[cursor[symbol]].session_date <= day:
                values[symbol] = series[cursor[symbol]].close / base[symbol]
                cursor[symbol] += 1
        curve.append(sum(values.values(), Decimal(0)) / len(held))
    for series in held.values():
        if series[-1].session_date < sessions[-1]:
            last_bar_before_end += 1
    return {
        "start": sessions[0], "end": sessions[-1], "names": len(held),
        "names_with_bars_ending_early": last_bar_before_end,
        **equity_statistics(curve),
    }


# ---- engine result summaries --------------------------------------------------------------------

def exit_reason_breakdown(fills: Iterable[BacktestFill]) -> dict[str, int]:
    """Count of closing fills per plan exit name. The four named reasons are always present."""
    counts = {reason: 0 for reason in REPORTED_EXIT_REASONS}
    for fill in fills:
        if fill.side != "SELL":
            continue
        label = EXIT_REASON_LABELS.get(fill.exit_reason or "", fill.exit_reason or "UNKNOWN")
        counts[label] = counts.get(label, 0) + 1
    return dict(sorted(counts.items()))


def equity_curve(result: BacktestResult) -> list[Decimal]:
    return [state.equity for state in result.daily_states]


MISSING_POSITION_BAR = "MISSING_POSITION_BAR"


def missing_position_bar_count(result: BacktestResult) -> int:
    """Sessions on which an open position had no bar, so the engine marked it at its last close.

    A delisted name that stops producing bars stays open and is valued at that stale close for the
    rest of the run; any such mark makes the run's equity, drawdown and Sharpe unreliable."""
    return sum(1 for item in result.unresolved_evaluations if item.endswith(f":{MISSING_POSITION_BAR}"))


def summarize_backtest(result: BacktestResult, metrics: StrategyBacktestMetrics) -> dict[str, Any]:
    """The per-setup figures the gate and the report read; Sharpe uses the module's one definition.

    `missing_position_bars` counts stale position marks; the gate and the tuning winner selection
    fail closed on any."""
    curve = equity_curve(result)
    return {
        "unresolved_count": len(result.unresolved_evaluations),
        "missing_position_bars": missing_position_bar_count(result),
        "backtest_run_id": result.backtest_run_id,
        "trades": metrics.number_of_trades,
        "signals": metrics.number_of_signals,
        "expectancy": metrics.expectancy,
        "win_rate": metrics.win_rate,
        "profit_factor": metrics.profit_factor,
        "average_holding_sessions": metrics.average_holding_sessions,
        "exposure": metrics.exposure,
        "total_return": result.metrics["total_return"],
        "max_drawdown": result.metrics["maximum_drawdown"],
        "sharpe": sharpe_ratio(daily_returns(curve)),
        "exit_reasons": exit_reason_breakdown(result.fills),
    }


# ---- random-entry baseline ----------------------------------------------------------------------

def derive_run_seed(seed: int, run_index: int) -> int:
    """Deterministic per-run seed: a SHA-256 of the base seed and run index. Independent of the Python
    version and of `random`'s algorithm, so a stored seed reproduces the same runs anywhere."""
    digest = hashlib.sha256(f"volatile_swing_random_entry:{seed}:{run_index}".encode()).hexdigest()
    return int(digest[:16], 16)


def _pick_key(run_seed: int, session: date, symbol: str) -> str:
    return hashlib.sha256(f"{run_seed}:{session.isoformat()}:{symbol}".encode()).hexdigest()


@dataclass(frozen=True)
class _Entry:
    limit: Decimal
    stop: Decimal
    signal_exit: SignalExitRule | None


def _entry_spec(
    series: Sequence[HistoricalBar], index: int, setup: str, strategy_config: VolatileSwingConfig,
) -> _Entry | None:
    window = series[max(0, index + 1 - ATR_WINDOW_BARS):index + 1]
    try:
        atr = average_true_range(
            [OHLCBar(session_date=b.session_date, high=b.high, low=b.low, close=b.close) for b in window],
            period=strategy_config.atr_period,
        )
    except IndicatorError:
        return None
    if atr is None or atr <= 0:
        return None
    close = series[index].close
    stop = (close - strategy_config.atr_stop_multiple * atr).quantize(PRICE_QUANTUM)
    if stop <= 0:
        return None
    if setup == "A":
        return _Entry(close, stop, SignalExitRule(kind="close_above_sma", sma_days=strategy_config.setup_a_exit_sma_days))
    if index < RANGE_SESSIONS:
        return None
    prior = series[index - RANGE_SESSIONS:index]
    high, low = max(b.high for b in prior), min(b.low for b in prior)
    level = (high + low) / 2 if strategy_config.setup_b_range_exit == "midpoint" else high
    exit_rule = SignalExitRule(kind="close_at_or_above_level", level=level) if close < level else None
    return _Entry(close, stop, exit_rule)


def random_entry_baseline(
    universe: Mapping[date, UniverseSessionResult],
    bars: Mapping[str, Sequence[HistoricalBar]],
    strategy_signal_counts: Mapping[date, int],
    *,
    runs: int = 200,
    seed: int,
    config: BacktestConfiguration,
    strategy_config: VolatileSwingConfig,
    setup: str = "A",
    history_start: date | None = None,
    eligible: Callable[[date, str], bool] | None = None,
    signal_exit_flags: Mapping[str, Collection[date]] | None = None,
) -> dict[str, Any]:
    """`runs` seeded random-entry backtests at the strategy's own rate.

    `eligible(session, symbol)`, when given, further restricts the names drawn for a session to those it
    accepts (e.g. `trend_pullback.trend_qualified_predicate`); None draws from the whole screen.

    `signal_exit_flags`, when given, replaces the setup's signal exit with the flagged-session exit those
    sessions decide (e.g. `sector_reversal.sector_reversal_exit_flags`); the stop is still the setup's.

    `strategy_signal_counts[session]` is how many entries the strategy generated after that session's
    close; each run enters that many distinct names drawn from the universe screen for the same session
    (all of them when fewer are available). `config` is the engine configuration the strategy ran under
    (so costs, sizing, caps and exit options are identical). The report gives the 50th and 95th
    percentile (nearest rank) of Sharpe and expectancy over the runs that traded."""
    if runs < 1:
        raise BacktestError("runs must be at least 1")
    if setup not in SETUPS:
        raise BacktestError(f"unknown setup {setup!r}; expected one of {SETUPS}")
    if any(count < 0 for count in strategy_signal_counts.values()):
        raise BacktestError("strategy signal counts must not be negative")
    ordered = {symbol: tuple(sorted(rows, key=lambda bar: bar.session_date)) for symbol, rows in bars.items()}
    traded = tuple(sorted(symbol for symbol in config.symbols if symbol in ordered))
    run_config = replace(config, symbols=traded)
    provider = FixtureHistoricalDataProvider({symbol: ordered[symbol] for symbol in traded})
    positions = {symbol: {bar.session_date: i for i, bar in enumerate(ordered[symbol])} for symbol in traded}
    warm_start = history_start if history_start is not None else warmup_start(config.start_date)
    specs: dict[tuple[date, str], _Entry | None] = {}

    def spec(session: date, symbol: str) -> _Entry | None:
        key = (session, symbol)
        if key not in specs:
            specs[key] = _entry_spec(ordered[symbol], positions[symbol][session], setup, strategy_config)
        return specs[key]

    sessions = sorted(
        day for day, count in strategy_signal_counts.items()
        if count > 0 and day in universe and config.start_date <= day <= config.end_date
    )
    qualified: dict[date, tuple[str, ...]] = {
        day: tuple(
            s for s in universe[day].eligible
            if s in positions and day in positions[s] and (eligible is None or eligible(day, s))
        )
        for day in sessions
    }
    flagged_exit = (
        None if signal_exit_flags is None else SignalExitRule(kind=SIGNAL_EXIT_FLAGGED_SESSION)
    )
    sharpes: list[Decimal] = []
    expectancies: list[Decimal] = []
    trade_counts: list[int] = []
    run_ids: list[str] = []
    stale_runs = 0
    for run_index in range(runs):
        run_seed = derive_run_seed(seed, run_index)
        entries: list[EntrySignal] = []
        for session in sessions:
            candidates = sorted(qualified[session], key=lambda s: _pick_key(run_seed, session, s))
            taken = 0
            for symbol in candidates:
                if taken >= strategy_signal_counts[session]:
                    break
                entry = spec(session, symbol)
                if entry is None:
                    continue
                # The seeded rank travels with the signal: without it the engine orders a session's entries by
                # signal id (the symbol), so contested slots would go to alphabetically earlier names.
                entries.append(EntrySignal(
                    signal_id=f"random-{run_seed:016x}-{session.isoformat()}-{symbol}", symbol=symbol,
                    generated_after_session=session, limit_price=entry.limit, quantity_hint=DEFAULT_QUANTITY_HINT,
                    initial_stop_reference=entry.stop, target_reference=None,
                    maximum_holding_sessions=strategy_config.maximum_holding_days,
                    signal_exit=entry.signal_exit if flagged_exit is None else flagged_exit,
                    entry_priority=taken,
                ))
                taken += 1
        result = run_backtest(
            configuration=run_config, data_provider=provider, signals=tuple(entries),
            strategy_id="volatile_swing_random_entry", history_start=warm_start,
            signal_exit_flags=signal_exit_flags,
        )
        metrics = compute_strategy_metrics(result, tuple(entries))
        run_ids.append(result.backtest_run_id)
        trade_counts.append(metrics.number_of_trades)
        if missing_position_bar_count(result) > 0:
            stale_runs += 1
        sharpe = sharpe_ratio(daily_returns(equity_curve(result)))
        if metrics.number_of_trades > 0 and sharpe is not None and metrics.expectancy is not None:
            sharpes.append(sharpe)
            expectancies.append(metrics.expectancy)
    # A run holding a position valued at a stale close (a history that ended while open) has an unreliable
    # equity curve, exactly as for the strategy (`summarize_backtest`). Dropping such runs would bias the
    # control towards names that survived, so any stale run invalidates the percentiles instead: the gate's
    # `sharpe_above_random_p95` then fails closed on the missing p95.
    valid = stale_runs == 0
    return {
        "setup": setup, "runs": runs, "seed": seed, "runs_with_trades": len(sharpes),
        "runs_with_stale_position_marks": stale_runs,
        "mean_trades_per_run": (Decimal(sum(trade_counts)) / runs).quantize(METRIC_QUANTUM),
        "sharpe": {
            "p50": percentile(sharpes, 50) if valid else None, "p95": percentile(sharpes, 95) if valid else None,
        },
        "expectancy": {
            "p50": percentile(expectancies, 50) if valid else None,
            "p95": percentile(expectancies, 95) if valid else None,
        },
        "runs_digest": hashlib.sha256("|".join(run_ids).encode()).hexdigest(),
        "seed_derivation": "sha256('volatile_swing_random_entry:{seed}:{run_index}')[:16] as an integer; "
                           "entries ordered by sha256('{run_seed}:{session}:{symbol}')",
    }


# ---- survivorship coverage ----------------------------------------------------------------------

def survivorship_coverage(
    asset_meta: Mapping[str, AssetMeta], bars: Mapping[str, Sequence[HistoricalBar]], start: date, end: date,
    *, universe: Mapping[date, UniverseSessionResult] | None = None,
) -> dict[str, Any]:
    """How many delisted (inactive) common-stock names the data actually holds for `start..end`."""
    candidates = inactive_common_stock_candidates(asset_meta)
    included = tuple(
        symbol for symbol in candidates
        if any(start <= bar.session_date <= end for bar in bars.get(symbol, ()))
    )
    in_universe: set[str] = set()
    if universe is not None:
        for result in universe.values():
            in_universe.update(result.eligible)
    thin = (
        not candidates or not included
        or Decimal(len(included)) / Decimal(len(candidates)) < THIN_COVERAGE_FRACTION
    )
    fraction = (Decimal(len(included)) / Decimal(len(candidates))).quantize(Decimal("0.0001")) if candidates else None
    caveat = (
        "Survivorship coverage is thin: the data holds few or none of the export's delisted names, so "
        "results are likely flattered by names that survived. Treat any pass as unproven."
        if thin else
        "Delisted names are included, but coverage is partial; survivorship bias is reduced, not removed."
    )
    return {
        "window": [start, end],
        "delisted_names_included": len(included),
        "delisted_names_ever_in_universe": len(set(included) & in_universe) if universe is not None else None,
        "inactive_common_stock_candidates": len(candidates),
        "inactive_rows_in_export": sum(1 for meta in asset_meta.values() if meta.status == "inactive"),
        "coverage_fraction": fraction,
        "thin": thin,
        "caveat": caveat,
    }


# ---- acceptance gate ----------------------------------------------------------------------------

@dataclass(frozen=True)
class GateCheck:
    name: str
    passed: bool
    value: Any
    threshold: Any


@dataclass(frozen=True)
class GateResult:
    setup: str
    passed: bool
    checks: tuple[GateCheck, ...]

    @property
    def failures(self) -> tuple[str, ...]:
        return tuple(check.name for check in self.checks if not check.passed)


GATE_CHECK_NAMES = (
    "min_trades", "positive_expectancy", "sharpe_above_spy", "sharpe_above_random_p95", "max_drawdown",
    "no_stale_position_marks",
)


def evaluate_gate(
    *, setup: str, trades: int, expectancy: Decimal | None, sharpe: Decimal | None,
    max_drawdown: Decimal | None, spy_sharpe: Decimal | None, random_p95_sharpe: Decimal | None,
    missing_position_bars: int | None,
    min_trades: int = GATE_MIN_TRADES, max_drawdown_limit: Decimal = GATE_MAX_DRAWDOWN,
) -> GateResult:
    """Plan section 6 for one setup's out-of-sample result. All checks must hold.

    Pure, and fail-closed: a missing value (no trades, undefined Sharpe, no random p95, unknown
    stale-mark count) fails its check. `max_drawdown` may be given as the engine's non-positive
    fraction or as a magnitude. `missing_position_bars` (from `summarize_backtest`) must be zero: an
    open position valued at a stale close (typically a delisted name) makes every other figure
    unreliable, so the run cannot pass."""
    checks = (
        GateCheck("min_trades", trades >= min_trades, trades, min_trades),
        GateCheck("positive_expectancy", expectancy is not None and expectancy > 0, expectancy, Decimal(0)),
        GateCheck(
            "sharpe_above_spy", sharpe is not None and spy_sharpe is not None and sharpe > spy_sharpe,
            sharpe, spy_sharpe,
        ),
        GateCheck(
            "sharpe_above_random_p95",
            sharpe is not None and random_p95_sharpe is not None and sharpe > random_p95_sharpe,
            sharpe, random_p95_sharpe,
        ),
        GateCheck(
            "max_drawdown", max_drawdown is not None and abs(max_drawdown) <= max_drawdown_limit,
            None if max_drawdown is None else abs(max_drawdown), max_drawdown_limit,
        ),
        GateCheck(
            "no_stale_position_marks", missing_position_bars is not None and missing_position_bars == 0,
            missing_position_bars, 0,
        ),
    )
    return GateResult(setup=setup, passed=all(check.passed for check in checks), checks=checks)
