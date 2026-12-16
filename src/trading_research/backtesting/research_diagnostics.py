"""Funnel counts, trade diagnostics, slices, bootstrap and the development gate for volatile-swing v2.

docs/volatile-swing-v2-research-plan.md steps R1 and R3, and the section 7 development gate. Research only:
every function is pure arithmetic over engine results, universe screens and bars the caller already holds.
No file, broker, model, scheduler or network access lives here.

Conventions:

* A trade is a completed round trip (`strategy_metrics` reconstruction, fees included). A trade belongs to
  the calendar year of its EXIT date. Positions still open at the end of a run are not trades.
* Funnel rows are `(date, symbol, status)` with status `active` or `delisted`. Universe and scanner rows are
  dated by the screened session; engine rows by the SIGNAL session, so one signal stays in one year through
  every stage.
"""
from __future__ import annotations

import random
from collections import Counter
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from dataclasses import replace
from datetime import date
from decimal import Decimal, localcontext
from typing import Any

from ..analysis.indicators import OHLCBar, average_true_range
from ..strategies.strategy_metrics import Trade, _reconstruct_trades
from ..strategies.volatile_swing import REASON_EARNINGS_UNCOVERED, REASON_EARNINGS_WINDOW
from .configuration import BacktestConfiguration
from .models import BacktestError, BacktestFill, BacktestResult, EntrySignal, HistoricalBar
from .volatile_swing_baselines import (
    EXIT_REASON_LABELS,
    GATE_MAX_DRAWDOWN,
    GATE_MIN_TRADES,
    METRIC_QUANTUM,
    TRADING_DAYS_PER_YEAR,
    GateCheck,
    GateResult,
    daily_returns,
    equity_curve,
    percentile,
    sharpe_ratio,
)
from .volatile_universe import (
    REASON_DOLLAR_VOLUME,
    REASON_HISTORY,
    REASON_NO_BAR,
    REASON_NOT_TOP,
    REASON_PRICE,
    AssetMeta,
    UniverseSessionResult,
)

# Fixed stage order. A name `<stage>:<detail>` is a breakdown of that stage and is listed right after it.
FUNNEL_STAGES = (
    "listings", "common_stock", "price_liquidity", "history", "atr_rank", "screening_profile", "setup_signal",
    "earnings_blocked", "earnings_uncovered", "earnings_clear", "capacity", "risk_halt", "accepted_order",
    "filled", "exited",
)
STATUS_ACTIVE = "active"
STATUS_DELISTED = "delisted"
STATUSES = (STATUS_ACTIVE, STATUS_DELISTED)

CAPACITY_REASONS = ("POSITION_ALREADY_OPEN", "MAX_OPEN_POSITIONS")
RISK_HALT_REASONS = ("DAILY_LOSS_LIMIT", "DRAWDOWN_LIMIT")
# Rejections that mean no order ever reached a session's market.
_NEVER_ORDERED_REASONS = ("UNKNOWN_SYMBOL", "NO_NEXT_SESSION", "ECONOMIC_EVENT_BLACKOUT")
_NOT_ORDERED = frozenset(CAPACITY_REASONS + RISK_HALT_REASONS + _NEVER_ORDERED_REASONS)

SUMMARY_PERCENTILES = (10, 25, 50, 75, 90)

# Plan section 4: slippage per side, and the multiple of it paid on stop exits.
BASE_SLIPPAGE_BPS = Decimal("10")
STRESS_SLIPPAGE_BPS = Decimal("20")
STOP_MULTIPLIER = Decimal("2")

# Plan section 7, development gate (trade and drawdown limits are the holdout gate's).
DEVELOPMENT_YEARS = (2021, 2022, 2023)
DEVELOPMENT_MIN_POSITIVE_YEARS = 2
DEVELOPMENT_MAX_TOP_STOCK_SHARE = Decimal("0.20")

DEFAULT_BLOCK = 20
DEFAULT_DRAWS = 2000
_MEAN_QUANTUM = Decimal("0.00000001")

