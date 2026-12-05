"""Earnings report dates from SEC Form 8-K Item 2.02 filings, for volatile_swing's earnings guard.

The guard (volatile-swing plan D10) only needs report dates: no EPS, no release timing. The intraday-gap
builder (`earnings_export`) needs FMP's free plan for EPS, which covers about a year, so it cannot cover a
2018-onward backtest. This module reads dates alone, from SEC EDGAR, back to `since`
(docs/runbooks/strategy-backtesting.md, "Earnings dates").

Two steps:

1. `fetch_sec_filing_history` (operator, network: SEC asks for a contact User-Agent; no key). One
   ticker-index request, then per symbol the submissions document plus every older filing page whose
   range reaches `since` (the main document only lists the most recent filings). Only Form 8-K and
   8-K/A rows are kept, saved under `<raw_dir>/sec-history/`. Saved symbols are skipped unless fetched
   before `refresh_before` or with a later `since`. A symbol the ticker index does not know (usually
   delisted or renamed) is reported as `no_cik`, a permanent outcome that leaves it without coverage.
2. `build_earnings_dates` (offline). A report date is the New York calendar date on which an 8-K or
   8-K/A with Item 2.02 was accepted. Amendments and non-quarterly Item 2.02 filings add dates, which
   only block more entries; a symbol with no file or no such filing gets no row and stays uncovered.

Acceptance times are read with the same UTC contract and EDGAR filing-hours check as the intraday-gap
builder (`earnings_export._acceptance_local`). The ticker index maps today's tickers, so a recycled
ticker can carry another company's dates; each raw file records the SEC entity name for audit.

No step here touches a broker, a model, or the scheduler.
"""
from __future__ import annotations

import csv
import io
import os
import tempfile
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any

from .earnings_export import (
    SEC_SUBMISSIONS_URL,
    SEC_TICKER_INDEX_URL,
    EarningsExportError,
    JsonGetter,
    _acceptance_local,
    _check_refresh_before,
    _is_rate_limit,
    _read_json,
    _saw_rate_limit,
    _write_json,
    normalize_symbols,
)
from .errors import ProviderError

SEC_PAGE_URL = "https://data.sec.gov/submissions/{name}"
RAW_KIND = "sec-history"
RAW_SCHEMA = "sec-8k-history-raw/v1"
SOURCE_LABEL = "sec-8k-2.02"
DATES_CSV_HEADER = ("symbol", "report_date", "source", "captured_at")
KEPT_FORMS = ("8-K", "8-K/A")
_FIELDS = ("form", "items", "acceptanceDateTime", "filingDate")


def _raw_path(raw_dir: Path, symbol: str) -> Path:
    return Path(raw_dir) / RAW_KIND / f"{symbol.upper()}.json"


def _is_done(raw_dir: Path, symbol: str, since: date, refresh_before: datetime | None) -> bool:
    """A saved file counts when it reaches back to `since` and was not fetched before `refresh_before`."""
    path = _raw_path(raw_dir, symbol)
    if not path.exists():
        return False
    try:
        doc = _read_json(path)
        saved_since = date.fromisoformat(str(doc["since"]))
        fetched = datetime.fromisoformat(str(doc["fetched_at"]))
    except (EarningsExportError, KeyError, TypeError, ValueError):
        return False
    if saved_since > since:
        return False
    return refresh_before is None or (fetched.tzinfo is not None and fetched >= refresh_before)


def _filing_arrays(block: object) -> dict[str, list] | None:
    """The four filing arrays of a `recent` block or an older page, or None if malformed."""
    if not isinstance(block, dict) or not all(isinstance(block.get(f), list) for f in _FIELDS):
        return None
    n = len(block["form"])
    if any(len(block[f]) != n for f in _FIELDS):
        return None
    return {f: block[f] for f in _FIELDS}


def _keep_8k(arrays: dict[str, list], out: dict[str, list]) -> None:
    for i, form in enumerate(arrays["form"]):
        if form in KEPT_FORMS:
            for f in _FIELDS:
                out[f].append(arrays[f][i])


