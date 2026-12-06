"""Overnight GTC stop check on Alpaca PAPER (docs/volatile-swing-plan.md Step 6B,
the operator gate; docs/alpaca-capability/README.md leaves overnight GTC
survival open).

OPERATOR ONLY. Every command here talks to the Alpaca paper account through
the isolated paper runtime (paper-runtime.v3) and must be run by the operator,
never by an automated task. Nothing here can reach a live account: the runtime
client refuses any runtime that does not prove paper mode, and
`external_broker._account_check` refuses anything but `alpaca_paper`.

Three commands, in order:

1. `place` (during a regular session): one 1-share OTO GTC LIMIT BUY at a
   marketable limit the operator supplies, carrying a GTC stop-market SELL leg
   far below the market (at most half the limit), so it fills and its leg
   becomes active the same session. The check's state (ids, account
   fingerprint, placement time and session) is written to a state file
   before and after submission.
2. `observe` (on a later session): reads the order and its legs and writes
   the evidence record `attached_order_manager.load_overnight_gtc_evidence`
   validates (schema `volatile-swing-overnight-gtc-evidence.v1`). The result
   is `SURVIVED` only when the parent is filled and the GTC stop leg is still
   working after the placement session's close; otherwise `NOT_SURVIVED`
   with the reasons, which the gate refuses.
3. `flatten`: cancels the parent if unfilled, cancels the stop leg and
   confirms, then sells the one share at market (regular session only; the
   stop is never cancelled when the sale cannot follow). Re-runnable.

Recording the evidence does not open the gate: the operator still sets
`external_broker.attached_orders.overnight_gtc_evidence_path` and every
other gate condition. Research and paper-trading tooling only; not
financial advice.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sys
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Protocol, cast
from zoneinfo import ZoneInfo

from ..evaluation.market_calendar import (
    is_market_open,
    is_trading_day,
    next_trading_session,
    regular_session_close,
)
from . import external_broker as eb
from .attached_order_manager import EVIDENCE_SCHEMA, load_overnight_gtc_evidence

STATE_SCHEMA = "volatile-swing-overnight-gtc-check-state.v1"
TOOL_VERSION = "volatile-swing-overnight-gtc-check-v1"
DEFAULT_STATE_PATH = Path("data/volatile-swing-overnight-gtc-check.json")
DEFAULT_EVIDENCE_PATH = Path("docs/alpaca-capability/overnight-gtc-evidence.json")
CHECK_INTENT_ID = "overnight-gtc-check"
# "Far below market": the stop may be at most this fraction of the limit, so
# ordinary movement over one night cannot trigger it.
MAX_STOP_FRACTION = Decimal("0.5")
MARKET_TZ = ZoneInfo("America/New_York")
_WORKING = frozenset({
    "new", "accepted", "pending_new", "accepted_for_bidding", "partially_filled", "pending_replace", "calculated",
})
_TERMINAL = frozenset({"filled", "canceled", "expired", "rejected", "replaced", "done_for_day", "stopped", "suspended"})


class CheckRuntime(Protocol):
    def account_check(self, book_id: str) -> dict: ...
    def get_external_positions(self, book_id: str) -> dict: ...
    def submit_oto_order(self, payload: dict) -> dict: ...
    def get_order_with_legs(
        self, book_id: str, *, client_order_id: str | None = None, broker_order_id: str | None = None,
    ) -> dict | None: ...
    def cancel_attached_order(self, book_id: str, broker_order_id: str, account_fingerprint: str) -> dict: ...
    def submit_exit_order(self, payload: dict) -> dict: ...


class OvernightCheckError(RuntimeError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def _now(clock: Callable[[], datetime] | None) -> datetime:
    moment = clock() if clock is not None else datetime.now(timezone.utc)
    if moment.tzinfo is None:
        raise OvernightCheckError("INVALID_CLOCK", "clock must be timezone-aware")
    return moment.astimezone(timezone.utc)


def _hash(payload: object, length: int) -> str:
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str).encode()
    return hashlib.sha256(encoded).hexdigest()[:length]


def _price(value: object, name: str) -> Decimal:
    try:
        parsed = Decimal(str(value))
    except (InvalidOperation, TypeError) as exc:
        raise OvernightCheckError("INVALID_PRICE", f"{name} is not a decimal") from exc
    if not parsed.is_finite() or parsed <= 0:
        raise OvernightCheckError("INVALID_PRICE", f"{name} must be a positive price")
    tick = Decimal("0.01") if parsed >= 1 else Decimal("0.0001")
    if parsed != parsed.quantize(tick):
        raise OvernightCheckError("INVALID_PRICE", f"{name} is not on the broker's price grid ({tick})")
    return parsed


def _fingerprint(runtime: CheckRuntime, book_id: str) -> str:
    return eb._account_check(cast(eb.ExternalPaperRuntime, runtime), book_id)["account_fingerprint"]


def _session_of(moment: datetime):
    return moment.astimezone(MARKET_TZ).date()


def _read_state(path: Path) -> dict:
    try:
        state = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise OvernightCheckError("NO_CHECK_PLACED", f"no overnight check state at {path}; run `place` first")
    except (OSError, json.JSONDecodeError) as exc:
        raise OvernightCheckError("STATE_UNREADABLE", f"check state {path} is unreadable: {exc}") from exc
    if not isinstance(state, dict) or state.get("schema") != STATE_SCHEMA:
        raise OvernightCheckError("STATE_UNREADABLE", f"check state {path} does not have schema {STATE_SCHEMA}")
    return state


def _write_json(path: Path, document: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(json.dumps(document, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    temporary.replace(path)


def _stop_leg(tree: dict, preferred_id: str | None) -> dict | None:
    legs = [leg for leg in tree["legs"] if leg["broker_state"] != "replaced"]
    for leg in legs:
        if leg["broker_order_id"] == preferred_id:
            return leg
    return legs[-1] if legs else None


# ---------------------------------------------------------------------------
# place
# ---------------------------------------------------------------------------


def place_overnight_check(
    runtime: CheckRuntime, *, book_id: str, symbol: str, limit_price: str, stop_price: str, operator: str,
    state_path: Path, confirm_paper_order: bool, clock: Callable[[], datetime] | None = None,
) -> dict:
    """Place the 1-share OTO GTC check order. Refuses outside the regular
    session, without the explicit confirmation, with a stop not far below the
    limit, or while an earlier check's state file exists."""
    now = _now(clock)
    if not confirm_paper_order:
        raise OvernightCheckError("CONFIRMATION_REQUIRED", "pass --confirm-paper-order to place the paper order")
    if state_path.exists():
        raise OvernightCheckError(
            "CHECK_ALREADY_PLACED", f"{state_path} exists; observe and flatten that check, then move the file away",
        )
    if not is_market_open(now):
        raise OvernightCheckError(
            "OUTSIDE_REGULAR_SESSION", "place the check during a regular session so it fills and its leg activates",
        )
    if not isinstance(symbol, str) or not symbol.isascii() or not symbol.isupper() or not 0 < len(symbol) <= 10:
        raise OvernightCheckError("INVALID_SYMBOL", "symbol must be an upper-case ticker")
    limit = _price(limit_price, "limit_price")
    stop = _price(stop_price, "stop_price")
    if stop > limit * MAX_STOP_FRACTION:
        raise OvernightCheckError(
            "STOP_NOT_FAR_BELOW_MARKET", f"stop {stop} must be at most {MAX_STOP_FRACTION} x the limit {limit}",
        )
    operator = eb._bounded(operator, "operator", 128)
    fingerprint = _fingerprint(runtime, book_id)
    identity = {"tool": TOOL_VERSION, "book_id": book_id, "symbol": symbol, "limit": str(limit),
                "stop": str(stop), "placed": now.isoformat()}
    client_order_id = f"vsa-{book_id.lower()}-g-{_hash(identity, 32)}"
    payload_hash = _hash(identity, 64)
    state = {
        "schema": STATE_SCHEMA, "tool_version": TOOL_VERSION, "status": "SUBMITTING", "book_id": book_id,
        "symbol": symbol, "quantity": 1, "limit_price": str(limit), "stop_price": str(stop),
        "account_fingerprint": fingerprint, "parent_client_order_id": client_order_id,
        "parent_broker_order_id": None, "stop_leg_broker_order_id": None, "placed_at": now.isoformat(),
        "placed_session": _session_of(now).isoformat(), "operator": operator,
    }
    # Checkpoint first: a lost response is resolved by `observe`/`flatten`
    # through the client order id, never by placing a second order.
    _write_json(state_path, state)
    payload = {
        "book_id": book_id, "paper_order_intent_id": CHECK_INTENT_ID, "client_order_id": client_order_id,
        "symbol": symbol, "side": "BUY", "quantity": 1, "order_class": "OTO", "limit_price": str(limit),
        "stop_price": str(stop), "time_in_force": "GTC", "asset_type": "equity", "extended_hours": False,
        "payload_hash": payload_hash, "account_fingerprint": fingerprint,
        "expires_at": (now + timedelta(seconds=300)).isoformat(),
    }
    try:
        order = runtime.submit_oto_order(payload)
    except Exception as exc:
        code = str(getattr(exc, "code", type(exc).__name__))
        order = runtime.get_order_with_legs(book_id, client_order_id=client_order_id) if code != "BROKER_REJECTED" \
            else None
        if order is None:
            state.update(status="REJECTED" if code == "BROKER_REJECTED" else "UNKNOWN", error_code=code)
            _write_json(state_path, state)
            return state
    leg = _stop_leg(order, None)
    state.update(
        status="PLACED", parent_broker_order_id=order["broker_order_id"],
        stop_leg_broker_order_id=leg["broker_order_id"] if leg else None,
        placement_parent_state=order["broker_state"],
        placement_stop_leg_state=leg["broker_state"] if leg else None,
    )
    _write_json(state_path, state)
    return state