Row = tuple[date, str, str]
Stage = tuple[str, Iterable[Row]]


# ---- funnel -------------------------------------------------------------------------------------

def listing_status(asset_meta: Mapping[str, AssetMeta], symbol: str) -> str:
    """`delisted` when the asset export marks the symbol inactive; a symbol not in the export is not
    known to be delisted and counts as `active`."""
    meta = asset_meta.get(symbol)
    return STATUS_DELISTED if meta is not None and meta.status == "inactive" else STATUS_ACTIVE


def _stage_key(name: str) -> tuple[int, str]:
    parent, _, detail = name.partition(":")
    if parent not in FUNNEL_STAGES or (":" in name and not detail):
        raise BacktestError(f"unknown funnel stage {name!r}; expected one of {FUNNEL_STAGES} or '<stage>:<detail>'")
    return FUNNEL_STAGES.index(parent), detail


def funnel_counts(stages: Sequence[Stage]) -> list[dict[str, Any]]:
    """Counts per stage, split by year and by active versus delisted, in the fixed stage order.

    Every fixed stage is listed; one the caller did not supply has `total: None` (not measured), which is
    not the same as zero. Breakdown stages (`<stage>:<detail>`) follow their stage, sorted by detail."""
    supplied: dict[str, Counter] = {}
    for name, rows in stages:
        _stage_key(name)
        if name in supplied:
            raise BacktestError(f"funnel stage {name!r} supplied more than once")
        counts: Counter = Counter()
        for day, symbol, status in rows:
            if status not in STATUSES:
                raise BacktestError(f"funnel row {symbol} {day} has status {status!r}; expected one of {STATUSES}")
            counts[(day.year, status)] += 1
        supplied[name] = counts
    out: list[dict[str, Any]] = []
    for name in sorted(set(FUNNEL_STAGES) | set(supplied), key=_stage_key):
        counts_or_none = supplied.get(name)
        if counts_or_none is None:
            out.append({"stage": name, "total": None, "by_year": {}, "by_status": {}, "by_year_status": {}})
            continue
        years = sorted({year for year, _ in counts_or_none})
        by_year_status = {year: {status: counts_or_none[(year, status)] for status in STATUSES} for year in years}
        out.append({
            "stage": name,
            "total": sum(counts_or_none.values()),
            "by_year": {year: sum(by_year_status[year].values()) for year in years},
            "by_status": {status: sum(by_year_status[year][status] for year in years) for status in STATUSES},
            "by_year_status": by_year_status,
        })
    return out


def _universe_rows(
    universe: Mapping[date, UniverseSessionResult], status_of: Callable[[str], str], removed_by: frozenset[str],
    asset_rules: bool,
) -> Iterator[Row]:
    """Listed (symbol, session) pairs not removed by any reason in `removed_by` or, with `asset_rules`, by
    any asset-export reason (every reason that is not a price, volume, history, rank or bar reason)."""
    bar_rules = {REASON_NO_BAR, REASON_PRICE, REASON_DOLLAR_VOLUME, REASON_HISTORY, REASON_NOT_TOP}
    for session in sorted(universe):
        result = universe[session]
        for symbol in result.eligible:
            yield session, symbol, status_of(symbol)
        for symbol, reasons in result.exclusions.items():
            if REASON_NO_BAR in reasons or removed_by.intersection(reasons):
                continue
            if asset_rules and any(reason not in bar_rules for reason in reasons):
                continue
            yield session, symbol, status_of(symbol)


def universe_stage_rows(
    universe: Mapping[date, UniverseSessionResult], status_of: Callable[[str], str],
) -> list[Stage]:
    """The `listings` .. `atr_rank` stages (survivors of each) from the screen's reason codes.

    Rows are lazy, so a full-market universe is counted without building them in memory; each iterator
    can be read once."""
    price = frozenset({REASON_PRICE, REASON_DOLLAR_VOLUME})
    history = price | {REASON_HISTORY}
    return [
        ("listings", _universe_rows(universe, status_of, frozenset(), False)),
        ("common_stock", _universe_rows(universe, status_of, frozenset(), True)),
        ("price_liquidity", _universe_rows(universe, status_of, price, True)),
        ("history", _universe_rows(universe, status_of, history, True)),
        ("atr_rank", _universe_rows(universe, status_of, history | {REASON_NOT_TOP}, True)),
    ]