@dataclass(frozen=True)
class HistoryFetchSummary:
    requested: int
    saved: int
    already_saved: int
    no_cik: tuple[str, ...]
    failed: dict[str, str]
    stopped_reason: str | None
    remaining: int

    @property
    def complete(self) -> bool:
        """Every symbol with a CIK has a current file. `no_cik` symbols are permanent gaps, not work left."""
        return self.remaining == 0 and not self.failed and self.stopped_reason is None

    def as_dict(self) -> dict[str, Any]:
        return {
            "requested": self.requested, "saved": self.saved, "already_saved": self.already_saved,
            "no_cik_count": len(self.no_cik), "no_cik": list(self.no_cik),
            "failed": dict(sorted(self.failed.items())), "stopped_reason": self.stopped_reason,
            "remaining": self.remaining, "complete": self.complete,
        }


def _ticker_index(payload: object) -> dict[str, tuple[str, str]]:
    if not isinstance(payload, dict):
        raise EarningsExportError("SEC ticker index response was not a JSON object")
    index: dict[str, tuple[str, str]] = {}
    for entry in payload.values():
        if not isinstance(entry, dict):
            continue
        ticker, cik = str(entry.get("ticker", "")).upper(), entry.get("cik_str")
        if ticker and cik is not None:
            index[ticker] = (str(cik).zfill(10), str(entry.get("title", "")))
    return index


def fetch_sec_filing_history(
    http: JsonGetter, symbols: Iterable[str], raw_dir: Path, *, since: date, now: datetime,
    refresh_before: datetime | None = None,
) -> HistoryFetchSummary:
    """Save each symbol's 8-K and 8-K/A filings back to `since`. A symbol is saved only when every page it
    needs was read; a failure leaves any previous file in place. Failures carry the error class only."""
    _check_refresh_before(refresh_before)
    wanted = normalize_symbols(symbols)
    todo = [s for s in wanted if not _is_done(raw_dir, s, since, refresh_before)]
    already = len(wanted) - len(todo)
    if not todo:
        return HistoryFetchSummary(0, 0, already, (), {}, None, 0)
    try:
        index_payload, index_meta = http.get_json(SEC_TICKER_INDEX_URL, operation="ticker_index", symbol="__ALL__")
    except ProviderError as exc:
        if _is_rate_limit(exc):
            return HistoryFetchSummary(1, 0, already, (), {}, "rate_limited", len(todo))
        raise
    if _saw_rate_limit(index_meta):
        return HistoryFetchSummary(1, 0, already, (), {}, "rate_limited", len(todo))
    index = _ticker_index(index_payload)
    requested, saved = 1, 0
    no_cik: list[str] = []
    failed: dict[str, str] = {}

    def summary(stopped: str | None) -> HistoryFetchSummary:
        left = sum(1 for s in todo if s not in no_cik and not _is_done(raw_dir, s, since, refresh_before))
        return HistoryFetchSummary(requested, saved, already, tuple(no_cik), failed, stopped, left)

    for symbol in todo:
        found = index.get(symbol) or index.get(symbol.replace(".", "-"))
        if found is None:
            no_cik.append(symbol)
            continue
        cik, title = found
        kept: dict[str, list] = {f: [] for f in _FIELDS}
        pages = 0
        try:
            requested += 1
            payload, meta = http.get_json(SEC_SUBMISSIONS_URL.format(cik10=cik), operation="submissions", symbol=symbol)
            if _saw_rate_limit(meta):
                return summary("rate_limited")
            filings = payload.get("filings") if isinstance(payload, dict) else None
            recent = _filing_arrays(filings.get("recent") if isinstance(filings, dict) else None)
            older = filings.get("files", []) if isinstance(filings, dict) else None
            if recent is None or not isinstance(older, list):
                failed[symbol] = "unexpected_response_shape"
                continue
            _keep_8k(recent, kept)
            problem = None
            for page in older:
                if not isinstance(page, dict) or not page.get("name"):
                    problem = "unexpected_response_shape"
                    break
                try:
                    reaches_since = date.fromisoformat(str(page.get("filingTo"))) >= since
                except ValueError:
                    problem = "unexpected_response_shape"
                    break
                if not reaches_since:
                    continue
                requested += 1
                page_payload, page_meta = http.get_json(
                    SEC_PAGE_URL.format(name=page["name"]), operation="submissions_page", symbol=symbol,
                )
                if _saw_rate_limit(page_meta):
                    return summary("rate_limited")
                arrays = _filing_arrays(page_payload)
                if arrays is None:
                    problem = "unexpected_response_shape"
                    break
                _keep_8k(arrays, kept)
                pages += 1
            if problem is not None:
                failed[symbol] = problem
                continue
        except ProviderError as exc:
            if _is_rate_limit(exc):
                return summary("rate_limited")
            failed[symbol] = type(exc).__name__
            continue
        name = payload.get("name") if isinstance(payload, dict) else None
        _write_json(_raw_path(raw_dir, symbol), {
            "schema": RAW_SCHEMA, "symbol": symbol, "cik": cik, "entity_name": str(name or title),
            "since": since.isoformat(), "older_pages_read": pages,
            "fetched_at": now.astimezone(timezone.utc).isoformat(), "filings": kept,
        })
        saved += 1
    return summary(None)


