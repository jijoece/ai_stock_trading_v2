"""Point-in-time volatility universe screen for the volatile-swing strategy.

Implements docs/volatile-swing-plan.md section 4.1. For one session it decides which
symbols are eligible using only bars dated on or before that session, ranks the
survivors by ATR(14) / close, and keeps the top fraction. Every exclusion carries a
stable reason code.

Rules, in order (all must hold):

1. US common stock per the operator's Alpaca asset export (decision D24). A symbol
   absent from the export, or whose rows disagree, is excluded fail-closed.
2. Close >= `min_price`.
3. 20-session average of close x volume >= `min_dollar_volume`.
4. At least `min_history` sessions of bars.
5. ATR(14) / close in the top `top_fraction` of the symbols passing 1-4:
   cutoff = ceil(top_fraction * N), at least 1 when N > 0; ties break by symbol.

ATR is Wilder ATR from `analysis.indicators.average_true_range`, computed over the
trailing `ATR_WINDOW_BARS` bars so every session costs the same regardless of how
much history exists. It uses no bar after the session.

Price basis. Rules 2 and 3 are dollar thresholds on what the session actually
traded at. Split-adjusted history is not point-in-time for them: a split after
the session rescales that session's close by a factor nobody knew yet (a stock
at $2 that later reverse-splits 1:10 reads $20). Backtests and the daily
candidates (whose split adjustment applies every split known at fetch time,
which can postdate the session) therefore pass the unadjusted bars as
`price_bars_by_symbol`; rules 2 and 3 read only those, while history, ATR and
the signals keep the adjusted bars. Without them the adjusted bars are used for
every rule.

`raw_closes` (volatile-swing v2 plan V7) gives the price floor alone its basis: symbol -> session ->
unadjusted close. When given, rule 2 reads it instead of any bar close, and a symbol with no raw close
for the session is excluded as `no_bar`.

No broker, model, scheduler or network import lives here.
"""
from __future__ import annotations

import csv
import math
import re
from bisect import bisect_right
from collections.abc import Collection, Iterable, Mapping
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from pathlib import Path

from ..analysis.indicators import IndicatorError, OHLCBar, average_true_range
from .models import BacktestError, HistoricalBar

ATR_PERIOD = 14
ATR_WINDOW_BARS = 60  # Wilder warm-up: the seed's weight decays by (13/14)^46 (~3%)
DOLLAR_VOLUME_SESSIONS = 20

# Stable reason codes. Never rename: reports and tests key on them.
REASON_UNKNOWN_ASSET = "unknown_asset"
REASON_AMBIGUOUS_ASSET = "ambiguous_asset_rows"
REASON_NOT_US_EQUITY = "not_us_equity_class"
REASON_EXCHANGE = "unsupported_exchange"
REASON_STATUS = "unsupported_status"
REASON_NON_COMMON_NAME = "non_common_stock_name"
REASON_NON_TICKER_SYMBOL = "non_ticker_symbol"
REASON_NO_BAR = "no_bar"
REASON_PRICE = "price_below_minimum"
REASON_DOLLAR_VOLUME = "dollar_volume_below_minimum"
REASON_HISTORY = "insufficient_history"
REASON_NOT_TOP = "not_top_volatility"

ALLOWED_EXCHANGES = frozenset({"NASDAQ", "NYSE", "AMEX"})  # OTC, ARCA, BATS, TXSE excluded
ALLOWED_STATUSES = frozenset({"active", "inactive"})  # inactive = delisted, kept for survivorship

# Alpaca has no ETF/ETN/ADR flag, so non-common securities are caught by name.
# Conservative on purpose: a false exclusion costs a symbol, a false inclusion
# contaminates the research universe.
_NON_COMMON_NAME = re.compile(
    r"\b(?:etf|etfs|etn|etns|fund|funds|trust|proshares|direxion|[23]x|ultra|ultrapro|ultrashort"
    r"|leveraged|inverse|adr|adrs|ads|depositary|warrants?|rights?|units?|notes?|preferred"
    r"|debentures?|contra|certificates?|cert|bonds?)\b",
    re.IGNORECASE,
)

# SPACs (blank-check shells) trade near trust value and often keep an "active" listing after they
# stop trading (BOWN last traded 2026-07-07), so they are not common stock for this strategy.
_SPAC_NAME = re.compile(
    r"\bacquisitions?\s+(?:corp|corporation|co|company|inc|limited|ltd)\b|\bblank\s+check\b",
    re.IGNORECASE,
)