def _safety_failures(reason_codes: Sequence[str]) -> list[str]:
    """Failed gate names from the scanner's shared safety reasons (`strategies/safety_gates.py`)."""
    failures: set[str] = set()
    for code in reason_codes:
        head, _, detail = code.partition(":")
        if head == "screener_gate_failed":
            failures.add(detail)
        elif head in ("stale_data", "insufficient_bar_history"):
            failures.add(head)
    return sorted(failures)


def scanner_stage_rows(
    universe: Mapping[date, UniverseSessionResult],
    evaluations: Iterable[tuple[date, str, Sequence[str]]], status_of: Callable[[str], str],
) -> list[Stage]:
    """The `screening_profile` .. `earnings_clear` stages from the scanner's `(session, symbol, reason_codes)`
    evaluations, restricted to symbols the universe screen kept that session.

    `screening_profile` counts survivors, with one `screening_profile:<gate>` breakdown per failed gate. A
    setup signal is an evaluation carrying a `setup:` code (or an earnings reason)."""
    eligible = {session: frozenset(result.eligible) for session, result in universe.items()}
    rows: dict[str, list[Row]] = {
        name: [] for name in
        ("screening_profile", "setup_signal", "earnings_blocked", "earnings_uncovered", "earnings_clear")
    }
    for session, symbol, codes in evaluations:
        if symbol not in eligible.get(session, frozenset()):
            continue
        row = (session, symbol, status_of(symbol))
        failures = _safety_failures(codes)
        if failures:
            for gate in failures:
                rows.setdefault(f"screening_profile:{gate}", []).append(row)
            continue
        rows["screening_profile"].append(row)
        blocked = REASON_EARNINGS_WINDOW in codes
        uncovered = REASON_EARNINGS_UNCOVERED in codes
        if not (blocked or uncovered or any(code.startswith("setup:") for code in codes)):
            continue
        rows["setup_signal"].append(row)
        rows["earnings_blocked" if blocked else "earnings_uncovered" if uncovered else "earnings_clear"].append(row)
    return list(rows.items())


def engine_stage_rows(
    result: BacktestResult, signals: Iterable[EntrySignal], status_of: Callable[[str], str],
) -> list[Stage]:
    """The `capacity` .. `exited` stages from the engine's rejections and fills, for the signals it was given.

    `capacity` and `risk_halt` count the signals each REMOVED; `accepted_order` the signals that reached the
    market (its `accepted_order:<reason>` breakdowns are those that then did not fill, such as
    LIMIT_NOT_FILLED); `filled` the entries; `exited` the entries later closed in full."""
    reason_of = {row["signal_id"]: row["reason"] for row in result.rejected_entries}
    buys = {fill.order_id: fill for fill in result.fills if fill.side == "BUY"}
    sold: dict[str | None, Decimal] = {}
    for fill in result.fills:
        if fill.side == "SELL":
            sold[fill.position_id] = sold.get(fill.position_id, Decimal(0)) + fill.quantity
    rows: dict[str, list[Row]] = {name: [] for name in FUNNEL_STAGES[FUNNEL_STAGES.index("capacity"):]}

    def add(name: str, row: Row) -> None:
        rows.setdefault(name, []).append(row)

    for signal in sorted(signals, key=lambda s: (s.generated_after_session, s.symbol, s.signal_id)):
        row = (signal.generated_after_session, signal.symbol, status_of(signal.symbol))
        reason = reason_of.get(signal.signal_id)
        if reason in CAPACITY_REASONS:
            add("capacity", row)
            add(f"capacity:{reason}", row)
        elif reason in RISK_HALT_REASONS:
            add("risk_halt", row)
            add(f"risk_halt:{reason}", row)
        if reason in _NOT_ORDERED:
            continue
        add("accepted_order", row)
        if reason is not None:
            add(f"accepted_order:{reason}", row)
        buy = buys.get(f"bt-order-{signal.signal_id}")
        if buy is None:
            continue
        add("filled", row)
        if sold.get(buy.position_id, Decimal(0)) >= buy.quantity:
            add("exited", row)
    return list(rows.items())


