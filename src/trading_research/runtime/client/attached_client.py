"""Main-process paper-runtime.v3 client for attached (OTO / GTC stop) orders
(docs/volatile-swing-plan.md Step 6B; docs/alpaca-capability/README.md A2-A4).

`AttachedOrderRuntimeClient` is a `RuntimeClient` that speaks
paper-runtime.v3 and adds the five attached-order operations. Every order it
returns is re-validated here (`parse_attached_order`) before it reaches
`paper_books`: the exact Alpaca `broker_state` must be one this process
understands, quantities must be whole, a parent's legs must be stop-market
SELLs for the parent's symbol, and every response must be paper scoped and
echo the requested book and account. Anything else fails closed with
`ProtocolViolationError`.

Independent of `trading_paper_runtime.attached_orders` (no code crosses the
process boundary); both sides agree only on the JSON shape. No LumiBot,
alpaca-py, credential or model import.
"""
from __future__ import annotations

from decimal import Decimal, InvalidOperation

from .errors import ProtocolViolationError, RuntimeCapabilityError
from .process_client import _RETRYABLE_ON_TIMEOUT, RuntimeClient

ATTACHED_PROTOCOL_VERSION = "paper-runtime.v3"

# Exact Alpaca order states (lower case), matching the runtime's
# `ALPACA_ORDER_STATES`. `held` is an OTO leg waiting for its parent.
ALPACA_ORDER_STATES = frozenset({
    "new", "accepted", "pending_new", "accepted_for_bidding", "partially_filled", "filled",
    "done_for_day", "canceled", "expired", "pending_cancel", "stopped", "rejected", "suspended",
    "calculated", "replaced", "pending_replace", "held",
})
HELD_STATE = "held"
TERMINAL_STATES = frozenset({
    "filled", "canceled", "expired", "rejected", "replaced", "done_for_day", "stopped", "suspended",
})
# Working at the broker; for a SELL, these hold shares. A `held` leg does not.
WORKING_STATES = frozenset({
    "new", "accepted", "pending_new", "accepted_for_bidding", "partially_filled",
    "pending_cancel", "pending_replace", "calculated",
})

_ORDER_FIELDS = frozenset({
    "broker_order_id", "client_order_id", "parent_broker_order_id", "order_class", "order_type",
    "symbol", "side", "quantity", "filled_quantity", "average_fill_price", "limit_price", "stop_price",
    "time_in_force", "status", "broker_state", "submitted_at", "updated_at", "replaces", "replaced_by",
    "filled_at", "legs",
})
_ENVELOPE_FIELDS = frozenset({"provider", "environment", "book_id", "account_fingerprint"})


