"""Routes a validated `RequestEnvelope` to the configured `BrokerGateway`
and builds the response payload (docs/milestone-4.md Step 3).

`health` and `capabilities` never require the gateway to be a real,
credentialed broker connection — they must always answer, even when
credentials are missing, so the main process can observe *why* submission
is blocked. Every other operation requires `gateway.is_paper_mode_verified()`
to be true; if it is not, every mutating/reading-broker-state operation
fails closed with `NOT_PAPER_MODE` rather than silently proceeding.
"""
from __future__ import annotations

from datetime import datetime, timezone

from . import LEGACY_PROTOCOL_VERSION, PROTOCOL_VERSION, RUNTIME_VERSION, SUPPORTED_PROTOCOL_VERSIONS
from .attached_orders import (
    ATTACHED_ORDERS_CAPABILITY,
    AttachedOrderPayload,
    leg_protects_parent,
    parse_exit_request,
    parse_oto_request,
    parse_stop_replace_request,
    parse_tree_lookup,
    require_book_id,
    require_exact_fields,
    require_str,
)
from .broker_gateway import AttachedOrderGateway, BrokerGateway
from .configuration import RuntimeConfiguration
from .errors import ErrorCode, RuntimeOperationError
from .models import CapabilitiesPayload, HealthPayload, OrderIntentPayload, _parse_exact_int
from .protocol import RequestEnvelope, operations_for_version

try:
    import lumibot as _lumibot

    _LUMIBOT_VERSION = getattr(_lumibot, "__version__", "unknown")
except ImportError:  # pragma: no cover — exercised only when lumibot is absent
    _LUMIBOT_VERSION = None