# ---------------------------------------------------------------------------
# observe
# ---------------------------------------------------------------------------


def observe_overnight_check(
    runtime: CheckRuntime, *, state_path: Path, evidence_path: Path, operator: str,
    clock: Callable[[], datetime] | None = None,
) -> dict:
    """Read the check order and its legs on a later session and write the
    evidence record. Refuses on the placement session, before its close, on
    a non-trading day, from another account, or over existing evidence."""
    now = _now(clock)
    operator = eb._bounded(operator, "operator", 128)
    state = _read_state(state_path)
    book_id = state["book_id"]
    placed_session = datetime.fromisoformat(state["placed_at"]).astimezone(MARKET_TZ).date()
    observed_session = _session_of(now)
    if not is_trading_day(observed_session) or observed_session < next_trading_session(placed_session) \
            or now < regular_session_close(placed_session).astimezone(timezone.utc):
        raise OvernightCheckError(
            "TOO_EARLY", f"observe on a trading session after {placed_session} "
                         f"(the next is {next_trading_session(placed_session)})",
        )
    if evidence_path.exists():
        raise OvernightCheckError("EVIDENCE_EXISTS", f"{evidence_path} exists; it is never overwritten")
    fingerprint = _fingerprint(runtime, book_id)
    if fingerprint != state["account_fingerprint"]:
        raise OvernightCheckError("ACCOUNT_FINGERPRINT_MISMATCH", "the runtime is on a different paper account")
    tree = runtime.get_order_with_legs(book_id, client_order_id=state["parent_client_order_id"])
    if tree is None:
        raise OvernightCheckError("ORDER_MISSING_AT_BROKER", "the check order is not visible at the broker")
    leg = _stop_leg(tree, state.get("stop_leg_broker_order_id"))
    reasons = []
    if tree["broker_state"] != "filled":
        reasons.append(f"parent is {tree['broker_state']}, not filled")
    if leg is None:
        reasons.append("no stop leg is visible")
    else:
        if leg["broker_state"] not in _WORKING:
            reasons.append(f"stop leg is {leg['broker_state']}, not working")
        if leg["time_in_force"] != "GTC":
            reasons.append(f"stop leg time in force is {leg['time_in_force']}")
        if leg["stop_price"] is None or Decimal(leg["stop_price"]) != Decimal(state["stop_price"]):
            reasons.append("stop leg price does not match the placed stop")
    evidence = {
        "schema": EVIDENCE_SCHEMA, "tool_version": TOOL_VERSION, "environment": "alpaca_paper",
        "result": "NOT_SURVIVED" if reasons else "SURVIVED", "reasons": reasons,
        "account_fingerprint": fingerprint, "symbol": state["symbol"], "quantity": 1,
        "limit_price": state["limit_price"], "stop_price": state["stop_price"],
        "parent_client_order_id": tree["client_order_id"], "parent_broker_order_id": tree["broker_order_id"],
        "stop_leg_broker_order_id": leg["broker_order_id"] if leg else None,
        "stop_leg_client_order_id": leg["client_order_id"] if leg else None,
        "placed_at": state["placed_at"], "placed_session": placed_session.isoformat(),
        "placed_by": state["operator"], "operator": operator,
        "observed_at": now.isoformat(), "observed_session": observed_session.isoformat(),
        "observed_parent_state": tree["broker_state"], "parent_submitted_at": tree["submitted_at"],
        "parent_updated_at": tree["updated_at"], "parent_average_fill_price": tree["average_fill_price"],
        "observed_stop_leg_state": leg["broker_state"] if leg else None,
        "observed_stop_leg_time_in_force": leg["time_in_force"] if leg else None,
        "stop_leg_submitted_at": leg["submitted_at"] if leg else None,
        "stop_leg_updated_at": leg["updated_at"] if leg else None,
    }
    _write_json(evidence_path, evidence)
    if not reasons:
        load_overnight_gtc_evidence(evidence_path)  # the exact check the 06f gate applies
    state.update(status="OBSERVED", observed_at=now.isoformat(), result=evidence["result"],
                 evidence_path=str(evidence_path))
    _write_json(state_path, state)
    return evidence