# An exchange ticker: 1-5 capitals, optionally a one- or two-letter class suffix (BRK.B).
# Alpaca's inactive export also holds CUSIP-style placeholders (004ESC018, 016CVR029)
# for escrow and CVR entries; the bars API rejects them, so they never enter the universe.
_TICKER_SYMBOL = re.compile(r"[A-Z]{1,5}(?:\.[A-Z]{1,2})?")


@dataclass(frozen=True)
class AssetMeta:
    """One symbol's row from the operator's Alpaca asset export."""

    symbol: str
    name: str
    exchange: str
    status: str
    asset_class: str = "us_equity"
    captured_at: str = ""
    ambiguous: bool = False  # the export holds conflicting rows for this symbol


def asset_exclusions(meta: AssetMeta | None) -> tuple[str, ...]:
    """Reason codes keeping `meta` out of the US-common-stock universe (empty = eligible)."""
    if meta is None:
        return (REASON_UNKNOWN_ASSET,)
    if meta.ambiguous:
        return (REASON_AMBIGUOUS_ASSET,)
    if not _TICKER_SYMBOL.fullmatch(meta.symbol):
        return (REASON_NON_TICKER_SYMBOL,)
    reasons: list[str] = []
    if meta.asset_class.strip().lower() != "us_equity":
        reasons.append(REASON_NOT_US_EQUITY)
    if meta.exchange.strip().upper() not in ALLOWED_EXCHANGES:
        reasons.append(REASON_EXCHANGE)
    if meta.status.strip().lower() not in ALLOWED_STATUSES:
        reasons.append(REASON_STATUS)
    if _NON_COMMON_NAME.search(meta.name) or _SPAC_NAME.search(meta.name):
        reasons.append(REASON_NON_COMMON_NAME)
    return tuple(reasons)


_ASSET_COLUMNS = ("symbol", "name", "exchange", "status", "class", "captured_at")


def load_asset_meta(path: Path | str) -> dict[str, AssetMeta]:
    """Read the operator's asset export (data/alpaca-assets.csv format).

    A symbol may appear in several rows (active and inactive). It is kept when every
    row agrees on eligibility and marked `ambiguous` when they disagree.
    """
    source = Path(path)
    try:
        with source.open(newline="", encoding="utf-8") as handle:
            reader = csv.DictReader(handle)
            missing = [c for c in _ASSET_COLUMNS if c not in (reader.fieldnames or ())]
            if missing:
                raise BacktestError(f"asset export {source} lacks columns {missing}")
            rows = list(reader)
    except OSError as exc:
        raise BacktestError(f"cannot read asset export {source}: {type(exc).__name__}") from None
    grouped: dict[str, list[AssetMeta]] = {}
    for row in rows:
        symbol = (row["symbol"] or "").strip().upper()
        if not symbol:
            continue
        grouped.setdefault(symbol, []).append(AssetMeta(
            symbol=symbol, name=(row["name"] or "").strip(),
            exchange=(row["exchange"] or "").strip().upper(),
            status=(row["status"] or "").strip().lower(),
            asset_class=(row["class"] or "").strip().lower(),
            captured_at=(row["captured_at"] or "").strip(),
        ))
    result: dict[str, AssetMeta] = {}
    for symbol in sorted(grouped):
        metas = sorted(grouped[symbol], key=lambda m: (m.status, m.name, m.exchange))
        verdicts = {bool(asset_exclusions(m)) for m in metas}
        first = metas[0]
        if len(verdicts) > 1:
            first = AssetMeta(**{**first.__dict__, "ambiguous": True})
        result[symbol] = first
    return result


@dataclass(frozen=True)
class UniverseSessionResult:
    """Screen outcome for one session.

    `eligible` is ranked by ATR% descending (ties by symbol). `ranks` covers every
    symbol that passed rules 1-4 (rank 1 = most volatile), so a report can see how
    close an excluded symbol came. `exclusions` maps each other symbol to its reasons.
    """

    session: date
    eligible: tuple[str, ...]
    ranks: Mapping[str, int]
    exclusions: Mapping[str, tuple[str, ...]]


_Prepared = dict[str, tuple[tuple[HistoricalBar, ...], list[date]]]


