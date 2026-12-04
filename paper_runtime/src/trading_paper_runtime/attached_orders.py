"""paper-runtime.v3 attached-order contract (docs/volatile-swing-plan.md
Step 6B; docs/alpaca-capability/README.md findings A2-A4 and 1-8).

What this models, and why
-------------------------
* **OTO only, never bracket.** An OTO entry is a LIMIT BUY parent with one
  stop-market SELL leg. One time in force covers every leg (A3), so the
  entry is GTC: a DAY entry cannot carry a GTC stop, and a DAY stop expires
  at the close, leaving the position uncovered overnight. Brackets are not
  offered: their stop leg reads `held` after the fill and was not shown to
  protect the position (finding 5).
* **Legs are read through their parent** (finding 8): open-order queries do
  not list a `held` leg on its own, so every attached read is a nested read
  of the parent, which carries its legs.
* **Cancelling a parent cancels its held legs** (finding 2).
* **Replace creates a new order** (finding 1): the old order becomes
  `replaced` with `replaced_by` set; the new one carries `replaces`. A stop
  replacement may keep or raise the stop, never lower it (volatile_swing
  never trails; the replace path only refreshes or tightens a stop).
* **A resting stop holds its shares** (A4): a competing SELL is refused by
  the broker. Exits therefore cancel the stop first (A4 option 2); this
  module only provides the plain SELL used after that cancel.

Every payload is plain JSON-safe primitives and fails closed on anything it
cannot normalize — the same posture as `models.py`/`normalization.py`.
Nothing here imports LumiBot or alpaca-py.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from typing import Any

from .errors import ErrorCode, RuntimeOperationError
from .normalization import (
    normalize_broker_reportable_status,
    normalize_exact_int,
    normalize_optional_decimal_string,
    normalize_positive_decimal_string,
    normalize_side,
    normalize_time_in_force,
    normalize_timestamp_string,
)

# The raw Alpaca order states this runtime understands, verbatim (lowercase).
# Must equal the key set of `lumibot_gateway._ALPACA_STATUS_MAP` (tested).
# `broker_state` carries one of these exactly; the coarser normalized
# `status` alone cannot tell `held` from `new`, or `replaced` from `new`.
ALPACA_ORDER_STATES = (
    "new",
    "accepted",
    "pending_new",
    "accepted_for_bidding",
    "partially_filled",
    "filled",
    "done_for_day",
    "canceled",
    "expired",
    "pending_cancel",
    "stopped",
    "rejected",
    "suspended",
    "calculated",
    "replaced",
    "pending_replace",
    "held",
)

HELD_STATE = "held"
# States after which an order can no longer fill, be cancelled or replaced.
TERMINAL_STATES = frozenset({"filled", "canceled", "expired", "rejected", "replaced", "done_for_day", "stopped", "suspended"})
# States in which an order is working at the broker (and, for a SELL, holds
# shares). `held` is deliberately excluded: a held leg is not yet active.
WORKING_STATES = frozenset({
    "new", "accepted", "pending_new", "accepted_for_bidding", "partially_filled",
    "pending_cancel", "pending_replace", "calculated",
})

ORDER_CLASSES = ("SIMPLE", "OTO")
ORDER_TYPES = ("LIMIT", "MARKET", "STOP")
BOOK_IDS = ("BASELINE", "ENHANCED")

# Exit order rules: which time in force each SELL order type accepts.
# MARKET is DAY only. STOP is GTC only (it re-places protection that must
# survive the close). LIMIT may be DAY or GTC.
EXIT_TIME_IN_FORCE: dict[str, tuple[str, ...]] = {
    "LIMIT": ("DAY", "GTC"),
    "MARKET": ("DAY",),
    "STOP": ("GTC",),
}

# Reported by `capabilities` under paper-runtime.v3 only.
ATTACHED_ORDERS_CAPABILITY: dict[str, Any] = {
    "order_classes": ["OTO"],
    "bracket": False,
    "entry": {"side": "BUY", "order_type": "LIMIT", "time_in_force": ["GTC"]},
    "leg": {"side": "SELL", "order_type": "STOP", "time_in_force": "parent"},
    "exit": {
        "side": "SELL",
        "order_types": {key: list(value) for key, value in EXIT_TIME_IN_FORCE.items()},
    },
    "stop_replacement": "raise_or_keep_only",
    "extended_hours": False,
}

_SYMBOL_PATTERN = re.compile(r"^[A-Z][A-Z0-9.]{0,9}$")


def _fail(message: str, code: str = ErrorCode.VALIDATION_FAILED) -> RuntimeOperationError:
    return RuntimeOperationError(code, message, retryable=False)


def _require(condition: bool, message: str) -> None:
    if not condition:
        raise _fail(message)


# --- payload field helpers -------------------------------------------------


def require_exact_fields(payload: dict, expected: set[str]) -> None:
    if not isinstance(payload, dict):
        raise _fail("payload must be a JSON object", ErrorCode.MALFORMED_PAYLOAD)
    missing = expected - set(payload)
    extra = set(payload) - expected
    if missing or extra:
        detail = []
        if missing:
            detail.append(f"missing {sorted(missing)}")
        if extra:
            detail.append(f"unexpected {sorted(extra)}")
        raise _fail("; ".join(detail), ErrorCode.MALFORMED_PAYLOAD)


def require_str(payload: dict, name: str) -> str:
    value = payload.get(name)
    if not isinstance(value, str) or not value:
        raise _fail(f"{name} must be a non-empty string", ErrorCode.MALFORMED_PAYLOAD)
    return value


def require_book_id(payload: dict) -> str:
    book_id = require_str(payload, "book_id")
    if book_id not in BOOK_IDS:
        raise _fail("book_id must be BASELINE or ENHANCED", ErrorCode.MALFORMED_PAYLOAD)
    return book_id


def require_symbol(payload: dict) -> str:
    symbol = require_str(payload, "symbol")
    _require(bool(_SYMBOL_PATTERN.match(symbol)), f"symbol {symbol!r} is not an upper-case equity ticker")
    return symbol


def require_quantity(payload: dict) -> int:
    quantity = payload.get("quantity")
    if not isinstance(quantity, int) or isinstance(quantity, bool):
        raise _fail("quantity must be an int", ErrorCode.MALFORMED_PAYLOAD)
    _require(quantity > 0, "quantity must be a positive whole number (no fractional shares)")
    return quantity


def normalize_order_price(value: object, name: str) -> str:
    """A positive, finite decimal string on Alpaca's equity price grid:
    at most 2 decimal places at or above $1.00, at most 4 below. A price
    off the grid is refused here rather than rejected (or silently rounded)
    by the broker."""
    if not isinstance(value, str) or not value:
        raise _fail(f"{name} must be a non-empty decimal string", ErrorCode.MALFORMED_PAYLOAD)
    try:
        parsed = Decimal(value)
    except (InvalidOperation, TypeError) as exc:
        raise _fail(f"{name} is not a valid decimal string: {value!r}", ErrorCode.MALFORMED_PAYLOAD) from exc
    if not parsed.is_finite():
        raise _fail(f"{name} must be finite, got {value!r}", ErrorCode.MALFORMED_PAYLOAD)
    _require(parsed > 0, f"{name} must be positive")
    places = -int(parsed.normalize().as_tuple().exponent) if parsed != parsed.to_integral_value() else 0
    limit = 2 if parsed >= 1 else 4
    _require(places <= limit, f"{name} {value!r} has more than {limit} decimal places")
    return normalize_positive_decimal_string(value, name)


def require_future_expiry(payload: dict, *, now: datetime) -> str:
    raw = require_str(payload, "expires_at")
    try:
        parsed = datetime.fromisoformat(raw)
    except ValueError as exc:
        raise _fail(f"expires_at is not a valid ISO8601 timestamp: {raw!r}", ErrorCode.MALFORMED_PAYLOAD) from exc
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    _require(now < parsed, f"request expired at {parsed.isoformat()} (now={now.isoformat()})")
    return raw


def _require_common_order_fields(payload: dict) -> None:
    if payload["asset_type"] != "equity":
        raise _fail("asset_type must be equity")
    if payload["extended_hours"] is not False:
        raise _fail("extended_hours must be false")
    for name in ("payload_hash", "account_fingerprint", "paper_order_intent_id", "client_order_id"):
        require_str(payload, name)


# --- requests --------------------------------------------------------------


@dataclass(frozen=True)
class OtoOrderRequest:
    """A GTC LIMIT BUY parent with one GTC stop-market SELL leg."""

    book_id: str
    paper_order_intent_id: str
    client_order_id: str
    symbol: str
    quantity: int
    limit_price: str
    stop_price: str
    time_in_force: str = "GTC"
    side: str = "BUY"
    order_class: str = "OTO"

    def identity(self) -> tuple:
        return (self.symbol, self.side, self.quantity, Decimal(self.limit_price), Decimal(self.stop_price),
                self.time_in_force, self.order_class)


OTO_REQUEST_FIELDS = frozenset({
    "book_id", "paper_order_intent_id", "client_order_id", "symbol", "side", "quantity",
    "order_class", "limit_price", "stop_price", "time_in_force", "asset_type", "extended_hours",
    "payload_hash", "account_fingerprint", "expires_at",
})


def parse_oto_request(payload: dict, *, now: datetime) -> OtoOrderRequest:
    require_exact_fields(payload, set(OTO_REQUEST_FIELDS))
    book_id = require_book_id(payload)
    _require_common_order_fields(payload)
    if payload["order_class"] != "OTO":
        # BRACKET is refused here by name: its stop leg reads `held` after
        # the fill and was never shown to protect the position.
        raise _fail("order_class must be OTO (bracket orders are not supported)")
    if payload["side"] != "BUY":
        raise _fail("an OTO entry must be a BUY (long-only); its leg is the protective SELL stop")
    if payload["time_in_force"] != "GTC":
        raise _fail(
            "an OTO entry must be GTC: one time in force covers every leg, and a DAY stop leg "
            "expires at the close, leaving the position uncovered"
        )
    limit_price = normalize_order_price(payload["limit_price"], "limit_price")
    stop_price = normalize_order_price(payload["stop_price"], "stop_price")
    _require(Decimal(stop_price) < Decimal(limit_price), "stop_price must be below the BUY limit_price")
    require_future_expiry(payload, now=now)
    return OtoOrderRequest(
        book_id=book_id, paper_order_intent_id=require_str(payload, "paper_order_intent_id"),
        client_order_id=require_str(payload, "client_order_id"), symbol=require_symbol(payload),
        quantity=require_quantity(payload), limit_price=limit_price, stop_price=stop_price,
    )


@dataclass(frozen=True)
class ExitOrderRequest:
    """A plain (order_class SIMPLE) SELL: LIMIT, MARKET, or a GTC STOP that
    re-places protection after a failed exit."""

    book_id: str
    paper_order_intent_id: str
    client_order_id: str
    symbol: str
    quantity: int
    order_type: str
    time_in_force: str
    limit_price: str | None = None
    stop_price: str | None = None
    side: str = "SELL"

    def identity(self) -> tuple:
        return (
            self.symbol, self.side, self.quantity, self.order_type, self.time_in_force,
            None if self.limit_price is None else Decimal(self.limit_price),
            None if self.stop_price is None else Decimal(self.stop_price),
        )


EXIT_REQUEST_FIELDS = frozenset({
    "book_id", "paper_order_intent_id", "client_order_id", "symbol", "side", "quantity",
    "order_type", "limit_price", "stop_price", "time_in_force", "asset_type", "extended_hours",
    "payload_hash", "account_fingerprint", "expires_at",
})


def parse_exit_request(payload: dict, *, now: datetime) -> ExitOrderRequest:
    require_exact_fields(payload, set(EXIT_REQUEST_FIELDS))
    book_id = require_book_id(payload)
    _require_common_order_fields(payload)
    if payload["side"] != "SELL":
        raise _fail("an exit order must be a SELL")
    order_type = payload["order_type"]
    if order_type not in EXIT_TIME_IN_FORCE:
        raise _fail(f"exit order_type must be one of {sorted(EXIT_TIME_IN_FORCE)}")
    time_in_force = payload["time_in_force"]
    if time_in_force not in EXIT_TIME_IN_FORCE[order_type]:
        raise _fail(f"a {order_type} exit requires time_in_force in {list(EXIT_TIME_IN_FORCE[order_type])}")
    limit_price = payload["limit_price"]
    stop_price = payload["stop_price"]
    if order_type == "LIMIT":
        limit_price = normalize_order_price(limit_price, "limit_price")
        _require(stop_price is None, "a LIMIT exit must not carry stop_price")
    elif order_type == "STOP":
        stop_price = normalize_order_price(stop_price, "stop_price")
        _require(limit_price is None, "a STOP exit must not carry limit_price (stop-market only)")
    else:
        _require(limit_price is None and stop_price is None, "a MARKET exit carries no limit_price or stop_price")
    require_future_expiry(payload, now=now)
    return ExitOrderRequest(
        book_id=book_id, paper_order_intent_id=require_str(payload, "paper_order_intent_id"),
        client_order_id=require_str(payload, "client_order_id"), symbol=require_symbol(payload),
        quantity=require_quantity(payload), order_type=order_type, time_in_force=time_in_force,
        limit_price=limit_price, stop_price=stop_price,
    )


@dataclass(frozen=True)
class StopReplaceRequest:
    book_id: str
    broker_order_id: str
    stop_price: str
    replacement_client_order_id: str


def parse_stop_replace_request(payload: dict) -> StopReplaceRequest:
    require_exact_fields(
        payload, {"book_id", "account_fingerprint", "broker_order_id", "stop_price", "replacement_client_order_id"},
    )
    require_str(payload, "account_fingerprint")
    return StopReplaceRequest(
        book_id=require_book_id(payload), broker_order_id=require_str(payload, "broker_order_id"),
        stop_price=normalize_order_price(payload["stop_price"], "stop_price"),
        replacement_client_order_id=require_str(payload, "replacement_client_order_id"),
    )


def parse_tree_lookup(payload: dict) -> tuple[str, str | None, str | None]:
    """`GET_ORDER_WITH_LEGS`: `book_id` plus exactly one of
    `client_order_id` (the parent's deterministic id) or `broker_order_id`
    (any order, including a replacement whose client id the broker chose)."""
    if not isinstance(payload, dict):
        raise _fail("payload must be a JSON object", ErrorCode.MALFORMED_PAYLOAD)
    keys = set(payload) - {"book_id"}
    if keys not in ({"client_order_id"}, {"broker_order_id"}):
        raise _fail(
            "GET_ORDER_WITH_LEGS requires book_id and exactly one of client_order_id or broker_order_id",
            ErrorCode.MALFORMED_PAYLOAD,
        )
    book_id = require_book_id(payload)
    if "client_order_id" in keys:
        return book_id, require_str(payload, "client_order_id"), None
    return book_id, None, require_str(payload, "broker_order_id")


# --- order payload ---------------------------------------------------------


@dataclass(frozen=True)
class AttachedOrderPayload:
    """One broker order, with its legs when it is an OTO parent.

    `status` is the shared normalized vocabulary (`normalization.py`);
    `broker_state` is the exact Alpaca state, which is what distinguishes a
    `held` leg (not yet protective) from a `new` one, and a `replaced` order
    from a working one.
    """

    broker_order_id: str
    client_order_id: str
    parent_broker_order_id: str | None
    order_class: str
    order_type: str
    symbol: str
    side: str
    quantity: int
    filled_quantity: int
    average_fill_price: str | None
    limit_price: str | None
    stop_price: str | None
    time_in_force: str
    status: str
    broker_state: str
    submitted_at: str
    updated_at: str
    replaces: str | None = None
    replaced_by: str | None = None
    legs: tuple["AttachedOrderPayload", ...] = ()
    # The broker's own fill time (Alpaca `filled_at`), set once the order is filled. `updated_at` also moves on
    # a cancel or replace, so it is not an execution time for an order that ended unfilled or partly filled.
    filled_at: str | None = None

    def __post_init__(self) -> None:
        set_ = object.__setattr__
        state = str(self.broker_state).strip().lower() if self.broker_state is not None else ""
        if state not in ALPACA_ORDER_STATES:
            raise _fail(f"unrecognized broker order state {self.broker_state!r} — fail closed",
                        ErrorCode.UNKNOWN_BROKER_STATUS)
        set_(self, "broker_state", state)
        set_(self, "status", normalize_broker_reportable_status(self.status, "attached order status"))
        set_(self, "quantity", normalize_exact_int(self.quantity, "attached order quantity"))
        set_(self, "filled_quantity", normalize_exact_int(self.filled_quantity, "attached order filled_quantity"))
        set_(self, "average_fill_price",
             normalize_optional_decimal_string(self.average_fill_price, "attached order average_fill_price"))
        set_(self, "limit_price", normalize_optional_decimal_string(self.limit_price, "attached order limit_price"))
        set_(self, "stop_price", normalize_optional_decimal_string(self.stop_price, "attached order stop_price"))
        set_(self, "time_in_force", normalize_time_in_force(self.time_in_force, "attached order time_in_force"))
        set_(self, "side", normalize_side(self.side, "attached order side"))
        set_(self, "submitted_at", normalize_timestamp_string(self.submitted_at, "attached order submitted_at"))
        set_(self, "updated_at", normalize_timestamp_string(self.updated_at, "attached order updated_at"))
        if self.filled_at is not None:
            set_(self, "filled_at", normalize_timestamp_string(self.filled_at, "attached order filled_at"))
        set_(self, "legs", tuple(self.legs))

        _require(bool(self.broker_order_id), "attached order broker_order_id is required")
        _require(bool(self.client_order_id), "attached order client_order_id is required")
        _require(bool(self.symbol), "attached order symbol is required")
        _require(self.order_class in ORDER_CLASSES, f"unsupported order class {self.order_class!r} — fail closed")
        _require(self.order_type in ORDER_TYPES, f"unsupported order type {self.order_type!r} — fail closed")
        _require(self.quantity > 0, f"attached order quantity must be positive, got {self.quantity}")
        _require(0 <= self.filled_quantity <= self.quantity,
                 f"attached order filled_quantity {self.filled_quantity} is out of range for {self.quantity}")
        if self.filled_quantity > 0:
            _require(self.average_fill_price is not None,
                     "an attached order with filled_quantity > 0 requires an average_fill_price")
            normalize_positive_decimal_string(self.average_fill_price, "attached order average_fill_price")
        if self.order_type == "LIMIT":
            _require(self.limit_price is not None, "a LIMIT order requires limit_price")
        if self.order_type == "STOP":
            _require(self.stop_price is not None, "a STOP order requires stop_price")
        if self.order_type == "MARKET":
            _require(self.limit_price is None, "a MARKET order carries no limit_price")
        if self.parent_broker_order_id is not None:
            _require(not self.legs, "a leg cannot itself carry legs")
        for leg in self.legs:
            _require(isinstance(leg, AttachedOrderPayload), "legs must be attached order payloads")
            _require(self.order_class == "OTO" and self.order_type == "LIMIT" and self.side == "BUY",
                     "only an OTO LIMIT BUY parent may carry legs")
            _require(leg.parent_broker_order_id == self.broker_order_id,
                     "leg parent_broker_order_id does not match its parent")
            _require(leg.order_type == "STOP" and leg.side == "SELL",
                     "an OTO leg must be a stop-market SELL (take-profit legs are not supported)")
            _require(leg.symbol == self.symbol, "an OTO leg must be for the parent's symbol")

    @property
    def is_terminal(self) -> bool:
        return self.broker_state in TERMINAL_STATES

    @property
    def is_working(self) -> bool:
        return self.broker_state in WORKING_STATES

    def to_dict(self) -> dict:
        return {
            "broker_order_id": self.broker_order_id, "client_order_id": self.client_order_id,
            "parent_broker_order_id": self.parent_broker_order_id, "order_class": self.order_class,
            "order_type": self.order_type, "symbol": self.symbol, "side": self.side,
            "quantity": self.quantity, "filled_quantity": self.filled_quantity,
            "average_fill_price": self.average_fill_price, "limit_price": self.limit_price,
            "stop_price": self.stop_price, "time_in_force": self.time_in_force,
            "status": self.status, "broker_state": self.broker_state,
            "submitted_at": self.submitted_at, "updated_at": self.updated_at,
            "replaces": self.replaces, "replaced_by": self.replaced_by, "filled_at": self.filled_at,
            "legs": [leg.to_dict() for leg in self.legs],
        }


@dataclass(frozen=True)
class StopReplaceResult:
    replaced: AttachedOrderPayload
    replacement: AttachedOrderPayload

    def to_dict(self) -> dict:
        return {"replaced": self.replaced.to_dict(), "order": self.replacement.to_dict()}


# --- shared gateway-side checks ---------------------------------------------


def leg_protects_parent(parent: AttachedOrderPayload, leg: AttachedOrderPayload) -> bool:
    """A read-back stop leg protects its OTO parent only if it rests GTC and covers it: the parent's whole
    quantity before any fill (Alpaca sizes a leg to its parent), and at least every filled share after one.
    A DAY or undersized leg would leave a filled position partly or entirely unprotected across the close."""
    if leg.time_in_force != "GTC":
        return False
    if parent.filled_quantity == 0:
        return leg.quantity == parent.quantity
    return leg.quantity >= parent.filled_quantity


def check_oto_matches(existing: AttachedOrderPayload, request: OtoOrderRequest) -> None:
    """An idempotent replay must describe the same order; otherwise the
    client order id is being reused for a different order."""
    leg = existing.legs[0] if len(existing.legs) == 1 else None
    observed = (
        existing.symbol, existing.side, existing.quantity,
        Decimal(existing.limit_price) if existing.limit_price else None,
        Decimal(leg.stop_price) if leg is not None and leg.stop_price else None,
        existing.time_in_force, existing.order_class,
    )
    if existing.order_type != "LIMIT" or observed != request.identity():
        raise RuntimeOperationError(
            ErrorCode.IDEMPOTENCY_CONFLICT,
            f"client_order_id {request.client_order_id!r} was already used for a different order",
            retryable=False,
        )


def check_exit_matches(existing: AttachedOrderPayload, request: ExitOrderRequest) -> None:
    observed = (
        existing.symbol, existing.side, existing.quantity, existing.order_type, existing.time_in_force,
        Decimal(existing.limit_price) if existing.limit_price else None,
        Decimal(existing.stop_price) if existing.stop_price else None,
    )
    if existing.order_class != "SIMPLE" or observed != request.identity():
        raise RuntimeOperationError(
            ErrorCode.IDEMPOTENCY_CONFLICT,
            f"client_order_id {request.client_order_id!r} was already used for a different order",
            retryable=False,
        )


def check_stop_replacement(current: AttachedOrderPayload, new_stop_price: str) -> None:
    """Only a working (or held) stop-market SELL may be replaced, and only
    at the same or a higher stop: a replace never loosens protection."""
    _require(current.order_type == "STOP" and current.side == "SELL",
             "only a stop-market SELL order can be replaced through REPLACE_STOP_ORDER")
    if current.broker_state == "replaced":
        raise _fail(f"order is already replaced (replaced_by={current.replaced_by}); follow replaced_by")
    _require(not current.is_terminal, f"order is {current.broker_state} and cannot be replaced")
    _require(current.stop_price is not None, "current stop order has no stop_price")
    _require(Decimal(new_stop_price) >= Decimal(str(current.stop_price)),
             f"replacement stop {new_stop_price} would loosen the current stop {current.stop_price}")


def check_replacement_matches(
    replacement: AttachedOrderPayload, request: StopReplaceRequest,
) -> None:
    if (replacement.replaces != request.broker_order_id or replacement.stop_price is None
            or Decimal(replacement.stop_price) != Decimal(request.stop_price)):
        raise RuntimeOperationError(
            ErrorCode.IDEMPOTENCY_CONFLICT,
            f"replacement_client_order_id {request.replacement_client_order_id!r} was already used "
            "for a different replacement",
            retryable=False,
        )