# ---------------------------------------------------------------------------
# flatten
# ---------------------------------------------------------------------------


def flatten_overnight_check(
    runtime: CheckRuntime, *, state_path: Path, operator: str, confirm_paper_order: bool,
    clock: Callable[[], datetime] | None = None,
) -> dict:
    """Close the check: cancel an unfilled parent, cancel and confirm the
    stop leg, then sell the share at market (A4 option 2 order). Refuses
    before cancelling anything if a share must be sold outside the regular
    session, so the stop is never removed without the sale following."""
    now = _now(clock)
    if not confirm_paper_order:
        raise OvernightCheckError("CONFIRMATION_REQUIRED", "pass --confirm-paper-order to cancel and sell")
    operator = eb._bounded(operator, "operator", 128)
    state = _read_state(state_path)
    book_id, symbol = state["book_id"], state["symbol"]
    fingerprint = _fingerprint(runtime, book_id)
    if fingerprint != state["account_fingerprint"]:
        raise OvernightCheckError("ACCOUNT_FINGERPRINT_MISMATCH", "the runtime is on a different paper account")
    tree = runtime.get_order_with_legs(book_id, client_order_id=state["parent_client_order_id"])
    actions: list[str] = []
    if tree is None:
        state.update(status="FLATTENED", flattened_at=now.isoformat(), flatten_actions=["no order at the broker"])
        _write_json(state_path, state)
        return state
    def sell_client_id(attempt: int) -> str:
        # Attempt 1 keeps the original id, so a check flattened before attempts were numbered is still found.
        identity: dict = {"flatten": state["parent_client_order_id"]}
        if attempt > 1:
            identity["attempt"] = attempt
        return f"vsa-{book_id.lower()}-gf-{_hash(identity, 32)}"

    def holdings(tree: dict) -> tuple[int, list[tuple[str, dict]], bool]:
        """(quantity to sell, every flatten SELL so far, whether one may still fill). A DAY SELL that ended
        unfilled is not resubmitted under its own id (the broker would return the ended order); the next
        attempt has the next id."""
        sells: list[tuple[str, dict]] = []
        while True:
            client_id = sell_client_id(len(sells) + 1)
            order = runtime.get_order_with_legs(book_id, client_order_id=client_id)
            if order is None:
                break
            sells.append((client_id, order))
        sold = sum(leg["filled_quantity"] for leg in tree["legs"])
        sold += sum(order["filled_quantity"] for _, order in sells)
        held = tree["filled_quantity"] - sold
        broker_position = 0
        for position in runtime.get_external_positions(book_id).get("positions", []):
            if position.get("symbol") == symbol:
                broker_position += eb._exact_int(position.get("quantity"), "broker position quantity")
        sell_pending = any(order["broker_state"] not in _TERMINAL for _, order in sells)
        return max(0, min(held, broker_position)), sells, sell_pending

    def refuse_outside_session(to_sell: int, sell_pending: bool, tree: dict) -> None:
        if to_sell > 0 and not sell_pending and not is_market_open(now):
            protected = any(leg["broker_state"] in _WORKING or leg["broker_state"] == "held" for leg in tree["legs"])
            raise OvernightCheckError(
                "OUTSIDE_REGULAR_SESSION",
                "a share is held: flatten during a regular session (the stop stays in place)" if protected else
                "a share is held and an earlier flatten SELL ended unfilled, so no stop protects it: "
                "re-run flatten in the next regular session",
            )

    to_sell, sells, sell_pending = holdings(tree)
    refuse_outside_session(to_sell, sell_pending, tree)
    if tree["broker_state"] not in _TERMINAL:
        try:
            runtime.cancel_attached_order(book_id, tree["broker_order_id"], fingerprint)
        except Exception:
            pass  # the re-read below is the only truth
        actions.append(f"parent {tree['broker_order_id']} cancel requested")
        tree = runtime.get_order_with_legs(book_id, client_order_id=state["parent_client_order_id"]) or tree
        if tree["broker_state"] not in _TERMINAL:
            # A BUY whose cancel was refused or is still `pending_cancel` can yet fill: its stop stays until the
            # broker shows it ended.
            state.update(status="FLATTEN_INCOMPLETE", flatten_actions=actions)
            _write_json(state_path, state)
            raise OvernightCheckError(
                "PARENT_CANCEL_UNCONFIRMED",
                f"the check entry's cancel is not confirmed ({tree['broker_state']}); the stop stays, re-run flatten",
            )
        # The BUY may have filled before its cancel took effect: size the sale, and the session check, afresh.
        to_sell, sells, sell_pending = holdings(tree)
        refuse_outside_session(to_sell, sell_pending, tree)
    stop_cancelled = False
    for leg in tree["legs"]:
        if leg["broker_state"] in _WORKING or leg["broker_state"] in ("held", "pending_cancel"):
            if leg["broker_state"] != "pending_cancel":
                try:
                    runtime.cancel_attached_order(book_id, leg["broker_order_id"], fingerprint)
                except Exception:
                    pass  # the re-read below is the only truth
            confirmed = runtime.get_order_with_legs(book_id, broker_order_id=leg["broker_order_id"])
            if confirmed is None or confirmed["broker_state"] not in _TERMINAL:
                state.update(status="FLATTEN_INCOMPLETE", flatten_actions=actions)
                _write_json(state_path, state)
                raise OvernightCheckError(
                    "STOP_CANCEL_UNCONFIRMED", "the stop leg cancel is not confirmed yet; re-run flatten",
                )
            actions.append(f"stop leg {leg['broker_order_id']} {confirmed['broker_state']}")
            stop_cancelled = True
    if stop_cancelled:
        # The stop may have filled while its cancel was processed: size the SELL from what is still held, or the
        # same share would be sold twice (a short at a broker that does not check the position).
        tree = runtime.get_order_with_legs(book_id, client_order_id=state["parent_client_order_id"]) or tree
        to_sell, sells, sell_pending = holdings(tree)
    if to_sell > 0 and not sell_pending:
        attempt = len(sells) + 1
        client_id = sell_client_id(attempt)
        sell_identity: dict = {"flatten": state["parent_client_order_id"], "quantity": to_sell}
        if attempt > 1:
            sell_identity["attempt"] = attempt
        order = runtime.submit_exit_order({
            "book_id": book_id, "paper_order_intent_id": CHECK_INTENT_ID, "client_order_id": client_id,
            "symbol": symbol, "side": "SELL", "quantity": to_sell, "order_type": "MARKET", "limit_price": None,
            "stop_price": None, "time_in_force": "DAY", "asset_type": "equity", "extended_hours": False,
            "payload_hash": _hash(sell_identity, 64), "account_fingerprint": fingerprint,
            "expires_at": (now + timedelta(seconds=300)).isoformat(),
        })
        prior = f" (attempt {attempt}; the previous SELL ended {sells[-1][1]['broker_state']})" if sells else ""
        actions.append(f"market SELL {to_sell} submitted{prior}: {order['broker_state']}")
        sells.append((client_id, order))
        sell_pending = order["broker_state"] not in _TERMINAL
        if order["broker_state"] == "filled":
            to_sell = 0
    last_id, last_sell = sells[-1] if sells else (None, None)
    # Done only when nothing is held and no SELL can still fill; a SELL that ended unfilled is not "working".
    done = to_sell == 0 and not sell_pending
    status = "FLATTENED" if done else "FLATTEN_SELL_WORKING" if sell_pending else "FLATTEN_SELL_UNFILLED"
    state.update(status=status, flatten_actions=actions,
                 flatten_sell_client_order_id=last_id,
                 flatten_sell_state=last_sell["broker_state"] if last_sell else None,
                 flattened_at=now.isoformat() if done else None, flattened_by=operator)
    _write_json(state_path, state)
    return state