@dataclass(frozen=True)
class ReportDate:
    symbol: str
    report_date: date
    captured_at: datetime


def build_earnings_dates(
    raw_dir: Path, symbols: Iterable[str], *, start: date, end: date, today: date,
) -> tuple[list[ReportDate], dict[str, Any]]:
    """Report dates from saved 8-K history, within [start, end] and not after `today`. Fails closed on a
    malformed raw file or an acceptance time outside EDGAR's filing hours."""
    if start > end:
        raise EarningsExportError("start must not be after end")
    rows: list[ReportDate] = []
    without_file: list[str] = []
    without_dates: list[str] = []
    wanted = normalize_symbols(symbols)
    for symbol in wanted:
        path = _raw_path(raw_dir, symbol)
        if not path.exists():
            without_file.append(symbol)
            continue
        doc = _read_json(path)
        if not isinstance(doc, dict) or doc.get("schema") != RAW_SCHEMA or doc.get("symbol") != symbol:
            raise EarningsExportError(f"{path}: not a {RAW_SCHEMA} file for {symbol}")
        arrays = _filing_arrays(doc.get("filings"))
        if arrays is None:
            raise EarningsExportError(f"{path}: malformed filing arrays")
        try:
            captured = datetime.fromisoformat(str(doc["fetched_at"]))
        except (KeyError, ValueError) as exc:
            raise EarningsExportError(f"{path}: malformed fetched_at") from exc
        if captured.tzinfo is None:
            raise EarningsExportError(f"{path}: fetched_at must be timezone-aware")
        found: set[date] = set()
        for i, form in enumerate(arrays["form"]):
            items = {s.strip() for s in str(arrays["items"][i] or "").split(",")}
            if form not in KEPT_FORMS or "2.02" not in items or not arrays["acceptanceDateTime"][i]:
                continue
            try:
                day = _acceptance_local(arrays["acceptanceDateTime"][i]).date()
            except EarningsExportError as exc:
                raise EarningsExportError(f"{symbol}: {exc}") from exc
            if start <= day <= end and day <= today:
                found.add(day)
        if not found:
            without_dates.append(symbol)
        rows.extend(ReportDate(symbol, day, captured.astimezone(timezone.utc)) for day in sorted(found))
    rows.sort(key=lambda r: (r.symbol, r.report_date))
    dates = [r.report_date for r in rows]
    summary = {
        "symbols_requested": len(wanted),
        "symbols_with_dates": len({r.symbol for r in rows}),
        "symbols_without_file": len(without_file),
        "symbols_without_item_2_02": len(without_dates),
        "rows": len(rows),
        "report_date_span": [min(dates).isoformat(), max(dates).isoformat()] if dates else None,
    }
    return rows, summary


def render_dates_csv(rows: Iterable[ReportDate]) -> str:
    buffer = io.StringIO()
    writer = csv.writer(buffer, lineterminator="\n")
    writer.writerow(DATES_CSV_HEADER)
    for row in rows:
        writer.writerow([row.symbol, row.report_date.isoformat(), SOURCE_LABEL, row.captured_at.isoformat()])
    return buffer.getvalue()


def write_dates_csv(rows: Iterable[ReportDate], out: Path, *, validate: Callable[[Path], object]) -> None:
    """Write atomically; `validate` (the strict loader) must accept the file before it replaces `out`."""
    out = Path(out)
    out.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=out.parent, suffix=".csv.tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as fh:
            fh.write(render_dates_csv(rows))
        validate(Path(tmp))
        os.replace(tmp, out)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise
