"""Sector groups for volatile-swing v2 from SEC SIC codes (plan V2).

The sector of a symbol is the first two digits of its SIC code (the major group). SEC publishes only the
filer's current code, so every use is a "current classification applied historically" and reports must say
so. The CSV is written by the operator's SEC fetch (`sec_earnings_dates.write_sic_csv`).
"""
from __future__ import annotations

import csv
from pathlib import Path

from ..evidence_providers.sec_earnings_dates import SIC_CSV_HEADER, SIC_CSV_VERSION_LINE
from .models import BacktestError

SECTOR_BASIS = "current classification applied historically"


def sic_group(sic: str) -> str | None:
    """The 2-digit major group of a SIC code, or None when no code is assigned (blank or 0).
    Raises on anything that is not a code of at most four digits."""
    text = sic.strip()
    if not text:
        return None
    if not (text.isascii() and text.isdigit()) or len(text) > 4:
        raise BacktestError(f"invalid SIC code {sic!r}")
    return None if int(text) == 0 else text.zfill(4)[:2]


def load_sector_csv(path: Path | str) -> dict[str, str]:
    """symbol -> 2-digit SIC group. A symbol without a SIC code is absent, never defaulted."""
    source = Path(path)
    try:
        with source.open(newline="", encoding="utf-8") as handle:
            version = handle.readline().rstrip("\r\n")
            if version != SIC_CSV_VERSION_LINE:
                raise BacktestError(f"sector file {source} must start with {SIC_CSV_VERSION_LINE!r}")
            reader = csv.DictReader(handle)
            if tuple(reader.fieldnames or ()) != SIC_CSV_HEADER:
                raise BacktestError(f"sector file {source} must have the columns {list(SIC_CSV_HEADER)}")
            rows = list(reader)
    except OSError as exc:
        raise BacktestError(f"cannot read sector file {source}: {type(exc).__name__}") from None
    seen: dict[str, str | None] = {}
    for row in rows:
        symbol = (row["symbol"] or "").strip().upper()
        if not symbol:
            raise BacktestError(f"sector file {source}: a row has no symbol")
        group = sic_group(row["sic"] or "")
        if symbol in seen and seen[symbol] != group:
            raise BacktestError(f"sector file {source}: conflicting rows for {symbol}")
        seen[symbol] = group
    return {symbol: group for symbol, group in sorted(seen.items()) if group is not None}