def limit_fill_summary(result: BacktestResult) -> dict[str, Any]:
    """Orders that reached the market, how many filled, and the LIMIT_NOT_FILLED rate among them."""
    unfilled = Counter(
        row["reason"] for row in result.rejected_entries if row["reason"] not in _NOT_ORDERED
    )
    filled = sum(1 for fill in result.fills if fill.side == "BUY")
    orders = filled + sum(unfilled.values())
    missed = unfilled["LIMIT_NOT_FILLED"]
    return {
        "orders": orders, "filled": filled, "limit_not_filled": missed,
        "limit_not_filled_rate": (Decimal(missed) / orders).quantize(METRIC_QUANTUM) if orders else None,
    }


# ---- trades -------------------------------------------------------------------------------------

def _trades(result: BacktestResult) -> tuple[tuple[Trade, ...], tuple[dict, ...]]:
    return _reconstruct_trades(result.fills, tuple(state.market_date for state in result.daily_states))


def _expectancy(trades: Sequence[Trade]) -> Decimal | None:
    return sum((t.realized_pnl for t in trades), Decimal(0)) / len(trades) if trades else None


def _raw_price(fill: BacktestFill) -> Decimal:
    """The price before slippage (a BUY pays more than it, a SELL receives less)."""
    per_share = fill.slippage / fill.quantity
    return fill.fill_price - per_share if fill.side == "BUY" else fill.fill_price + per_share


def _excursion(
    series: Sequence[HistoricalBar], buy: BacktestFill, sell: BacktestFill, atr_period: int,
) -> tuple[Decimal | None, Decimal | None, Decimal | None]:
    """(ATR at entry, MAE, MFE), the excursions in that ATR. None when the bars cannot give them.

    ATR uses only bars before the entry session (the engine's own information set). The entry session's
    range counts, except that after an intraday limit fill its high may have preceded the fill, so only
    its close counts upwards. On the exit session only the open and the exit price count: the rest of the
    range can lie after the exit."""
    prior = [bar for bar in series if bar.session_date < buy.market_date]
    atr = average_true_range(
        [OHLCBar(session_date=b.session_date, high=b.high, low=b.low, close=b.close) for b in prior],
        period=atr_period,
    )
    held = [bar for bar in series if buy.market_date <= bar.session_date <= sell.market_date]
    if atr is None or atr <= 0 or not held or held[0].session_date != buy.market_date:
        return None, None, None
    entry = buy.fill_price
    lows, highs = [entry, _raw_price(sell)], [entry, _raw_price(sell)]
    for bar in held:
        if bar.session_date == sell.market_date:
            lows.append(bar.open)
            highs.append(bar.open)
            continue
        lows.append(bar.low)
        intraday_entry = bar.session_date == buy.market_date and bar.open > _raw_price(buy)
        highs.append(bar.close if intraday_entry else bar.high)
    return (
        atr,
        ((entry - min(lows)) / atr).quantize(METRIC_QUANTUM),
        ((max(highs) - entry) / atr).quantize(METRIC_QUANTUM),
    )


def _percentiles(values: Sequence[Decimal]) -> dict[str, Decimal | None]:
    return {f"p{pct}": percentile(values, pct) for pct in SUMMARY_PERCENTILES}