# ---------------------------------------------------------------------------
# Operator entry (scripts/volatile_swing_overnight_gtc_check.py)
# ---------------------------------------------------------------------------


def _build_runtime():  # pragma: no cover - operator-only, starts the credentialed child
    from ..cli import REPO_ROOT, _paper_runtime_command_env
    from ..runtime.client.attached_client import AttachedOrderRuntimeClient
    from ..runtime.paper_runtime_config import load_paper_runtime_config

    config = load_paper_runtime_config()
    client = AttachedOrderRuntimeClient(
        command=list(config.command), startup_timeout_seconds=config.startup_timeout_seconds,
        request_timeout_seconds=config.request_timeout_seconds, cwd=str(REPO_ROOT),
        env=_paper_runtime_command_env(),
    )
    client.start()
    return client


def main(argv: list[str] | None = None, *, runtime_factory=None) -> int:
    parser = argparse.ArgumentParser(
        description="OPERATOR ONLY: the overnight GTC stop check on Alpaca paper (volatile_swing Step 6B gate).",
    )
    parser.add_argument("--state", type=Path, default=DEFAULT_STATE_PATH)
    parser.add_argument("--book-id", default="BASELINE", choices=("BASELINE", "ENHANCED"))
    parser.add_argument("--operator", required=True)
    commands = parser.add_subparsers(dest="command", required=True)
    place = commands.add_parser("place", help="place the 1-share OTO GTC check (regular session)")
    place.add_argument("--symbol", required=True)
    place.add_argument("--limit-price", required=True, help="a marketable BUY limit (at or above the ask)")
    place.add_argument("--stop-price", required=True, help=f"at most {MAX_STOP_FRACTION} x the limit")
    place.add_argument("--confirm-paper-order", action="store_true")
    observe = commands.add_parser("observe", help="read the order and legs on a later session; write evidence")
    observe.add_argument("--evidence", type=Path, default=DEFAULT_EVIDENCE_PATH)
    flatten = commands.add_parser("flatten", help="cancel the stop leg, then sell the share (regular session)")
    flatten.add_argument("--confirm-paper-order", action="store_true")
    args = parser.parse_args(argv)
    runtime = (runtime_factory or _build_runtime)()
    try:
        if args.command == "place":
            result = place_overnight_check(
                runtime, book_id=args.book_id, symbol=args.symbol, limit_price=args.limit_price,
                stop_price=args.stop_price, operator=args.operator, state_path=args.state,
                confirm_paper_order=args.confirm_paper_order,
            )
        elif args.command == "observe":
            result = observe_overnight_check(runtime, state_path=args.state, evidence_path=args.evidence,
                                             operator=args.operator)
        else:
            result = flatten_overnight_check(runtime, state_path=args.state, operator=args.operator,
                                             confirm_paper_order=args.confirm_paper_order)
    except (OvernightCheckError, eb.ExternalPaperError) as exc:
        print(json.dumps({"error": exc.code, "message": exc.message}), file=sys.stderr)
        return 2
    finally:
        shutdown = getattr(runtime, "shutdown", None)
        if callable(shutdown):
            shutdown()
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0