class Dispatcher:
    def __init__(self, gateway: BrokerGateway, config: RuntimeConfiguration) -> None:
        self._gateway = gateway
        self._config = config

    def handle(self, request: RequestEnvelope) -> dict:
        # Re-checked here (not only in `parse_request_line`) so an envelope
        # built in-process cannot reach a v3 operation under a v2 version.
        if request.operation not in operations_for_version(request.protocol_version):
            raise RuntimeOperationError(
                ErrorCode.UNKNOWN_OPERATION,
                f"unknown operation {request.operation!r} for {request.protocol_version}",
            )
        handler = getattr(self, f"_op_{request.operation}", None)
        if handler is None:  # unreachable if protocol.py's allowlist stays in sync, but fail closed anyway
            raise RuntimeOperationError(ErrorCode.UNKNOWN_OPERATION, f"no handler for {request.operation!r}")
        if request.operation in ("health", "capabilities"):
            return handler(request.payload, protocol_version=request.protocol_version)
        return handler(request.payload)

    def _require_paper_verified(self) -> None:
        if not self._gateway.is_paper_mode_verified():
            raise RuntimeOperationError(
                ErrorCode.NOT_PAPER_MODE,
                "broker connection has not proven paper mode — refusing to operate",
            )

    # -- operations -----------------------------------------------------

    def _op_health(self, _payload: dict, *, protocol_version: str = LEGACY_PROTOCOL_VERSION) -> dict:
        paper_verified = False
        try:
            paper_verified = self._gateway.is_paper_mode_verified()
        except Exception:
            paper_verified = False
        is_v3 = protocol_version == PROTOCOL_VERSION
        return HealthPayload(
            available=True,
            # The negotiated version: a v2 client's health check still sees
            # exactly "paper-runtime.v2".
            protocol_version=protocol_version,
            runtime_version=RUNTIME_VERSION,
            lumibot_version=_LUMIBOT_VERSION,
            broker_provider=self._config.broker_provider,
            broker_mode="paper",
            has_api_key=self._config.has_api_key,
            has_api_secret=self._config.has_api_secret,
            paper_endpoint_verified=paper_verified,
            network_submission_enabled=paper_verified,
            real_money_disabled=True,
            supported_protocol_versions=SUPPORTED_PROTOCOL_VERSIONS if is_v3 else None,
        ).to_dict()

    def _op_capabilities(self, _payload: dict, *, protocol_version: str = LEGACY_PROTOCOL_VERSION) -> dict:
        operations = operations_for_version(protocol_version)
        if protocol_version != PROTOCOL_VERSION:
            return CapabilitiesPayload(supported_operations=operations).to_dict()
        attached = isinstance(self._gateway, AttachedOrderGateway)
        if not attached:
            from .protocol import ATTACHED_ORDER_OPERATIONS

            operations = tuple(op for op in operations if op not in ATTACHED_ORDER_OPERATIONS)
        return CapabilitiesPayload(
            supported_operations=operations,
            attached_orders=dict(ATTACHED_ORDERS_CAPABILITY) if attached else None,
        ).to_dict()

    def _op_submit_order(self, payload: dict) -> dict:
        self._require_paper_verified()
        intent = OrderIntentPayload.from_dict(payload)
        intent.validate(now=datetime.now(timezone.utc))
        if intent.side == "SELL":
            self._validate_confirmed_long(intent.symbol, intent.quantity, exclude_client_order_id=intent.idempotency_key)
        snapshot = self._gateway.submit_order(intent)
        return snapshot.to_dict()

    def _op_get_order(self, payload: dict) -> dict:
        self._require_paper_verified()
        client_order_id = _require_str(payload, "client_order_id")
        snapshot = self._gateway.get_order(client_order_id)
        if snapshot is None:
            raise RuntimeOperationError(ErrorCode.UNKNOWN_ORDER, f"no known order for {client_order_id!r}")
        return snapshot.to_dict()

    def _op_list_open_orders(self, _payload: dict) -> dict:
        self._require_paper_verified()
        return {"orders": [o.to_dict() for o in self._gateway.list_open_orders()]}

    def _op_list_recent_orders(self, payload: dict) -> dict:
        self._require_paper_verified()
        limit = payload.get("limit", 50)
        if not isinstance(limit, int) or isinstance(limit, bool) or limit <= 0:
            raise RuntimeOperationError(ErrorCode.MALFORMED_PAYLOAD, "limit must be a positive int")
        return {"orders": [o.to_dict() for o in self._gateway.list_recent_orders(limit)]}

    def _op_get_account(self, _payload: dict) -> dict:
        self._require_paper_verified()
        return self._gateway.get_account().to_dict()

    def _op_list_positions(self, _payload: dict) -> dict:
        self._require_paper_verified()
        return {"positions": [p.to_dict() for p in self._gateway.list_positions()]}

    def _op_cancel_paper_order(self, payload: dict) -> dict:
        self._require_paper_verified()
        client_order_id = _require_str(payload, "client_order_id")
        snapshot = self._gateway.cancel_order(client_order_id)
        return snapshot.to_dict()

    # -- Milestone 11 paper-runtime.v2 broker-neutral operations --------

    def _op_ACCOUNT_CHECK(self, payload: dict) -> dict:
        self._require_paper_verified()
        _require_exact_fields(payload, {"book_id"})
        book_id = _require_book_id(payload)
        return {
            "provider": "alpaca_paper", "environment": "paper", "book_id": book_id,
            "account_fingerprint": self._gateway.account_fingerprint(),
            "paper_endpoint_verified": True,
        }

    def _op_PREVIEW_LIMIT_ORDER(self, payload: dict) -> dict:
        self._require_paper_verified()
        intent = _external_intent(payload)
        intent.validate(now=datetime.now(timezone.utc))
        fingerprint = self._gateway.account_fingerprint()
        expected = payload["account_fingerprint"]
        if expected != fingerprint:
            raise RuntimeOperationError(ErrorCode.VALIDATION_FAILED, "account fingerprint mismatch")
        if intent.side == "SELL":
            self._validate_confirmed_long(intent.symbol, intent.quantity, exclude_client_order_id=intent.idempotency_key)
        return {
            "provider": "alpaca_paper", "environment": "paper", "book_id": intent.book_id,
            "client_order_id": intent.idempotency_key, "account_fingerprint": fingerprint,
            "result": "APPROVED", "reasons": [],
        }

    def _op_SUBMIT_LIMIT_ORDER(self, payload: dict) -> dict:
        self._require_paper_verified()
        intent = _external_intent(payload)
        intent.validate(now=datetime.now(timezone.utc))
        fingerprint = self._gateway.account_fingerprint()
        if payload["account_fingerprint"] != fingerprint:
            raise RuntimeOperationError(ErrorCode.VALIDATION_FAILED, "account fingerprint mismatch")
        if intent.side == "SELL":
            self._validate_confirmed_long(intent.symbol, intent.quantity, exclude_client_order_id=intent.idempotency_key)
        return _external_order_dict(self._gateway.submit_order(intent))

    def _op_GET_ORDER_BY_CLIENT_ID(self, payload: dict) -> dict:
        self._require_paper_verified()
        _require_exact_fields(payload, {"book_id", "client_order_id"})
        book_id = _require_book_id(payload)
        client_order_id = _require_str(payload, "client_order_id")
        snapshot = self._gateway.get_order(client_order_id)
        if snapshot is None:
            return {"found": False, "book_id": book_id, "client_order_id": client_order_id}
        return {"found": True, "order": _external_order_dict(snapshot)}

    def _op_GET_ORDER(self, payload: dict) -> dict:
        self._require_paper_verified()
        _require_exact_fields(payload, {"book_id", "broker_order_id"})
        _require_book_id(payload)
        broker_order_id = _require_str(payload, "broker_order_id")
        snapshot = self._gateway.get_order_by_broker_id(broker_order_id)
        return {"found": snapshot is not None, "order": _external_order_dict(snapshot) if snapshot else None}

    def _op_CANCEL_ORDER(self, payload: dict) -> dict:
        self._require_paper_verified()
        _require_exact_fields(payload, {"book_id", "client_order_id", "account_fingerprint"})
        _require_book_id(payload)
        if _require_str(payload, "account_fingerprint") != self._gateway.account_fingerprint():
            raise RuntimeOperationError(ErrorCode.VALIDATION_FAILED, "account fingerprint mismatch")
        return _external_order_dict(self._gateway.cancel_order(_require_str(payload, "client_order_id")))

    def _op_LIST_ORDER_FILLS(self, payload: dict) -> dict:
        self._require_paper_verified()
        _require_exact_fields(payload, {"book_id", "client_order_id"})
        _require_book_id(payload)
        fills = self._gateway.list_order_fills(_require_str(payload, "client_order_id"))
        return {"fills": [fill.to_dict() for fill in fills]}

    def _op_GET_POSITIONS(self, payload: dict) -> dict:
        self._require_paper_verified()
        _require_exact_fields(payload, {"book_id"})
        book_id = _require_book_id(payload)
        return {
            "book_id": book_id, "account_fingerprint": self._gateway.account_fingerprint(),
            "positions": [position.to_dict() for position in self._gateway.list_positions()],
        }

    def _op_GET_ACCOUNT_SNAPSHOT(self, payload: dict) -> dict:
        self._require_paper_verified()
        _require_exact_fields(payload, {"book_id"})
        book_id = _require_book_id(payload)
        result = self._gateway.get_account().to_dict()
        result.update(
            provider="alpaca_paper", environment="paper", book_id=book_id,
            account_fingerprint=self._gateway.account_fingerprint(),
        )
        return result

    def _op_LIST_RECENT_ORDERS(self, payload: dict) -> dict:
        """Bounded, read-only, paper-endpoint-only: reuses the existing
        `list_recent_orders` gateway capability (Milestone 4) rather than
        adding a second broker call path. Never mutates. Scope filtering
        (which of these belong to `book_id`) is the caller's job — this only
        bounds the result count and normalizes the wire shape."""
        self._require_paper_verified()
        _require_exact_fields(payload, {"book_id", "limit"})
        _require_book_id(payload)
        limit = payload["limit"]
        if not isinstance(limit, int) or isinstance(limit, bool) or not (0 < limit <= 200):
            raise RuntimeOperationError(ErrorCode.MALFORMED_PAYLOAD, "limit must be a positive int <= 200")
        return {"orders": [_external_order_dict(o) for o in self._gateway.list_recent_orders(limit)]}

    # -- paper-runtime.v3 attached-order operations (Step 6B) -------------
    #
    # Alpaca PAPER only, through the same paper-verified gateway as every
    # other operation. Nothing here decides *whether* to trade: the main
    # process's order manager owns gating (disabled by default until the
    # operator records the overnight GTC check). This layer re-validates
    # every field independently and fails closed.

    def _attached_gateway(self) -> AttachedOrderGateway:
        self._require_paper_verified()
        gateway = self._gateway
        if not isinstance(gateway, AttachedOrderGateway):
            raise RuntimeOperationError(
                ErrorCode.UNKNOWN_OPERATION, "this runtime's gateway does not support attached orders",
            )
        return gateway

    def _require_fingerprint(self, payload: dict) -> str:
        fingerprint = self._gateway.account_fingerprint()
        if require_str(payload, "account_fingerprint") != fingerprint:
            raise RuntimeOperationError(ErrorCode.VALIDATION_FAILED, "account fingerprint mismatch")
        return fingerprint

    @staticmethod
    def _attached_response(book_id: str, fingerprint: str, **orders: AttachedOrderPayload | None) -> dict:
        result: dict = {
            "provider": "alpaca_paper", "environment": "paper", "book_id": book_id,
            "account_fingerprint": fingerprint,
        }
        for key, order in orders.items():
            result[key] = order.to_dict() if order is not None else None
        return result

    def _op_SUBMIT_OTO_ORDER(self, payload: dict) -> dict:
        gateway = self._attached_gateway()
        request = parse_oto_request(payload, now=datetime.now(timezone.utc))
        fingerprint = self._require_fingerprint(payload)
        order = gateway.submit_oto_order(request)
        # Broker truth must show the protective leg. An entry read back
        # without exactly one GTC stop SELL leg covering the order is not an
        # acknowledged OTO: report it as unknown so the caller reconciles
        # through GET_ORDER_WITH_LEGS rather than assuming a stop exists.
        legs = [leg for leg in order.legs if leg.broker_state != "replaced"]
        if (order.order_class != "OTO" or len(legs) != 1 or legs[0].stop_price is None
                or order.client_order_id != request.client_order_id
                or not leg_protects_parent(order, legs[0])):
            raise RuntimeOperationError(
                ErrorCode.SUBMISSION_UNKNOWN,
                "OTO read-back does not show exactly one GTC stop SELL leg covering the order; reconcile with "
                "GET_ORDER_WITH_LEGS before any further action — do not resubmit",
                retryable=False,
            )
        return self._attached_response(request.book_id, fingerprint, order=order)

    def _op_GET_ORDER_WITH_LEGS(self, payload: dict) -> dict:
        gateway = self._attached_gateway()
        book_id, client_order_id, broker_order_id = parse_tree_lookup(payload)
        order = gateway.get_order_tree(client_order_id=client_order_id, broker_order_id=broker_order_id)
        result = self._attached_response(book_id, self._gateway.account_fingerprint(), order=order)
        result["found"] = order is not None
        return result

    def _op_CANCEL_ATTACHED_ORDER(self, payload: dict) -> dict:
        gateway = self._attached_gateway()
        require_exact_fields(payload, {"book_id", "account_fingerprint", "broker_order_id"})
        book_id = require_book_id(payload)
        fingerprint = self._require_fingerprint(payload)
        order = gateway.cancel_attached_order(require_str(payload, "broker_order_id"))
        return self._attached_response(book_id, fingerprint, order=order)

    def _op_REPLACE_STOP_ORDER(self, payload: dict) -> dict:
        gateway = self._attached_gateway()
        request = parse_stop_replace_request(payload)
        fingerprint = self._require_fingerprint(payload)
        result = gateway.replace_stop_order(request)
        return self._attached_response(
            request.book_id, fingerprint, replaced=result.replaced, order=result.replacement,
        )

    def _op_SUBMIT_EXIT_ORDER(self, payload: dict) -> dict:
        gateway = self._attached_gateway()
        request = parse_exit_request(payload, now=datetime.now(timezone.utc))
        fingerprint = self._require_fingerprint(payload)
        # An idempotent replay of an already-accepted exit must not be
        # re-checked against a position that exit may since have sold.
        if gateway.get_order_tree(client_order_id=request.client_order_id) is None:
            self._validate_confirmed_long(
                request.symbol, request.quantity, exclude_client_order_id=request.client_order_id,
            )
        order = gateway.submit_exit_order(request)
        return self._attached_response(request.book_id, fingerprint, order=order)

    # Milestone 11.2 Part 14: broker order states considered "active" (still
    # committing shares) for open-SELL exposure accounting. Excludes every
    # terminal state (FILLED/CANCELLED/REJECTED/ERROR) and BUY orders.
    _ACTIVE_SELL_STATES = frozenset({
        "PENDING_SUBMISSION", "SUBMISSION_UNKNOWN", "SUBMITTED", "ACCEPTED",
        "PARTIALLY_FILLED", "CANCEL_REQUESTED",
    })

    def _validate_confirmed_long(self, symbol: str, quantity: int, *, exclude_client_order_id: str | None = None) -> None:
        position = next((p for p in self._gateway.list_positions() if p.symbol == symbol), None)
        if position is None:
            raise RuntimeOperationError(ErrorCode.VALIDATION_FAILED, "SELL exceeds confirmed broker long position")
        confirmed = _parse_exact_int(position.quantity, "broker position quantity")
        committed = 0
        for order in self._gateway.list_open_orders():
            if order.symbol != symbol or order.side != "SELL":
                continue
            if order.status not in self._ACTIVE_SELL_STATES:
                continue
            if exclude_client_order_id is not None and order.client_order_id == exclude_client_order_id:
                # The current deterministic client order ID during a
                # retry/idempotent lookup must not double-count itself.
                continue
            order_quantity = _parse_exact_int(order.quantity, "open SELL order quantity")
            filled_quantity = _parse_exact_int(order.filled_quantity, "open SELL order filled quantity")
            remaining = order_quantity - filled_quantity
            if remaining > 0:
                committed += remaining
        available = confirmed - committed
        if available < quantity:
            raise RuntimeOperationError(
                ErrorCode.VALIDATION_FAILED,
                f"SELL exceeds confirmed broker long position net of {committed} shares already committed "
                f"to other active open SELL orders (confirmed={confirmed}, available={available})",
            )