def trade_excursions(
    result: BacktestResult, bars: Mapping[str, Sequence[HistoricalBar]], *, atr_period: int = 14,
) -> dict[str, Any]:
    """Per completed trade MAE and MFE (non-negative, in ATR at entry), holding sessions and exit reason,
    with nearest-rank summary percentiles and attribution by exit reason. Pass the bars the run loaded,
    warm-up included, so the ATR is the one the engine sized with."""
    ordered = {symbol: sorted(rows, key=lambda bar: bar.session_date) for symbol, rows in bars.items()}
    buys = {(f.symbol, f.market_date): f for f in result.fills if f.side == "BUY"}
    sells = {(f.symbol, f.market_date, f.exit_reason): f for f in result.fills if f.side == "SELL"}
    rows: list[dict[str, Any]] = []
    for trade in sorted(_trades(result)[0], key=lambda t: (t.entry_date, t.symbol)):
        atr, mae, mfe = _excursion(
            ordered.get(trade.symbol, ()), buys[(trade.symbol, trade.entry_date)],
            sells[(trade.symbol, trade.exit_date, trade.exit_reason)], atr_period,
        )
        rows.append({
            "symbol": trade.symbol, "entry_date": trade.entry_date, "exit_date": trade.exit_date,
            "exit_reason": EXIT_REASON_LABELS.get(trade.exit_reason or "", trade.exit_reason or "UNKNOWN"),
            "holding_sessions": trade.holding_sessions, "atr_at_entry": atr, "mae_atr": mae, "mfe_atr": mfe,
            "realized_pnl": trade.realized_pnl,
        })
    by_reason: dict[str, dict[str, Any]] = {}
    for reason in sorted({row["exit_reason"] for row in rows}):
        group = [row for row in rows if row["exit_reason"] == reason]
        by_reason[reason] = {
            "trades": len(group),
            "net_pnl": sum((row["realized_pnl"] for row in group), Decimal(0)),
            "median_mae_atr": percentile([r["mae_atr"] for r in group if r["mae_atr"] is not None], 50),
            "median_mfe_atr": percentile([r["mfe_atr"] for r in group if r["mfe_atr"] is not None], 50),
        }
    measured = [row for row in rows if row["mae_atr"] is not None]
    return {
        "trades": rows,
        "summary": {
            "trades": len(rows), "trades_measured": len(measured),
            "mae_atr": _percentiles([row["mae_atr"] for row in measured]),
            "mfe_atr": _percentiles([row["mfe_atr"] for row in measured]),
            "holding_sessions": _percentiles([Decimal(row["holding_sessions"]) for row in rows]),
            "by_exit_reason": by_reason,
        },
    }


def drawdown_breaches(result: BacktestResult) -> list[dict[str, Any]]:
    """Each drawdown-breach session with the positions carried into it."""
    trades, open_lots = _trades(result)
    out = []
    for session in result.drawdown_breach_sessions:
        held = {t.symbol for t in trades if t.entry_date < session <= t.exit_date}
        held.update(lot["symbol"] for lot in open_lots if lot["entry_date"] < session)
        out.append({"session": session, "open_symbols": sorted(held)})
    return out


# ---- exposure and slices ------------------------------------------------------------------------

def exposure_metrics(result: BacktestResult) -> dict[str, Any]:
    """Exposure and capital use over the run's sessions.

    `average_gross_exposure` is the mean of market value over equity at each close; `time_in_market` the
    fraction of sessions on which a position was held at any time; `turnover_per_year` bought plus sold
    notional over average equity, per 252 sessions; `return_on_invested_capital` the whole-run net profit
    (ending minus initial equity, not annualised) over the average market value."""
    states = result.daily_states
    if not states:
        raise BacktestError("exposure metrics need at least one daily state")
    count = len(states)
    invested = [state.equity - state.cash for state in states]
    average_invested = sum(invested, Decimal(0)) / count
    average_equity = sum((state.equity for state in states), Decimal(0)) / count
    gross = sum(
        (value / state.equity for value, state in zip(invested, states) if state.equity > 0), Decimal(0),
    ) / count
    trades, open_lots = _trades(result)
    spans = [(t.entry_date, t.exit_date) for t in trades]
    spans += [(lot["entry_date"], states[-1].market_date) for lot in open_lots]
    held = sum(1 for state in states if any(start <= state.market_date <= end for start, end in spans))
    notional = sum((fill.fill_price * fill.quantity for fill in result.fills), Decimal(0))
    profit = states[-1].equity - result.metrics["initial_equity"]
    return {
        "sessions": count,
        "average_gross_exposure": gross.quantize(METRIC_QUANTUM),
        "time_in_market": (Decimal(held) / count).quantize(METRIC_QUANTUM),
        "turnover_per_year": (
            notional / average_equity * TRADING_DAYS_PER_YEAR / count
        ).quantize(METRIC_QUANTUM) if average_equity > 0 else None,
        "average_invested_capital": average_invested.quantize(METRIC_QUANTUM),
        "return_on_invested_capital": (
            (profit / average_invested).quantize(METRIC_QUANTUM) if average_invested > 0 else None
        ),
    }


