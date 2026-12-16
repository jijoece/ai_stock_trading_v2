"""Delisted-name to CIK matching from SEC's `cik-lookup-data.txt` (volatile-swing v2 plan V3).

`company_tickers.json` lists only today's tickers, so a delisted symbol has no CIK there. SEC's entity-name
index also holds former filers, one `ENTITY NAME:0000123456:` line per name. A symbol is mapped only when
its asset-export name, normalized, equals a normalized index name that belongs to exactly one CIK. Anything
else (no match, or several CIKs) stays unmapped and the symbol keeps no earnings coverage.

Pure parsing and matching: the operator supplies the file, and nothing here fetches it.
"""
from __future__ import annotations

import re
from collections.abc import Mapping
from pathlib import Path
from typing import NamedTuple

MATCH_EXACT = "exact_unique"
MATCH_AMBIGUOUS = "ambiguous"
MATCH_NONE = "none"
MATCH_KINDS = (MATCH_EXACT, MATCH_AMBIGUOUS, MATCH_NONE)

# Trailing words dropped from both sides before comparing, longest first where they overlap.
_SUFFIXES = tuple(tuple(s.split()) for s in (
    "COMMON STOCK", "CLASS A", "CLASS B", "CLASS C", "CORPORATION", "HOLDINGS", "GROUP",
    "INC", "CORP", "CO", "LTD", "PLC",
))
_JOINED = re.compile(r"[.'’]")  # removed outright, so "U.S." reads "US"
_PUNCTUATION = re.compile(r"[^A-Z0-9]+")


class CikLookupError(RuntimeError):
    """The CIK lookup file is missing, unreadable or holds no entry."""


class CikMatch(NamedTuple):
    """`(cik, match_kind)`; `cik` is None unless the match is `exact_unique`."""

    cik: str | None
    match_kind: str


def normalize_name(name: str) -> str:
    """Upper case, punctuation stripped, whitespace collapsed, trailing corporate suffixes dropped.
    A name is never reduced to nothing."""
    words = _PUNCTUATION.sub(" ", _JOINED.sub("", name.upper())).split()
    stripped = True
    while stripped:
        stripped = False
        for suffix in _SUFFIXES:
            size = len(suffix)
            if len(words) > size and tuple(words[-size:]) == suffix:
                words = words[:-size]
                stripped = True
                break
    return " ".join(words)


def parse_cik_lookup(text: str) -> dict[str, frozenset[str]]:
    """Normalized entity name -> every CIK (10 digits) the index lists under it. Malformed lines are skipped."""
    found: dict[str, set[str]] = {}
    for line in text.splitlines():
        # The name itself may contain colons, so the CIK is taken from the right.
        parts = line.strip().rsplit(":", 2)
        if len(parts) != 3 or parts[2] != "" or not (parts[1].isascii() and parts[1].isdigit()):
            continue
        name = normalize_name(parts[0])
        if name:
            found.setdefault(name, set()).add(parts[1].zfill(10))
    return {name: frozenset(ciks) for name, ciks in found.items()}


def load_cik_lookup(path: Path | str) -> dict[str, frozenset[str]]:
    """Parse the operator's copy of cik-lookup-data.txt (SEC publishes it as Latin-1)."""
    try:
        text = Path(path).read_text(encoding="latin-1")
    except OSError as exc:
        raise CikLookupError(f"cannot read CIK lookup file {path}: {type(exc).__name__}") from None
    index = parse_cik_lookup(text)
    if not index:
        raise CikLookupError(f"{path}: no 'ENTITY NAME:CIK:' line found")
    return index


def map_names(asset_names: Mapping[str, str], index: Mapping[str, frozenset[str]]) -> dict[str, CikMatch]:
    """Match each symbol's asset name against the index. Only `exact_unique` carries a CIK."""
    matches: dict[str, CikMatch] = {}
    for symbol in sorted(asset_names):
        ciks = index.get(normalize_name(asset_names[symbol]), frozenset())
        if len(ciks) == 1:
            matches[symbol] = CikMatch(next(iter(ciks)), MATCH_EXACT)
        else:
            matches[symbol] = CikMatch(None, MATCH_AMBIGUOUS if ciks else MATCH_NONE)
    return matches
