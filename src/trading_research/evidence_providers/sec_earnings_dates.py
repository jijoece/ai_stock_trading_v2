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

Two volatile-swing v2 options, both off by default: delisted symbols the ticker index does not know can be
fetched by the CIK an exact entity-name match gives (`sec_cik_lookup`, plan V3; the raw file records
`cik_source`), and the SIC code each submissions document carries can be written to a CSV
(`write_sic_csv`, plan V2; SEC publishes only the current code).

No step here touches a broker, a model, or the scheduler.
"""
from __future__ import annotations

import csv
import io
import os
import tempfile
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, replace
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
from .sec_cik_lookup import MATCH_EXACT, MATCH_KINDS, map_names

SIC_CSV_HEADER = ("symbol", "cik", "sic", "sic_description", "captured_at")
SIC_ABSENT_AT_SEC = "sic_absent_at_sec"  # raw-file flag: SEC's submissions response carried no SIC code
SIC_CSV_VERSION_LINE = "# schema: sec-sic/v1"
CIK_SOURCE_LOOKUP = "cik-lookup-data"

SEC_PAGE_URL = "https://data.sec.gov/submissions/{name}"
RAW_KIND = "sec-history"
RAW_SCHEMA = "sec-8k-history-raw/v1"
SOURCE_LABEL = "sec-8k-2.02"
DATES_CSV_HEADER = ("symbol", "report_date", "source", "captured_at")
KEPT_FORMS = ("8-K", "8-K/A")
_FIELDS = ("form", "items", "acceptanceDateTime", "filingDate")


def _raw_path(raw_dir: Path, symbol: str) -> Path:
    return Path(raw_dir) / RAW_KIND / f"{symbol.upper()}.json"


def _has_sic(doc: Mapping[str, Any]) -> bool:
    """True when the raw file records a usable SIC code: a non-empty string of digits."""
    sic = doc.get("sic")
    return isinstance(sic, str) and sic.isascii() and sic.isdigit()


def _sec_has_no_sic(doc: Mapping[str, Any]) -> bool:
    """True when the fetch that saved the file found no SIC code in SEC's own response (many funds and
    business development companies have none). That answer is final: fetching again returns it again."""
    return doc.get("sic") == "" and doc.get(SIC_ABSENT_AT_SEC) is True


def _is_done(
    raw_dir: Path, symbol: str, since: date, refresh_before: datetime | None, require_sic: bool = False,
) -> bool:
    """A saved file counts when it reaches back to `since` and was not fetched before `refresh_before`.
    With `require_sic`, a file with no usable SIC code (missing, empty, or not digits) does not count, so it
    is fetched again, unless the fetch that saved it recorded that SEC itself has no code for the filer."""
    path = _raw_path(raw_dir, symbol)
    if not path.exists():
        return False
    try:
        doc = _read_json(path)
        saved_since = date.fromisoformat(str(doc["since"]))
        fetched = datetime.fromisoformat(str(doc["fetched_at"]))
    except (EarningsExportError, KeyError, TypeError, ValueError):
        return False
    if saved_since > since or (require_sic and not (_has_sic(doc) or _sec_has_no_sic(doc))):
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
    cik_match: dict[str, Any] | None = None  # only with a CIK lookup
    no_sic: tuple[str, ...] | None = None  # only with require_sic: saved symbols SEC gives no SIC code

    @property
    def complete(self) -> bool:
        """Every symbol with a CIK has a current file. `no_cik` symbols are permanent gaps, not work left;
        so are `no_sic` symbols, whose file is saved but SEC has no SIC code for."""
        return self.remaining == 0 and not self.failed and self.stopped_reason is None

    def as_dict(self) -> dict[str, Any]:
        return {
            "requested": self.requested, "saved": self.saved, "already_saved": self.already_saved,
            "no_cik_count": len(self.no_cik), "no_cik": list(self.no_cik),
            "failed": dict(sorted(self.failed.items())), "stopped_reason": self.stopped_reason,
            "remaining": self.remaining, "complete": self.complete,
            **({} if self.cik_match is None else {"cik_match": self.cik_match}),
            **({} if self.no_sic is None else {"no_sic_count": len(self.no_sic), "no_sic": list(self.no_sic)}),
        }


def cik_match_report(listing_kinds: Iterable[tuple[str, str]]) -> dict[str, Any]:
    """Counts of `(listing, kind)` pairs, `listing` being active or delisted. `kind` is a name-match kind for
    a symbol looked up by name, `ticker_index` for one the ticker index knows, or `not_looked_up` for an
    active one it does not."""
    match_kind = {kind: 0 for kind in MATCH_KINDS}
    listings: dict[str, dict[str, int]] = {
        "active": {"ticker_index": 0, "not_looked_up": 0},
        "delisted": {"ticker_index": 0, **{kind: 0 for kind in MATCH_KINDS}},
    }
    for listing, kind in listing_kinds:
        listings[listing][kind] = listings[listing].get(kind, 0) + 1
        if kind in match_kind:
            match_kind[kind] += 1
    return {"by_match_kind": match_kind, "by_listing": listings}


def _saved_without_sec_sic(raw_dir: Path, symbol: str) -> bool:
    path = _raw_path(raw_dir, symbol)
    if not path.exists():
        return False
    try:
        doc = _read_json(path)
    except EarningsExportError:
        return False
    return isinstance(doc, dict) and _sec_has_no_sic(doc)


def _saved_from_lookup(raw_dir: Path, symbol: str) -> bool:
    doc = _read_json(_raw_path(raw_dir, symbol))
    return isinstance(doc, dict) and doc.get("cik_source") == CIK_SOURCE_LOOKUP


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
    refresh_before: datetime | None = None, cik_lookup: Mapping[str, frozenset[str]] | None = None,
    delisted_names: Mapping[str, str] | None = None, require_sic: bool = False,
) -> HistoryFetchSummary:
    """Save each symbol's 8-K and 8-K/A filings back to `since`. A symbol is saved only when every page it
    needs was read; a failure leaves any previous file in place. Failures carry the error class only.

    With `cik_lookup` (a `sec_cik_lookup` name index), a symbol in `delisted_names` (symbol -> asset name)
    that the ticker index does not know is fetched by its exact, unique name match. With `require_sic`,
    saved files that carry no SIC code are fetched again, except those whose fetch recorded that SEC has
    none; the summary lists those symbols as `no_sic`."""
    wanted = normalize_symbols(symbols)
    summary = _fetch_history(
        http, wanted, raw_dir, since=since, now=now, refresh_before=refresh_before, cik_lookup=cik_lookup,
        delisted_names=delisted_names, require_sic=require_sic,
    )
    if not require_sic:
        return summary
    no_sic = tuple(s for s in wanted if _saved_without_sec_sic(raw_dir, s))
    return replace(summary, no_sic=no_sic)


def _fetch_history(
    http: JsonGetter, symbols: Iterable[str], raw_dir: Path, *, since: date, now: datetime,
    refresh_before: datetime | None, cik_lookup: Mapping[str, frozenset[str]] | None,
    delisted_names: Mapping[str, str] | None, require_sic: bool,
) -> HistoryFetchSummary:
    _check_refresh_before(refresh_before)
    wanted = normalize_symbols(symbols)
    delisted = {s.upper(): name for s, name in (delisted_names or {}).items()}

    def done(symbol: str) -> bool:
        return _is_done(raw_dir, symbol, since, refresh_before, require_sic)

    def listing(symbol: str) -> str:
        return "delisted" if symbol in delisted else "active"

    def saved_report() -> dict[str, Any] | None:
        if cik_lookup is None:
            return None
        return cik_match_report(
            (listing(s), MATCH_EXACT if _saved_from_lookup(raw_dir, s) else "ticker_index") for s in wanted
        )

    todo = [s for s in wanted if not done(s)]
    already = len(wanted) - len(todo)
    if not todo:
        return HistoryFetchSummary(0, 0, already, (), {}, None, 0, saved_report())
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

    def in_index(symbol: str) -> tuple[str, str] | None:
        return index.get(symbol) or index.get(symbol.replace(".", "-"))

    matches = {} if cik_lookup is None else map_names(
        {s: delisted[s] for s in todo if s in delisted and in_index(s) is None}, cik_lookup,
    )
    report: dict[str, Any] | None = None
    if cik_lookup is not None:
        pairs: list[tuple[str, str]] = []
        for s in wanted:
            if s in matches:
                kind = matches[s].match_kind
            elif s in todo:
                kind = "ticker_index" if in_index(s) is not None else "not_looked_up"
            else:
                kind = MATCH_EXACT if _saved_from_lookup(raw_dir, s) else "ticker_index"
            pairs.append((listing(s), kind))
        report = cik_match_report(pairs)

    def summary(stopped: str | None) -> HistoryFetchSummary:
        left = sum(1 for s in todo if s not in no_cik and not done(s))
        return HistoryFetchSummary(requested, saved, already, tuple(no_cik), failed, stopped, left, report)

    for symbol in todo:
        found = in_index(symbol)
        cik_source = None
        match = matches.get(symbol)
        if found is None and match is not None and match.cik is not None:
            found, cik_source = (match.cik, delisted[symbol]), CIK_SOURCE_LOOKUP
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
        document = payload if isinstance(payload, dict) else {}
        sic = str(document.get("sic") or "")
        _write_json(_raw_path(raw_dir, symbol), {
            "schema": RAW_SCHEMA, "symbol": symbol, "cik": cik,
            "entity_name": str(document.get("name") or title),
            "sic": sic, "sic_description": str(document.get("sicDescription") or ""),
            **({SIC_ABSENT_AT_SEC: True} if sic == "" else {}),
            "since": since.isoformat(), "older_pages_read": pages,
            "fetched_at": now.astimezone(timezone.utc).isoformat(), "filings": kept,
            **({} if cik_source is None else {"cik_source": cik_source}),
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
    _replace_text(out, render_dates_csv(rows), validate)


def write_sic_csv(
    raw_dir: Path, symbols: Iterable[str], out: Path, *, validate: Callable[[Path], object] | None = None,
) -> int:
    """Write the SIC code of each saved symbol, sorted by symbol, and return the row count. A symbol with no
    saved file or no SIC code gets no row. Fails closed on a malformed raw file."""
    buffer = io.StringIO()
    buffer.write(SIC_CSV_VERSION_LINE + "\n")
    writer = csv.writer(buffer, lineterminator="\n")
    writer.writerow(SIC_CSV_HEADER)
    count = 0
    for symbol in sorted(normalize_symbols(symbols)):
        path = _raw_path(raw_dir, symbol)
        if not path.exists():
            continue
        doc = _read_json(path)
        if not isinstance(doc, dict) or doc.get("schema") != RAW_SCHEMA or doc.get("symbol") != symbol:
            raise EarningsExportError(f"{path}: not a {RAW_SCHEMA} file for {symbol}")
        if not doc.get("sic"):
            continue
        writer.writerow([symbol, doc.get("cik"), doc["sic"], doc.get("sic_description", ""), doc.get("fetched_at")])
        count += 1
    _replace_text(out, buffer.getvalue(), validate)
    return count


def _replace_text(out: Path, text: str, validate: Callable[[Path], object] | None) -> None:
    out = Path(out)
    out.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=out.parent, suffix=".csv.tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as fh:
            fh.write(text)
        if validate is not None:
            validate(Path(tmp))
        os.replace(tmp, out)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise
