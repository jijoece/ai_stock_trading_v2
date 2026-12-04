"""D19 soak report for the volatile_swing Alpaca paper book (docs/volatile-swing-plan.md
Step 6B, stage 7).

Read-only. It reads the book's database (opened read-only by the operator
entry) and, optionally, a daily-bar snapshot already on disk for session
opens. No network, no broker, no credentials, no model.

Evidence: the broker fills the attached-order manager appends to
`paper_external_broker_fills` (`attached_order_manager.record_broker_fills`),
grouped by entry (one OTO entry per approved intent = one round trip once
everything it bought is sold).

Per-fill paper slippage is measured against the price the backtest engine
would have filled at before its own slippage, signed so positive is adverse:

* entry (LIMIT BUY): the limit, or the session open when it is below the
  limit; allowance `slippage_bps`.
* stop (a stop leg or re-placed stop): the stop, or the session open when it
  gapped below the stop; allowance `slippage_bps x stop_slippage_multiplier`.
* signal / time / operator exit (MARKET SELL): the session open, which needs
  the snapshot; allowance `slippage_bps`.
* corrective SELLs (ADR 0010 A5 incidents) are reported but not measured:
  the backtest has no such order.

D19 passes only when all hold: at least 3 calendar months from the first
entry fill to the last fill; at least 30 closed round trips; the mean
adverse slippage of normal fills within `slippage_bps` and of stop fills
within the stop allowance, with every measured fill referenced; and the
mean closed round-trip P&L (expectancy) not below zero; and no broker
fill left unrecorded because its time could not be recovered. Research and
paper-trading tooling only; not financial advice.
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date, datetime, timezone
from decimal import Decimal
from pathlib import Path
from zoneinfo import ZoneInfo

from ..paper_books.attached_order_manager import STATUS_FILL_TIME_UNRECOVERABLE, broker_stop_price
from ..storage.strategy_bridge_repositories import get_strategy_link

REPORT_SCHEMA = "volatile-swing-d19-soak-report.v1"
MARKET_TZ = ZoneInfo("America/New_York")
MIN_MONTHS = 3
MIN_ROUND_TRIPS = 30
FILL_ENTRY = "ENTRY"
FILL_STOP = "STOP"
FILL_EXIT = "EXIT"
FILL_CORRECTIVE = "CORRECTIVE"
_BPS = Decimal("10000")


@dataclass(frozen=True)
class SoakAssumptions:
    slippage_bps: Decimal = Decimal("10")
    stop_slippage_multiplier: Decimal = Decimal("2")

    @property
    def stop_bps(self) -> Decimal:
        return self.slippage_bps * self.stop_slippage_multiplier


def _add_months(start: date, months: int) -> date:
    month_index = start.month - 1 + months
    year, month = start.year + month_index // 12, month_index % 12 + 1
    for day in (start.day, 30, 29, 28):
        try:
            return date(year, month, day)
        except ValueError:
            continue
    raise ValueError("unreachable")


def _session(value: str) -> date:
    moment = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(MARKET_TZ).date()


def _tracked_entries(conn: sqlite3.Connection, book_id: str) -> list[tuple[str, str, str]]:
    prefix = f"vsa-{book_id.lower()}-e-"
    rows = conn.execute(
        "SELECT client_order_id, paper_order_intent_id, limit_price, MIN(rowid) AS first "
        "FROM paper_external_order_events WHERE book_id = ? AND client_order_id LIKE ? "
        "GROUP BY client_order_id ORDER BY first", (book_id, prefix + "%"),
    ).fetchall()
    return [(row[0], row[1], row[2]) for row in rows]


def _stop_level(conn: sqlite3.Connection, book_id: str, intent_id: str) -> Decimal | None:
    levels: list[Decimal] = []
    link = get_strategy_link(conn, book_id, intent_id)
    source = (link.allocation_stop or link.strategy_stop) if link is not None else None
    if source is not None:
        levels.append(broker_stop_price(Decimal(str(source))))
    for (price,) in conn.execute(
        "SELECT DISTINCT limit_price FROM paper_external_order_events WHERE book_id = ? "
        "AND paper_order_intent_id = ? AND client_order_id LIKE ?",
        (book_id, intent_id, f"vsa-{book_id.lower()}-r-%"),
    ).fetchall():
        try:
            levels.append(Decimal(price))
        except ArithmeticError:
            continue
    return max(levels) if levels else None


def _classify(book_id: str, side: str, client_order_id: str) -> str:
    if side == "BUY":
        return FILL_ENTRY
    if client_order_id.startswith(f"vsa-{book_id.lower()}-x-"):
        return FILL_EXIT
    if client_order_id.startswith(f"vsa-{book_id.lower()}-c-"):
        return FILL_CORRECTIVE
    return FILL_STOP


def _mean(values: list[Decimal]) -> Decimal | None:
    return sum(values, Decimal("0")) / len(values) if values else None


def _text(value: Decimal | None, places: str = "0.01") -> str | None:
    return None if value is None else str(value.quantize(Decimal(places)))


def build_soak_report(
    conn: sqlite3.Connection, *, book_id: str = "BASELINE", assumptions: SoakAssumptions | None = None,
    opens: Mapping[tuple[str, date], Decimal] | None = None, generated_at: datetime | None = None,
) -> dict:
    """The D19 report over one book. Pure read of `conn` (and `opens`)."""
    assumptions = assumptions or SoakAssumptions()
    opens = opens or {}
    fills_out: list[dict] = []
    trips: list[dict] = []
    for entry_client_id, intent_id, entry_limit in _tracked_entries(conn, book_id):
        rows = conn.execute(
            "SELECT * FROM paper_external_broker_fills WHERE book_id = ? AND paper_order_intent_id = ? "
            "ORDER BY filled_at, external_fill_id", (book_id, intent_id),
        ).fetchall()
        if not rows:
            continue
        limit = Decimal(entry_limit)
        stop = _stop_level(conn, book_id, intent_id)
        bought = sold = Decimal("0")
        cost = proceeds = Decimal("0")
        symbol = rows[0]["symbol"]
        for row in rows:
            quantity, price = Decimal(row["quantity"]), Decimal(row["price"])
            kind = _classify(book_id, row["side"], row["client_order_id"])
            session = _session(row["filled_at"])
            session_open = opens.get((row["symbol"], session))
            reference: Decimal | None
            # The engine's entry and stop references are min(level, session open). Without the open the
            # reference is unknown, never the bare limit or stop: substituting those would hide the slippage of a
            # gap through the level and count the fill as referenced. Such a fill fails the cost criterion as
            # unreferenced until a snapshot covering its session is passed.
            if kind == FILL_ENTRY:
                reference = min(limit, session_open) if session_open is not None else None
                adverse = (price - reference) / reference * _BPS if reference is not None else None
                allowance: Decimal | None = assumptions.slippage_bps
                bought += quantity
                cost += quantity * price
            else:
                sold += quantity
                proceeds += quantity * price
                if kind == FILL_STOP and stop is not None:
                    reference = min(stop, session_open) if session_open is not None else None
                    allowance = assumptions.stop_bps
                elif kind == FILL_EXIT:
                    reference = session_open
                    allowance = assumptions.slippage_bps
                else:
                    reference, allowance = None, None
                adverse = (reference - price) / reference * _BPS if reference is not None else None
            fills_out.append({
                "entry_client_order_id": entry_client_id, "client_order_id": row["client_order_id"],
                "broker_order_id": row["broker_order_id"], "symbol": row["symbol"], "side": row["side"],
                "kind": kind, "session": session.isoformat(), "quantity": str(quantity), "price": str(price),
                "reference_price": None if reference is None else str(reference),
                "adverse_slippage_bps": _text(adverse), "allowance_bps": None if allowance is None else str(allowance),
                "within_allowance": None if adverse is None or allowance is None else adverse <= allowance,
                "measured": kind != FILL_CORRECTIVE,
            })
        first_session = _session(rows[0]["filled_at"])
        last_session = _session(rows[-1]["filled_at"])
        closed = bought > 0 and sold == bought
        trips.append({
            "entry_client_order_id": entry_client_id, "paper_order_intent_id": intent_id, "symbol": symbol,
            "entry_session": first_session.isoformat(), "last_fill_session": last_session.isoformat(),
            "bought": str(bought), "sold": str(sold), "closed": closed,
            "pnl_usd": str((proceeds - cost).quantize(Decimal("0.01"))) if closed else None,
            "return_fraction": _text((proceeds - cost) / cost, "0.000001") if closed and cost > 0 else None,
        })
    return _evaluate(book_id, assumptions, fills_out, trips, generated_at or datetime.now(timezone.utc),
                     unrecoverable=_unrecoverable_fills(conn, book_id))


def _unrecoverable_fills(conn: sqlite3.Connection, book_id: str) -> list[dict]:
    """Broker fill increments the manager could not date and so never recorded
    (`FILL_TIME_UNRECOVERABLE`). The fills table is incomplete while any exist,
    so no trip, P&L or slippage figure can be certified from it; resolving the
    alert does not add the missing fill."""
    rows = conn.execute(
        "SELECT client_order_id, details_json, created_at FROM paper_external_reconciliations "
        "WHERE book_id = ? AND status = ? ORDER BY created_at",
        (book_id, STATUS_FILL_TIME_UNRECOVERABLE),
    ).fetchall()
    # Every management pass re-records the same increment: count each broker order once.
    seen: dict[str, dict] = {}
    for row in rows:
        details = json.loads(row["details_json"])
        for item in details.get("orders") or [{}]:
            key = str(item.get("broker_order_id") or row["client_order_id"])
            seen.setdefault(key, {"scope": row["client_order_id"], "first_seen": row["created_at"], **item})
    return list(seen.values())


def _evaluate(book_id: str, assumptions: SoakAssumptions, fills: list[dict], trips: list[dict],
              generated_at: datetime, *, unrecoverable: list[dict] | None = None) -> dict:
    unrecoverable = unrecoverable or []
    closed = [trip for trip in trips if trip["closed"]]
    pnls = [Decimal(trip["pnl_usd"]) for trip in closed]
    expectancy = _mean(pnls)
    entry_sessions = [date.fromisoformat(fill["session"]) for fill in fills if fill["kind"] == FILL_ENTRY]
    all_sessions = [date.fromisoformat(fill["session"]) for fill in fills]
    first = min(entry_sessions) if entry_sessions else None
    last = max(all_sessions) if all_sessions else None
    span_days = (last - first).days if first and last else 0
    months_ok = bool(first and last and last >= _add_months(first, MIN_MONTHS))

    measured = [fill for fill in fills if fill["measured"]]
    unreferenced = [fill for fill in measured if fill["adverse_slippage_bps"] is None]
    normal = [Decimal(f["adverse_slippage_bps"]) for f in measured
              if f["kind"] in (FILL_ENTRY, FILL_EXIT) and f["adverse_slippage_bps"] is not None]
    stops = [Decimal(f["adverse_slippage_bps"]) for f in measured
             if f["kind"] == FILL_STOP and f["adverse_slippage_bps"] is not None]
    normal_mean, stop_mean = _mean(normal), _mean(stops)
    slippage_reasons = []
    if not measured:
        slippage_reasons.append("no measured fills")
    if unreferenced:
        slippage_reasons.append(f"{len(unreferenced)} fill(s) have no reference price (pass --bars-snapshot "
                                "covering their sessions)")
    if normal_mean is not None and normal_mean > assumptions.slippage_bps:
        slippage_reasons.append(f"mean entry/exit slippage {_text(normal_mean)} bps > {assumptions.slippage_bps}")
    if stop_mean is not None and stop_mean > assumptions.stop_bps:
        slippage_reasons.append(f"mean stop slippage {_text(stop_mean)} bps > {assumptions.stop_bps}")

    criteria = [
        {"name": "calendar_span", "threshold": f">= {MIN_MONTHS} months",
         "value": {"first_entry_session": first.isoformat() if first else None,
                   "last_fill_session": last.isoformat() if last else None, "days": span_days},
         "passed": months_ok},
        {"name": "round_trips", "threshold": f">= {MIN_ROUND_TRIPS} closed", "value": len(closed),
         "passed": len(closed) >= MIN_ROUND_TRIPS},
        {"name": "slippage_within_assumption",
         "threshold": f"mean <= {assumptions.slippage_bps} bps (entries, exits); <= {assumptions.stop_bps} bps (stops)",
         "value": {"entry_exit_mean_bps": _text(normal_mean), "stop_mean_bps": _text(stop_mean),
                   "measured_fills": len(measured), "unreferenced_fills": len(unreferenced),
                   "fills_over_allowance": sum(1 for f in measured if f["within_allowance"] is False)},
         "passed": not slippage_reasons, "reasons": slippage_reasons},
        {"name": "expectancy", "threshold": ">= 0 USD per closed round trip",
         "value": _text(expectancy), "passed": expectancy is not None and expectancy >= 0},
        {"name": "fill_evidence_complete", "threshold": "no broker fill left unrecorded (FILL_TIME_UNRECOVERABLE)",
         "value": {"unrecoverable_fills": len(unrecoverable)}, "passed": not unrecoverable,
         "reasons": [f"{len(unrecoverable)} broker fill increment(s) could not be dated and are missing from the "
                     "fills table; trips and P&L are incomplete"] if unrecoverable else []},
    ]
    return {
        "schema": REPORT_SCHEMA, "book_id": book_id, "strategy_id": "volatile_swing",
        "generated_at": generated_at.isoformat(),
        "assumptions": {"slippage_bps": str(assumptions.slippage_bps),
                        "stop_slippage_multiplier": str(assumptions.stop_slippage_multiplier)},
        "round_trips": {"closed": len(closed), "open": len(trips) - len(closed),
                        "wins": sum(1 for pnl in pnls if pnl > 0), "total_pnl_usd": _text(sum(pnls, Decimal("0")))},
        "criteria": criteria,
        "d19": "PASS" if all(criterion["passed"] for criterion in criteria) else "FAIL",
        "trips": trips, "fills": fills,
        "note": "Paper evidence of execution and costs only; not financial advice.",
    }


def opens_from_snapshot(path: Path) -> dict[tuple[str, date], Decimal]:
    """Session opens from a daily-bar snapshot already on disk (no fetch).
    Only unadjusted (`raw`) snapshots are accepted: split- or dividend-adjusted
    opens are rescaled by events after the fill, so they are not the prices
    paper orders filled at and are compared against."""
    from ..backtesting.alpaca_history import read_snapshot

    snapshot = read_snapshot(path)
    if snapshot.adjustment != "raw":
        raise ValueError(f"a {snapshot.adjustment!r}-adjusted snapshot cannot price paper fills; use raw bars")
    return {(symbol, bar.session_date): bar.open
            for symbol, bars in snapshot.bars_by_symbol.items() for bar in bars}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Read-only D19 soak report for the volatile_swing paper book.")
    parser.add_argument("--db", type=Path, default=Path("data/volatile-swing-paper.sqlite3"))
    parser.add_argument("--book-id", default="BASELINE", choices=("BASELINE", "ENHANCED"))
    parser.add_argument("--strategies-config", type=Path, default=None)
    parser.add_argument("--bars-snapshot", type=Path, action="append", default=[],
                        help="daily-bar snapshot(s) on disk for session opens (repeatable)")
    parser.add_argument("--output", type=Path, default=None, help="also write the JSON report here")
    args = parser.parse_args(argv)
    from ..strategies.config import load_volatile_swing_config

    scanner = load_volatile_swing_config(args.strategies_config)
    assumptions = SoakAssumptions(scanner.slippage_bps, scanner.stop_slippage_multiplier)
    opens: dict[tuple[str, date], Decimal] = {}
    for snapshot in args.bars_snapshot:
        opens.update(opens_from_snapshot(snapshot))
    if not args.db.exists():
        print(json.dumps({"error": "DB_NOT_FOUND", "message": f"{args.db} does not exist"}), file=sys.stderr)
        return 2
    conn = sqlite3.connect(f"file:{args.db.resolve()}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    try:
        report = build_soak_report(conn, book_id=args.book_id, assumptions=assumptions, opens=opens)
    finally:
        conn.close()
    text = json.dumps(report, indent=2, sort_keys=True)
    if args.output is not None:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(text + "\n", encoding="utf-8")
    print(text)
    return 0 if report["d19"] == "PASS" else 1