def per_year_metrics(result: BacktestResult) -> dict[int, dict[str, Any]]:
    """Trades, expectancy, net P/L and Sharpe per calendar year. A session's return (against the previous
    session's close) belongs to the session's year."""
    states = result.daily_states
    returns = daily_returns(equity_curve(result))
    if len(returns) != max(len(states) - 1, 0):
        raise BacktestError("per-year metrics need positive equity on every session")
    trades = _trades(result)[0]
    out: dict[int, dict[str, Any]] = {}
    for year in sorted({s.market_date.year for s in states} | {t.exit_date.year for t in trades}):
        in_year = [t for t in trades if t.exit_date.year == year]
        out[year] = {
            "trades": len(in_year),
            "expectancy": _expectancy(in_year),
            "net_pnl": sum((t.realized_pnl for t in in_year), Decimal(0)),
            "sharpe": sharpe_ratio([r for r, s in zip(returns, states[1:]) if s.market_date.year == year]),
        }
    return out


def concentration(
    result: BacktestResult, sector_of: Mapping[str, str] | Callable[[str], str | None] | None = None,
) -> dict[str, Any]:
    """Share of the completed trades' net profit by top stock, top five stocks, sector and year.

    Shares are None when net profit is not positive (a share of a loss has no meaning)."""
    trades = _trades(result)[0]
    total = sum((t.realized_pnl for t in trades), Decimal(0))

    def share(value: Decimal) -> Decimal | None:
        return (value / total).quantize(METRIC_QUANTUM) if total > 0 else None

    def grouped(key: Callable[[Trade], Any]) -> dict[Any, Decimal]:
        sums: dict[Any, Decimal] = {}
        for trade in trades:
            sums[key(trade)] = sums.get(key(trade), Decimal(0)) + trade.realized_pnl
        return dict(sorted(sums.items()))

    def table(sums: Mapping[Any, Decimal]) -> dict[Any, dict[str, Any]]:
        return {name: {"net_pnl": value, "share": share(value)} for name, value in sums.items()}

    ranked = sorted(grouped(lambda t: t.symbol).items(), key=lambda item: (-item[1], item[0]))
    by_sector = None
    if sector_of is not None:
        lookup = sector_of.get if isinstance(sector_of, Mapping) else sector_of
        by_sector = table(grouped(lambda t: lookup(t.symbol) or "unknown"))
    return {
        "net_profit": total,
        "top_stock": ranked[0][0] if ranked else None,
        "top_stock_share": share(ranked[0][1]) if ranked else None,
        "top_5_share": share(sum((value for _, value in ranked[:5]), Decimal(0))) if ranked else None,
        "by_sector": by_sector,
        "by_year": table(grouped(lambda t: t.exit_date.year)),
    }


# ---- block bootstrap ----------------------------------------------------------------------------