def _prepare(bars_by_symbol: Mapping[str, Iterable[HistoricalBar]]) -> _Prepared:
    prepared: _Prepared = {}
    for symbol in sorted(bars_by_symbol):
        ordered = tuple(sorted(bars_by_symbol[symbol], key=lambda b: b.session_date))
        dates = [b.session_date for b in ordered]
        if len(set(dates)) != len(dates):
            raise BacktestError(f"{symbol}: duplicate bar session dates")
        prepared[symbol] = (ordered, dates)
    return prepared


def _validate(min_price: Decimal, min_dollar_volume: Decimal, min_history: int, top_fraction: Decimal) -> None:
    if min_price <= 0 or min_dollar_volume <= 0:
        raise BacktestError("min_price and min_dollar_volume must be positive")
    if type(min_history) is not int or min_history <= 0:
        raise BacktestError("min_history must be a positive integer")
    if not (Decimal("0") < top_fraction <= Decimal("1")):
        raise BacktestError("top_fraction must be in (0, 1]")


def _atr_fraction(window: tuple[HistoricalBar, ...]) -> Decimal | None:
    try:
        atr = average_true_range(
            [OHLCBar(session_date=b.session_date, high=b.high, low=b.low, close=b.close) for b in window],
            period=ATR_PERIOD,
        )
    except IndicatorError:
        return None
    if atr is None:
        return None
    return atr / window[-1].close


def _screen_prepared(
    session: date, prepared: _Prepared, asset_meta: Mapping[str, AssetMeta], *,
    min_price: Decimal, min_dollar_volume: Decimal, min_history: int, top_fraction: Decimal,
    price_prepared: _Prepared | None = None,
    raw_closes: Mapping[str, Mapping[date, Decimal]] | None = None,
) -> UniverseSessionResult:
    exclusions: dict[str, tuple[str, ...]] = {}
    candidates: list[tuple[Decimal, str]] = []
    for symbol, (bars, dates) in prepared.items():
        count = bisect_right(dates, session)  # bars dated <= session; later bars never read
        if count == 0 or dates[count - 1] != session:
            exclusions[symbol] = (REASON_NO_BAR,)
            continue
        # Rules 2 and 3 read the unadjusted bars when given (see "Price basis" above).
        price_bars, price_count = bars, count
        if price_prepared is not None:
            price_bars, price_dates = price_prepared.get(symbol, ((), []))
            price_count = bisect_right(price_dates, session)
            if price_count == 0 or price_dates[price_count - 1] != session:
                exclusions[symbol] = (REASON_NO_BAR,)
                continue
        floor_close = price_bars[price_count - 1].close
        if raw_closes is not None:
            raw_close = raw_closes.get(symbol, {}).get(session)
            if raw_close is None:
                exclusions[symbol] = (REASON_NO_BAR,)
                continue
            floor_close = raw_close
        reasons = list(asset_exclusions(asset_meta.get(symbol)))
        if floor_close < min_price:
            reasons.append(REASON_PRICE)
        if count < min_history or price_count < DOLLAR_VOLUME_SESSIONS:
            reasons.append(REASON_HISTORY)
        else:
            recent = price_bars[price_count - DOLLAR_VOLUME_SESSIONS:price_count]
            average = sum((b.close * b.volume for b in recent), Decimal("0")) / Decimal(DOLLAR_VOLUME_SESSIONS)
            if average < min_dollar_volume:
                reasons.append(REASON_DOLLAR_VOLUME)
        if reasons:
            exclusions[symbol] = tuple(reasons)
            continue
        fraction = _atr_fraction(bars[max(0, count - ATR_WINDOW_BARS):count])
        if fraction is None:
            exclusions[symbol] = (REASON_HISTORY,)
            continue
        candidates.append((fraction, symbol))
    candidates.sort(key=lambda item: (-item[0], item[1]))
    cutoff = math.ceil(top_fraction * len(candidates)) if candidates else 0
    cutoff = max(cutoff, 1) if candidates else 0
    ranks = {symbol: position for position, (_, symbol) in enumerate(candidates, start=1)}
    eligible = tuple(symbol for _, symbol in candidates[:cutoff])
    for _, symbol in candidates[cutoff:]:
        exclusions[symbol] = (REASON_NOT_TOP,)
    return UniverseSessionResult(
        session=session, eligible=eligible, ranks=ranks,
        exclusions={symbol: exclusions[symbol] for symbol in sorted(exclusions)},
    )


