"""Probe how many delisted (inactive) US common stocks Alpaca has daily bars for.

Operator-run helper for docs/volatile-swing-plan.md Step 1. Read-only: it never
touches the broker or any order endpoint.

    candidates  offline. Lists inactive US common-stock candidates from the asset export.
    fetch       the only step that calls Alpaca market data (GET daily bars). It reads
                ALPACA_MARKET_DATA_API_KEY / _SECRET from the environment, only when run.
    summarize   offline. Counts candidates with bars in the window.

Nothing here is financial advice.
"""
from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Sequence
from datetime import date, datetime, timezone
from pathlib import Path

from trading_research.backtesting.models import BacktestError
from trading_research.backtesting.volatile_universe import (
    inactive_common_stock_candidates,
    load_asset_meta,
    summarize_inactive_coverage,
)


def sample_candidates(candidates: Sequence[str], limit: int | None) -> tuple[str, ...]:
    """Deterministic, evenly spread subset (every k-th symbol of the sorted list)."""
    ordered = tuple(sorted(candidates))
    if limit is None or limit >= len(ordered):
        return ordered
    if limit <= 0:
        raise BacktestError("--limit must be positive")
    step = len(ordered) / limit
    return tuple(ordered[int(i * step)] for i in range(limit))


def probe_symbols(client, symbols: Sequence[str], *, start: date, end: date, as_of: datetime) -> dict[str, dict]:
    """Fetch daily bars per symbol; a symbol with no history or a provider error records 0 bars.

    Only the exception type name is kept: provider text may echo request details.
    """
    coverage: dict[str, dict] = {}
    for symbol in symbols:
        try:
            bars = client.get_price_history(symbol, start=start, end=end, as_of=as_of, adjustment="split")
        except Exception as exc:  # noqa: BLE001 - probe records the failure and moves on
            coverage[symbol] = {"bars": 0, "first": None, "last": None, "error": type(exc).__name__}
            continue
        dates = sorted(bar.session_date for bar in bars)
        coverage[symbol] = {
            "bars": len(dates),
            "first": dates[0].isoformat() if dates else None,
            "last": dates[-1].isoformat() if dates else None,
        }
    return coverage


def _parse(argv: Sequence[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)
    cand = sub.add_parser("candidates", help="offline: list inactive common-stock candidates")
    cand.add_argument("--assets-csv", default="data/alpaca-assets.csv")
    cand.add_argument("--limit", type=int, default=None, help="evenly spread sample size (default: all)")
    cand.add_argument("--out", required=True)
    fetch = sub.add_parser("fetch", help="OPERATOR ONLY: calls Alpaca market data")
    fetch.add_argument("--candidates", required=True)
    fetch.add_argument("--start", default="2018-01-01")
    fetch.add_argument("--end", default=date.today().isoformat())
    fetch.add_argument("--out", required=True)
    summ = sub.add_parser("summarize", help="offline: count candidates with bars in the window")
    summ.add_argument("--candidates", required=True)
    summ.add_argument("--coverage", required=True)
    summ.add_argument("--start", default="2018-01-01")
    summ.add_argument("--end", default=date.today().isoformat())
    return parser.parse_args(argv)


def _read_lines(path: str) -> list[str]:
    return [line.strip() for line in Path(path).read_text(encoding="utf-8").splitlines() if line.strip()]


def _refuse_overwrite(path: str) -> Path:
    target = Path(path)
    if target.exists():
        raise BacktestError(f"{target} already exists; refusing to overwrite")
    return target


def main(argv: Sequence[str] | None = None, *, client=None) -> int:
    args = _parse(argv)
    try:
        if args.command == "candidates":
            symbols = sample_candidates(inactive_common_stock_candidates(load_asset_meta(args.assets_csv)), args.limit)
            _refuse_overwrite(args.out).write_text("".join(f"{s}\n" for s in symbols), encoding="utf-8")
            print(f"wrote {len(symbols)} candidate symbols to {args.out}")
        elif args.command == "fetch":
            if client is None:
                from trading_research.backtesting.alpaca_history import alpaca_client_from_environment

                client = alpaca_client_from_environment()
            coverage = probe_symbols(
                client, _read_lines(args.candidates), start=date.fromisoformat(args.start),
                end=date.fromisoformat(args.end), as_of=datetime.now(timezone.utc),
            )
            _refuse_overwrite(args.out).write_text(json.dumps(coverage, sort_keys=True, indent=1) + "\n", encoding="utf-8")
            print(f"probed {len(coverage)} symbols; wrote {args.out}")
        else:
            coverage = json.loads(Path(args.coverage).read_text(encoding="utf-8"))
            summary = summarize_inactive_coverage(
                _read_lines(args.candidates), coverage,
                start=date.fromisoformat(args.start), end=date.fromisoformat(args.end),
            )
            print(json.dumps(summary, sort_keys=True, indent=1))
    except (BacktestError, OSError, ValueError) as exc:
        print(f"error: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