def _resampled_sums(
    columns: Sequence[Sequence[Decimal]], block: int, draws: int, seed: int,
) -> list[list[Decimal]]:
    """Circular moving-block resampling: for each draw, the column sums over blocks of consecutive rows
    drawn until the sample is as long as the original. Block sums come from prefix sums."""
    count = len(columns[0])
    size = min(block, count)
    prefixes = []
    for column in columns:
        prefix = [Decimal(0)]
        for value in [*column, *column[:size]]:
            prefix.append(prefix[-1] + value)
        prefixes.append(prefix)
    # `Random.random` is the one generator method Python guarantees to reproduce across versions.
    rng = random.Random(seed)
    samples = []
    for _ in range(draws):
        totals = [Decimal(0)] * len(columns)
        remaining = count
        while remaining > 0:
            start = int(rng.random() * count)
            length = min(size, remaining)
            for index, prefix in enumerate(prefixes):
                totals[index] += prefix[start + length] - prefix[start]
            remaining -= length
        samples.append(totals)
    return samples


def _check_bootstrap(block: int, draws: int) -> None:
    if block < 1 or draws < 1:
        raise BacktestError("bootstrap block and draws must be at least 1")


def _interval(values: Sequence[Decimal], quantum: Decimal) -> dict[str, Decimal] | None:
    """The 90% percentile interval (5th and 95th, nearest rank)."""
    low, high = percentile(values, 5), percentile(values, 95)
    if low is None or high is None:
        return None
    return {"low": low.quantize(quantum), "high": high.quantize(quantum)}


def block_bootstrap(
    daily_returns: Sequence[Decimal], block: int = DEFAULT_BLOCK, draws: int = DEFAULT_DRAWS, *, seed: int,
) -> dict[str, Any]:
    """90% intervals for the mean daily return and the annualised Sharpe (`sharpe_ratio`'s definition).
    Deterministic for a seed. Intervals are None with fewer than two returns."""
    _check_bootstrap(block, draws)
    count = len(daily_returns)
    means: list[Decimal] = []
    sharpes: list[Decimal] = []
    if count >= 2:
        with localcontext() as ctx:
            ctx.prec = 80  # sums of squares stay exact, so a constant sample has exactly zero variance
            columns = (list(daily_returns), [value * value for value in daily_returns])
            annualise = Decimal(TRADING_DAYS_PER_YEAR).sqrt()
            for total, squares in _resampled_sums(columns, block, draws, seed):
                means.append(total / count)
                variance = (count * squares - total * total) / (Decimal(count) * (count - 1))
                if variance > 0:
                    sharpes.append(total / count / variance.sqrt() * annualise)
    return {
        "observations": count, "block": block, "draws": draws, "seed": seed,
        "mean_daily_return": _interval(means, _MEAN_QUANTUM),
        "sharpe": _interval(sharpes, METRIC_QUANTUM),
    }


def trade_expectancy_bootstrap(
    result: BacktestResult, block: int = DEFAULT_BLOCK, draws: int = DEFAULT_DRAWS, *, seed: int,
) -> dict[str, Any]:
    """90% interval for trade expectancy, resampling blocks of consecutive SESSIONS, so trades entered
    together (and in neighbouring sessions) stay together."""
    _check_bootstrap(block, draws)
    trades = _trades(result)[0]
    sessions = [state.market_date for state in result.daily_states]
    by_day: dict[date, list[Decimal]] = {day: [] for day in sessions}
    for trade in trades:
        by_day[trade.entry_date].append(trade.realized_pnl)
    expectancies: list[Decimal] = []
    if len(trades) >= 2:
        columns = (
            [sum(by_day[day], Decimal(0)) for day in sessions],
            [Decimal(len(by_day[day])) for day in sessions],
        )
        expectancies = [
            total / number for total, number in _resampled_sums(columns, block, draws, seed) if number > 0
        ]
    return {
        "trades": len(trades), "sessions": len(sessions), "block": block, "draws": draws, "seed": seed,
        "expectancy": _interval(expectancies, METRIC_QUANTUM),
    }