def _require_str(payload: dict, name: str) -> str:
    value = payload.get(name)
    if not isinstance(value, str) or not value:
        raise RuntimeOperationError(ErrorCode.MALFORMED_PAYLOAD, f"{name} must be a non-empty string")
    return value


def _require_exact_fields(payload: dict, expected: set[str]) -> None:
    missing = expected - set(payload)
    extra = set(payload) - expected
    if missing or extra:
        detail = []
        if missing:
            detail.append(f"missing {sorted(missing)}")
        if extra:
            detail.append(f"unexpected {sorted(extra)}")
        raise RuntimeOperationError(ErrorCode.MALFORMED_PAYLOAD, "; ".join(detail))


def _require_book_id(payload: dict) -> str:
    book_id = _require_str(payload, "book_id")
    if book_id not in ("BASELINE", "ENHANCED"):
        raise RuntimeOperationError(ErrorCode.MALFORMED_PAYLOAD, "book_id must be BASELINE or ENHANCED")
    return book_id


def _external_intent(payload: dict) -> OrderIntentPayload:
    required = {
        "book_id", "paper_order_intent_id", "client_order_id", "symbol", "side", "quantity",
        "limit_price", "time_in_force", "asset_type", "extended_hours", "payload_hash",
        "account_fingerprint", "expires_at",
    }
    _require_exact_fields(payload, required)
    book_id = _require_book_id(payload)
    if payload["time_in_force"] != "DAY":
        raise RuntimeOperationError(ErrorCode.VALIDATION_FAILED, "time_in_force must be DAY")
    if payload["asset_type"] != "equity":
        raise RuntimeOperationError(ErrorCode.VALIDATION_FAILED, "asset_type must be equity")
    if payload["extended_hours"] is not False:
        raise RuntimeOperationError(ErrorCode.VALIDATION_FAILED, "extended_hours must be false")
    for name in ("payload_hash", "account_fingerprint"):
        _require_str(payload, name)
    limit_price = _require_str(payload, "limit_price")
    return OrderIntentPayload(
        intent_id=_require_str(payload, "paper_order_intent_id"),
        recommendation_id=_require_str(payload, "paper_order_intent_id"),
        symbol=_require_str(payload, "symbol"), side=_require_str(payload, "side"),
        quantity=payload["quantity"], order_type="LIMIT", limit_price=limit_price,
        reference_price=limit_price, expires_at=_require_str(payload, "expires_at"),
        idempotency_key=_require_str(payload, "client_order_id"), asset_type="equity", book_id=book_id,
    )


def _external_order_dict(snapshot) -> dict:
    return {
        "provider": "alpaca_paper", "environment": "paper",
        "account_fingerprint": snapshot.account_fingerprint,
        "book_id": snapshot.book_id, "client_order_id": snapshot.client_order_id,
        "broker_order_id": snapshot.broker_order_id, "symbol": snapshot.symbol,
        "side": snapshot.side, "quantity": snapshot.quantity, "limit_price": snapshot.limit_price,
        "time_in_force": snapshot.time_in_force, "status": snapshot.status,
        "submitted_at": snapshot.submitted_at, "updated_at": snapshot.updated_at,
        "filled_quantity": snapshot.filled_quantity,
        "average_fill_price": snapshot.average_fill_price,
        "rejection_code": "BROKER_REJECTED" if snapshot.status == "REJECTED" else None,
    }
