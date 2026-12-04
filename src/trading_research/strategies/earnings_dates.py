"""Earnings report dates for volatile_swing's earnings guard, from either earnings CSV format.

The guard reads report dates only. It accepts:

- the date-only CSV built from SEC 8-K Item 2.02 filings (`symbol,report_date,source,captured_at`;
  `evidence_providers.sec_earnings_dates`), and
- the intraday-gap earnings CSV (`load_earnings_csv`), whose EPS and timing columns are ignored here.

Both are loaded strictly; the result is the scanner's input pair, the same shape as
`volatile_swing.earnings_inputs` (not imported here: only the scanner, config and report modules import it).
"""
from __future__ import annotations

import csv
from datetime import date, datetime
from pathlib import Path

from .earnings_surprise import CSV_COLUMNS, EarningsSurpriseError, load_earnings_csv

DATES_CSV_COLUMNS = ("symbol", "report_date", "source", "captured_at")


def _read_header(path: Path) -> tuple[str, ...]:
    try:
        with open(path, newline="", encoding="utf-8") as handle:
            return tuple(next(csv.reader(handle), ()))
    except OSError as exc:
        raise EarningsSurpriseError(f"cannot read earnings CSV {path}: {exc}") from exc


def load_report_dates_csv(path: str | Path) -> dict[str, tuple[date, ...]]:
    """Strictly load the date-only CSV: exact header, upper-case symbols, ISO dates, aware `captured_at`,
    no blank field and no repeated (symbol, report_date)."""
    rows: dict[str, set[date]] = {}
    with open(path, newline="", encoding="utf-8") as handle:
        reader = csv.reader(handle)
        header = tuple(next(reader, ()))
        if header != DATES_CSV_COLUMNS:
            raise EarningsSurpriseError(f"report-date CSV header must be {list(DATES_CSV_COLUMNS)}, got {list(header)}")
        for line, fields in enumerate(reader, start=2):
            if len(fields) != len(DATES_CSV_COLUMNS):
                raise EarningsSurpriseError(f"line {line}: wrong number of fields")
            symbol, raw_date, source, raw_captured = (f.strip() for f in fields)
            if not symbol or not source or not raw_date or not raw_captured:
                raise EarningsSurpriseError(f"line {line}: blank field")
            if symbol != symbol.upper() or any(ch.isspace() for ch in symbol):
                raise EarningsSurpriseError(f"line {line}: invalid symbol {symbol!r}")
            try:
                report_date = date.fromisoformat(raw_date)
            except ValueError as exc:
                raise EarningsSurpriseError(f"line {line}: malformed report_date {raw_date!r}") from exc
            try:
                captured = datetime.fromisoformat(raw_captured)
            except ValueError as exc:
                raise EarningsSurpriseError(f"line {line}: malformed captured_at {raw_captured!r}") from exc
            if captured.tzinfo is None or captured.utcoffset() is None:
                raise EarningsSurpriseError(f"line {line}: captured_at must be timezone-aware")
            seen = rows.setdefault(symbol, set())
            if report_date in seen:
                raise EarningsSurpriseError(f"line {line}: duplicate (symbol, report_date) ({symbol}, {raw_date})")
            seen.add(report_date)
    return {symbol: tuple(sorted(days)) for symbol, days in rows.items()}


UPCOMING_CALENDAR_MAX_AGE_DAYS = 14


def load_upcoming_report_dates(
    path: str | Path, *, as_of: date, decided_at: datetime, max_age_days: int = UPCOMING_CALENDAR_MAX_AGE_DAYS,
) -> dict[str, tuple[date, ...]]:
    """Scheduled (not yet filed) report dates for a live decision on session `as_of`, from the date-only CSV
    format with the scheduled date in `report_date`.

    The SEC CSV holds filed reports only, so it can never show the report after a prospective holding window,
    and the guard (`earnings_window_covered`) needs one. This calendar supplies it, point in time and fail
    closed: only dates strictly after `as_of` are read (filed history stays the SEC CSV's); every row must have
    been captured no later than `decided_at` and no more than `max_age_days` calendar days before `as_of`, so a
    calendar from after the decision or a stale one is refused outright rather than partly used."""
    if decided_at.tzinfo is None or decided_at.utcoffset() is None:
        raise EarningsSurpriseError("decided_at must be timezone-aware")
    rows = load_report_dates_csv(path)
    captured = _captured_times(Path(path))
    for line, moment in captured:
        if moment > decided_at:
            raise EarningsSurpriseError(
                f"line {line}: upcoming-earnings calendar was captured {moment.isoformat()}, after the decision "
                f"time {decided_at.isoformat()}"
            )
        if (as_of - moment.date()).days > max_age_days:
            raise EarningsSurpriseError(
                f"line {line}: upcoming-earnings calendar captured {moment.date().isoformat()} is more than "
                f"{max_age_days} days before {as_of.isoformat()}; refresh it"
            )
    upcoming = {symbol: tuple(day for day in days if day > as_of) for symbol, days in rows.items()}
    return {symbol: days for symbol, days in upcoming.items() if days}


def _captured_times(path: Path) -> list[tuple[int, datetime]]:
    with open(path, newline="", encoding="utf-8") as handle:
        reader = csv.reader(handle)
        next(reader, None)
        return [(line, datetime.fromisoformat(fields[3].strip())) for line, fields in enumerate(reader, start=2)]


def merge_report_dates(
    filed: dict[str, tuple[date, ...]], upcoming: dict[str, tuple[date, ...]],
) -> dict[str, tuple[date, ...]]:
    """Filed and scheduled report dates per symbol, sorted and de-duplicated."""
    merged = {symbol: set(days) for symbol, days in filed.items()}
    for symbol, days in upcoming.items():
        merged.setdefault(symbol, set()).update(days)
    return {symbol: tuple(sorted(days)) for symbol, days in merged.items()}


def load_earnings_dates(path: str | Path) -> tuple[dict[str, tuple[date, ...]], frozenset[str]]:
    """Report dates per symbol and the covered symbols, from either CSV format (chosen by exact header)."""
    header = _read_header(Path(path))
    if header == DATES_CSV_COLUMNS:
        dates = load_report_dates_csv(path)
        return dates, frozenset(dates)
    if set(header) == set(CSV_COLUMNS):
        grouped: dict[str, set[date]] = {}
        for row in load_earnings_csv(path):
            grouped.setdefault(row.symbol, set()).add(row.report_date)
        return {symbol: tuple(sorted(days)) for symbol, days in grouped.items()}, frozenset(grouped)
    raise EarningsSurpriseError(
        f"unrecognised earnings CSV header {list(header)}: expected {list(DATES_CSV_COLUMNS)} "
        f"or the intraday-gap columns {list(CSV_COLUMNS)}"
    )
