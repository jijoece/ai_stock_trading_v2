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
