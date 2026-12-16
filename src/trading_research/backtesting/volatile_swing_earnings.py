"""Operator CLI: earnings report dates for the volatile_swing earnings guard, from SEC 8-K Item 2.02.

`fetch` (operator, network: SEC EDGAR with the configured contact User-Agent, no key) saves each symbol's
8-K history back to `--since`; rerun it until `complete` is true (exit 3 means work is left). `build`
(offline) writes the date-only CSV that `sweep` and `oos` take as `--earnings-csv`. Symbols come from the
snapshot, so the CSV covers exactly the symbols the backtest can trade. See
docs/runbooks/strategy-backtesting.md, "Earnings dates". Research only, not financial advice.

Opt-in `fetch` flags for volatile-swing v2: `--delisted-cik-lookup PATH` (with `--assets-csv`) fetches
delisted symbols by an exact, unique entity-name match and prints a `cik_match` report; `--sic-out PATH`
writes each symbol's SIC code.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sys
from collections.abc import Sequence
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any

from ..evidence_providers import sec_earnings_dates as sec
from ..evidence_providers.earnings_export import EarningsExportError
from ..evidence_providers.sec_cik_lookup import CikLookupError, load_cik_lookup
from ..strategies.earnings_dates import load_report_dates_csv
from ..strategies.earnings_surprise import EarningsSurpriseError
from .alpaca_history import read_snapshot
from .models import BacktestError
from .sector_data import load_sector_csv
from .volatile_swing_step7 import BENCHMARK, candidate_symbols
from .volatile_universe import load_asset_meta

DEFAULT_SINCE = date(2017, 1, 1)
DEFAULT_OUT = Path("data/volatile-swing-earnings.csv")


def snapshot_symbols(snapshot_path: Path | str, benchmark: str = BENCHMARK) -> list[str]:
    """The snapshot's tradable symbols (the benchmark ETF has no earnings)."""
    return [s for s in read_snapshot(snapshot_path).symbols if s != benchmark]


def _symbols(args: argparse.Namespace) -> list[str]:
    """From the snapshot, or for a fetch alongside the snapshot fetch, every candidate in the asset CSV."""
    if getattr(args, "assets_csv", None):
        return list(candidate_symbols(load_asset_meta(args.assets_csv)))
    return snapshot_symbols(args.snapshot)


def _parse(argv: Sequence[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="volatile_swing_earnings",
        description="Earnings report dates from SEC 8-K Item 2.02 for the volatile_swing earnings guard.",
    )
    sub = parser.add_subparsers(dest="command", required=True)
    fetch = sub.add_parser("fetch", help="OPERATOR ONLY, network: save SEC 8-K history for the snapshot's symbols")
    source = fetch.add_mutually_exclusive_group(required=True)
    source.add_argument("--snapshot")
    source.add_argument("--assets-csv", help="every candidate symbol, so the fetch can run before the snapshot exists")
    fetch.add_argument("--raw-dir", type=Path, default=Path("data/raw"))
    fetch.add_argument("--since", type=date.fromisoformat, default=DEFAULT_SINCE)
    fetch.add_argument("--refresh-before", type=date.fromisoformat, default=None)
    fetch.add_argument(
        "--delisted-cik-lookup", type=Path, default=None,
        help="SEC cik-lookup-data.txt: fetch delisted symbols the ticker index lacks (needs --assets-csv)",
    )
    fetch.add_argument("--sic-out", type=Path, default=None, help="also write symbol,cik,sic,... to this CSV")
    build = sub.add_parser("build", help="offline: write the date-only earnings CSV from saved SEC history")
    build.add_argument("--snapshot", required=True)
    build.add_argument("--raw-dir", type=Path, default=Path("data/raw"))
    build.add_argument("--since", type=date.fromisoformat, default=DEFAULT_SINCE)
    build.add_argument("--end", type=date.fromisoformat, required=True, help="last report date kept (the freeze date)")
    build.add_argument("--out", type=Path, default=DEFAULT_OUT)
    return parser.parse_args(argv)


def _print(doc: dict[str, Any]) -> None:
    print(json.dumps(doc, indent=2, sort_keys=True, default=str))


def _err(code: str, message: str) -> int:
    _print({"error": {"code": code, "message": message}})
    return 2


def main(argv: Sequence[str] | None = None, *, http_client=None, sec_user_agent: str | None = None,
         now: datetime | None = None) -> int:
    args = _parse(argv)
    now = now or datetime.now(timezone.utc)
    try:
        symbols = _symbols(args)
        if args.command == "fetch":
            cik_lookup, delisted_names = None, None
            if args.delisted_cik_lookup is not None:
                if args.assets_csv is None:
                    return _err("INVALID_ARGUMENT", "--delisted-cik-lookup needs --assets-csv (names and statuses)")
                meta = load_asset_meta(args.assets_csv)
                delisted_names = {s: meta[s].name for s in symbols if meta[s].status == "inactive"}
                cik_lookup = load_cik_lookup(args.delisted_cik_lookup)
            if http_client is None:
                if sec_user_agent is None:
                    from ..evidence_providers.config import load_evidence_provider_config

                    sec_user_agent = load_evidence_provider_config().sec.user_agent_contact
                if not sec_user_agent or "@" not in sec_user_agent:
                    return _err("MISSING_CREDENTIALS", "SEC needs a contact User-Agent (sec.user_agent_contact)")
                from ..evidence_providers.http_client import HttpJsonClient
                from ..evidence_providers.rate_limits import MinIntervalRateLimiter

                http_client = HttpJsonClient(
                    base_headers={"User-Agent": sec_user_agent},
                    rate_limiter=MinIntervalRateLimiter(0.15), provider="sec-edgar",
                )
            cutoff = (datetime(args.refresh_before.year, args.refresh_before.month, args.refresh_before.day,
                               tzinfo=timezone.utc) if args.refresh_before else None)
            summary = sec.fetch_sec_filing_history(
                http_client, symbols, args.raw_dir, since=args.since, now=now, refresh_before=cutoff,
                cik_lookup=cik_lookup, delisted_names=delisted_names, require_sic=args.sic_out is not None,
            )
            sic: dict[str, Any] = {}
            if args.sic_out is not None:
                rows_written = sec.write_sic_csv(args.raw_dir, symbols, args.sic_out, validate=load_sector_csv)
                sic = {"sic_out": str(args.sic_out), "sic_rows": rows_written}
            _print({"mode": "fetch", "symbols": len(symbols), **summary.as_dict(), **sic})
            return 0 if summary.complete else 3
        rows, summary = sec.build_earnings_dates(args.raw_dir, symbols, start=args.since, end=args.end,
                                                 today=now.date())
        if not rows:
            return _err("NO_ROWS", "no report date found; run fetch first")
        sec.write_dates_csv(rows, args.out, validate=load_report_dates_csv)
        _print({
            "mode": "build", "out": str(args.out),
            "earnings_csv_sha256": hashlib.sha256(Path(args.out).read_bytes()).hexdigest(), **summary,
            "note": "Symbols without a file or without an Item 2.02 8-K get no row and stay uncovered (no entries).",
        })
        return 0
    except (EarningsExportError, EarningsSurpriseError, CikLookupError) as exc:
        return _err("EARNINGS_DATES_ERROR", str(exc))
    except BacktestError as exc:
        return _err("BACKTEST_ERROR", str(exc))


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