def screen_session(
    session: date, bars_by_symbol: Mapping[str, tuple[HistoricalBar, ...]],
    asset_meta: Mapping[str, AssetMeta], *,
    min_price: Decimal = Decimal("10"), min_dollar_volume: Decimal = Decimal("25000000"),
    min_history: int = 220, top_fraction: Decimal = Decimal("0.20"),
    price_bars_by_symbol: Mapping[str, tuple[HistoricalBar, ...]] | None = None,
    raw_closes: Mapping[str, Mapping[date, Decimal]] | None = None,
) -> UniverseSessionResult:
    """Screen one session. Reads only bars dated on or before `session`. `price_bars_by_symbol` (unadjusted)
    is the basis of the price and dollar-volume rules when given; `raw_closes` of the price floor alone."""
    _validate(min_price, min_dollar_volume, min_history, top_fraction)
    return _screen_prepared(
        session, _prepare(bars_by_symbol), asset_meta, min_price=min_price,
        min_dollar_volume=min_dollar_volume, min_history=min_history, top_fraction=top_fraction,
        price_prepared=None if price_bars_by_symbol is None else _prepare(price_bars_by_symbol),
        raw_closes=raw_closes,
    )


def screen_universe(
    sessions: Iterable[date], bars_by_symbol: Mapping[str, tuple[HistoricalBar, ...]],
    asset_meta: Mapping[str, AssetMeta], *,
    min_price: Decimal = Decimal("10"), min_dollar_volume: Decimal = Decimal("25000000"),
    min_history: int = 220, top_fraction: Decimal = Decimal("0.20"),
    price_bars_by_symbol: Mapping[str, tuple[HistoricalBar, ...]] | None = None,
    raw_closes: Mapping[str, Mapping[date, Decimal]] | None = None,
) -> dict[date, UniverseSessionResult]:
    """Screen every session in `sessions`; bars are sorted once, not per session. `price_bars_by_symbol`
    (unadjusted) is the basis of the price and dollar-volume rules when given; `raw_closes` of the price
    floor alone."""
    _validate(min_price, min_dollar_volume, min_history, top_fraction)
    prepared = _prepare(bars_by_symbol)
    price_prepared = None if price_bars_by_symbol is None else _prepare(price_bars_by_symbol)
    return {
        session: _screen_prepared(
            session, prepared, asset_meta, min_price=min_price,
            min_dollar_volume=min_dollar_volume, min_history=min_history, top_fraction=top_fraction,
            price_prepared=price_prepared, raw_closes=raw_closes,
        )
        for session in sorted(set(sessions))
    }


# -- inactive-asset coverage probe (offline parts) ------------------------------------------
# Operator-run: docs/runbooks/strategy-backtesting.md "Probe inactive-asset coverage".


def inactive_common_stock_candidates(asset_meta: Mapping[str, AssetMeta]) -> tuple[str, ...]:
    """Sorted symbols the export marks inactive that pass the common-stock name/exchange rules."""
    return tuple(
        symbol for symbol in sorted(asset_meta)
        if asset_meta[symbol].status == "inactive" and not asset_exclusions(asset_meta[symbol])
    )


def summarize_inactive_coverage(
    candidates: Collection[str], coverage: Mapping[str, Mapping[str, object]],
    *, start: date, end: date,
) -> dict[str, object]:
    """Count candidates whose fetched bars overlap [start, end].

    `coverage[symbol]` is `{"bars": int, "first": iso-date | None, "last": iso-date | None}`;
    a candidate absent from `coverage` was not probed and counts as `not_probed`.
    """
    with_bars = no_bars = not_probed = 0
    for symbol in sorted(candidates):
        record = coverage.get(symbol)
        if record is None:
            not_probed += 1
            continue
        first, last = record.get("first"), record.get("last")
        in_window = (
            bool(record.get("bars")) and isinstance(first, str) and isinstance(last, str)
            and date.fromisoformat(first) <= end and date.fromisoformat(last) >= start
        )
        if in_window:
            with_bars += 1
        else:
            no_bars += 1
    probed = with_bars + no_bars
    return {
        "window": [start.isoformat(), end.isoformat()],
        "candidates": len(candidates),
        "probed": probed,
        "not_probed": not_probed,
        "with_bars_in_window": with_bars,
        "without_bars_in_window": no_bars,
        "coverage_fraction": (f"{Decimal(with_bars) / Decimal(probed):.4f}" if probed else None),
    }