def _whole(value: object, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ProtocolViolationError(f"attached order {name} must be a non-negative int, got {value!r}")
    return value


def _price(value: object, name: str) -> str | None:
    if value is None:
        return None
    try:
        parsed = Decimal(str(value))
    except (InvalidOperation, TypeError) as exc:
        raise ProtocolViolationError(f"attached order {name} is not a decimal: {value!r}") from exc
    if not parsed.is_finite() or parsed <= 0:
        raise ProtocolViolationError(f"attached order {name} must be a positive finite decimal, got {value!r}")
    return str(value)


def _text(value: object, name: str, *, optional: bool = False) -> str | None:
    if value is None and optional:
        return None
    if not isinstance(value, str) or not value or len(value) > 256:
        raise ProtocolViolationError(f"attached order {name} must be a non-empty string")
    return value


def parse_attached_order(raw: object, *, is_leg: bool = False) -> dict:
    """Validate one attached-order payload (with its legs) and return a
    plain dict copy. Fails closed on any unknown state, shape or value."""
    if not isinstance(raw, dict) or set(raw) != _ORDER_FIELDS:
        raise ProtocolViolationError("attached order payload has an unexpected shape")
    state = raw["broker_state"]
    if state not in ALPACA_ORDER_STATES:
        raise ProtocolViolationError(f"unrecognized broker order state {state!r} — fail closed")
    if raw["order_class"] not in ("SIMPLE", "OTO") or raw["order_type"] not in ("LIMIT", "MARKET", "STOP"):
        raise ProtocolViolationError("attached order class/type is not supported")
    if raw["side"] not in ("BUY", "SELL") or raw["time_in_force"] not in ("DAY", "GTC"):
        raise ProtocolViolationError("attached order side/time_in_force is not supported")
    quantity = _whole(raw["quantity"], "quantity")
    filled = _whole(raw["filled_quantity"], "filled_quantity")
    if quantity <= 0 or filled > quantity:
        raise ProtocolViolationError("attached order quantity/filled_quantity is out of range")
    order = {
        "broker_order_id": _text(raw["broker_order_id"], "broker_order_id"),
        "client_order_id": _text(raw["client_order_id"], "client_order_id"),
        "parent_broker_order_id": _text(raw["parent_broker_order_id"], "parent_broker_order_id", optional=True),
        "order_class": raw["order_class"], "order_type": raw["order_type"],
        "symbol": _text(raw["symbol"], "symbol"), "side": raw["side"],
        "quantity": quantity, "filled_quantity": filled,
        "average_fill_price": _price(raw["average_fill_price"], "average_fill_price"),
        "limit_price": _price(raw["limit_price"], "limit_price"),
        "stop_price": _price(raw["stop_price"], "stop_price"),
        "time_in_force": raw["time_in_force"], "status": _text(raw["status"], "status"),
        "broker_state": state,
        "submitted_at": _text(raw["submitted_at"], "submitted_at"),
        "updated_at": _text(raw["updated_at"], "updated_at"),
        "replaces": _text(raw["replaces"], "replaces", optional=True),
        "replaced_by": _text(raw["replaced_by"], "replaced_by", optional=True),
        "filled_at": _text(raw["filled_at"], "filled_at", optional=True),
        "legs": [],
    }
    if filled > 0 and order["average_fill_price"] is None:
        raise ProtocolViolationError("attached order with fills requires average_fill_price")
    if order["order_type"] == "STOP" and order["stop_price"] is None:
        raise ProtocolViolationError("a STOP order requires stop_price")
    if order["order_type"] == "LIMIT" and order["limit_price"] is None:
        raise ProtocolViolationError("a LIMIT order requires limit_price")
    legs = raw["legs"]
    if not isinstance(legs, list) or len(legs) > 10 or (is_leg and legs):
        raise ProtocolViolationError("attached order legs must be a short list (and a leg has none)")
    for leg_raw in legs:
        leg = parse_attached_order(leg_raw, is_leg=True)
        if (leg["parent_broker_order_id"] != order["broker_order_id"] or leg["order_type"] != "STOP"
                or leg["side"] != "SELL" or leg["symbol"] != order["symbol"]):
            raise ProtocolViolationError("an attached leg must be a stop SELL of its parent's symbol")
        order["legs"].append(leg)
    if order["legs"] and not (order["order_class"] == "OTO" and order["side"] == "BUY"):
        raise ProtocolViolationError("only an OTO BUY parent may carry legs")
    return order


class AttachedOrderRuntimeClient(RuntimeClient):
    """paper-runtime.v3: the v2 operations plus attached orders. Paper only:
    `start()` refuses a runtime that does not prove paper mode (inherited)
    or does not report the attached-order capability without brackets."""

    protocol_version = ATTACHED_PROTOCOL_VERSION
    # A tree read is the documented way to resolve an ambiguous mutation.
    retryable_on_timeout = _RETRYABLE_ON_TIMEOUT | {"GET_ORDER_WITH_LEGS"}

    def start(self) -> None:
        super().start()
        capability = (self.last_capabilities or {}).get("attached_orders")
        if not isinstance(capability, dict) or capability.get("bracket") is not False:
            raise RuntimeCapabilityError("runtime does not offer attached OTO orders (without brackets)")
        if capability.get("extended_hours") is not False or capability.get("order_classes") != ["OTO"]:
            raise RuntimeCapabilityError("runtime attached-order capability is outside the allowed scope")

    @staticmethod
    def _envelope(result: object, book_id: str, account_fingerprint: str | None) -> dict:
        if not isinstance(result, dict) or not _ENVELOPE_FIELDS <= set(result):
            raise ProtocolViolationError("attached-order response envelope is malformed")
        if result["provider"] != "alpaca_paper" or result["environment"] != "paper":
            raise ProtocolViolationError("attached-order response is not Alpaca paper scoped")
        if result["book_id"] != book_id:
            raise ProtocolViolationError("attached-order response echoes the wrong book")
        if account_fingerprint is not None and result["account_fingerprint"] != account_fingerprint:
            raise ProtocolViolationError("attached-order response echoes the wrong account")
        return result

    def submit_oto_order(self, payload: dict) -> dict:
        result = self._envelope(
            self._request("SUBMIT_OTO_ORDER", payload), payload["book_id"], payload["account_fingerprint"],
        )
        if set(result) != _ENVELOPE_FIELDS | {"order"}:
            raise ProtocolViolationError("SUBMIT_OTO_ORDER response has an unexpected shape")
        return parse_attached_order(result["order"])

    def get_order_with_legs(
        self, book_id: str, *, client_order_id: str | None = None, broker_order_id: str | None = None,
    ) -> dict | None:
        if (client_order_id is None) == (broker_order_id is None):
            raise ValueError("give exactly one of client_order_id or broker_order_id")
        payload: dict = {"book_id": book_id}
        if client_order_id is not None:
            payload["client_order_id"] = client_order_id
        else:
            payload["broker_order_id"] = broker_order_id
        result = self._envelope(self._request("GET_ORDER_WITH_LEGS", payload), book_id, None)
        if set(result) != _ENVELOPE_FIELDS | {"order", "found"} or not isinstance(result["found"], bool):
            raise ProtocolViolationError("GET_ORDER_WITH_LEGS response has an unexpected shape")
        if not result["found"]:
            if result["order"] is not None:
                raise ProtocolViolationError("GET_ORDER_WITH_LEGS reported not found with an order")
            return None
        order = parse_attached_order(result["order"])
        if client_order_id is not None and order["client_order_id"] != client_order_id:
            raise ProtocolViolationError("GET_ORDER_WITH_LEGS returned a different client order")
        if broker_order_id is not None and order["broker_order_id"] != broker_order_id:
            raise ProtocolViolationError("GET_ORDER_WITH_LEGS returned a different broker order")
        return order

    def cancel_attached_order(self, book_id: str, broker_order_id: str, account_fingerprint: str) -> dict:
        payload = {"book_id": book_id, "account_fingerprint": account_fingerprint, "broker_order_id": broker_order_id}
        result = self._envelope(self._request("CANCEL_ATTACHED_ORDER", payload), book_id, account_fingerprint)
        order = parse_attached_order(result.get("order"))
        if order["broker_order_id"] != broker_order_id:
            raise ProtocolViolationError("CANCEL_ATTACHED_ORDER returned a different order")
        return order

    def replace_stop_order(self, payload: dict) -> dict:
        result = self._envelope(
            self._request("REPLACE_STOP_ORDER", payload), payload["book_id"], payload["account_fingerprint"],
        )
        replaced = parse_attached_order(result.get("replaced"), is_leg=True)
        replacement = parse_attached_order(result.get("order"), is_leg=True)
        if replaced["broker_order_id"] != payload["broker_order_id"] or replacement["replaces"] != payload["broker_order_id"]:
            raise ProtocolViolationError("REPLACE_STOP_ORDER response does not describe the requested replacement")
        return {"replaced": replaced, "order": replacement}

    def submit_exit_order(self, payload: dict) -> dict:
        result = self._envelope(
            self._request("SUBMIT_EXIT_ORDER", payload), payload["book_id"], payload["account_fingerprint"],
        )
        order = parse_attached_order(result.get("order"))
        if order["client_order_id"] != payload["client_order_id"] or order["side"] != "SELL":
            raise ProtocolViolationError("SUBMIT_EXIT_ORDER returned a different order")
        return order