def diagnostics_block(
    result: BacktestResult, bars: Mapping[str, Sequence[HistoricalBar]], *, seed: int, entry_order: str,
    sector_of: Mapping[str, str] | Callable[[str], str | None] | None = None,
) -> dict[str, Any]:
    """One labelled entry of the report's `diagnostics` section, from one engine result. The caller adds
    `funnel` (`funnel_counts`) and `gate` (`evaluate_development_gate`) when it has them. Per-trade rows
    are left out; `trade_excursions` returns them."""
    return {
        "entry_order": entry_order,
        "limit_fill": limit_fill_summary(result),
        "excursions": trade_excursions(result, bars)["summary"],
        "exposure": exposure_metrics(result),
        "per_year": per_year_metrics(result),
        "concentration": concentration(result, sector_of),
        "bootstrap": block_bootstrap(daily_returns(equity_curve(result)), seed=seed),
        "expectancy_bootstrap": trade_expectancy_bootstrap(result, seed=seed),
        "drawdown_breaches": drawdown_breaches(result),
    }


# ---- costs and the development gate -------------------------------------------------------------

def cost_stress(base: BacktestConfiguration) -> dict[str, BacktestConfiguration]:
    """`base` under the plan's two cost levels: 10 bps per side with 20 on stop exits, and the stressed
    20 / 40. Every other option (including `entry_slippage_on_clamped_limit`) is inherited from `base`."""
    return {
        "base": replace(base, slippage_bps=BASE_SLIPPAGE_BPS, stop_slippage_multiplier=STOP_MULTIPLIER),
        "stress": replace(base, slippage_bps=STRESS_SLIPPAGE_BPS, stop_slippage_multiplier=STOP_MULTIPLIER),
    }


def evaluate_development_gate(
    *, label: str, trades: int, expectancy: Decimal | None,
    per_year_expectancy: Mapping[int, Decimal | None], stress_expectancy: Decimal | None,
    sharpe: Decimal | None, random_p95_sharpe: Decimal | None, top_stock_share: Decimal | None,
    max_drawdown: Decimal | None, missing_position_bars: int | None,
) -> GateResult:
    """The plan section 7 development gate for one variant (`label`, carried as `GateResult.setup`).

    Fail-closed like `evaluate_gate`: any missing value fails its check, so a variant with no net profit
    (no `top_stock_share`) or a year without trades does not pass on absence. `max_drawdown` may be the
    engine's non-positive fraction or a magnitude."""
    years = {year: per_year_expectancy.get(year) for year in DEVELOPMENT_YEARS}
    positive_years = sum(1 for value in years.values() if value is not None and value > 0)
    checks = (
        GateCheck("min_trades", trades >= GATE_MIN_TRADES, trades, GATE_MIN_TRADES),
        GateCheck("positive_expectancy", expectancy is not None and expectancy > 0, expectancy, Decimal(0)),
        GateCheck(
            "positive_expectancy_years", positive_years >= DEVELOPMENT_MIN_POSITIVE_YEARS, years,
            DEVELOPMENT_MIN_POSITIVE_YEARS,
        ),
        GateCheck(
            "positive_expectancy_stress_costs", stress_expectancy is not None and stress_expectancy > 0,
            stress_expectancy, Decimal(0),
        ),
        GateCheck(
            "sharpe_above_random_p95",
            sharpe is not None and random_p95_sharpe is not None and sharpe > random_p95_sharpe,
            sharpe, random_p95_sharpe,
        ),
        GateCheck(
            "top_stock_concentration",
            top_stock_share is not None and top_stock_share <= DEVELOPMENT_MAX_TOP_STOCK_SHARE,
            top_stock_share, DEVELOPMENT_MAX_TOP_STOCK_SHARE,
        ),
        GateCheck(
            "max_drawdown", max_drawdown is not None and abs(max_drawdown) <= GATE_MAX_DRAWDOWN,
            None if max_drawdown is None else abs(max_drawdown), GATE_MAX_DRAWDOWN,
        ),
        GateCheck(
            "no_stale_position_marks", missing_position_bars is not None and missing_position_bars == 0,
            missing_position_bars, 0,
        ),
    )
    return GateResult(setup=label, passed=all(check.passed for check in checks), checks=checks)
