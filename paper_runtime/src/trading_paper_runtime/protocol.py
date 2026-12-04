"""paper-runtime envelope parsing/serialization (v2 and v3).

JSON Lines over stdin/stdout: exactly one JSON object per line, no pickle,
no Python object serialization. Strict validation on the way in — unknown
protocol versions, unknown operations, malformed payloads, and unexpected
extra top-level fields are all rejected with a structured error rather than
silently ignored or best-effort-coerced.

Versioning: `paper-runtime.v3` is the current version and adds the
attached-order operations (`ATTACHED_ORDER_OPERATIONS`). `paper-runtime.v2`
is still accepted with exactly its original operation set; every response
echoes the request's protocol version, so a v2 client sees v2 responses.
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any

from . import LEGACY_PROTOCOL_VERSION, PROTOCOL_VERSION, SUPPORTED_PROTOCOL_VERSIONS
from .errors import ErrorCode, RuntimeOperationError

V2_OPERATIONS = (
    "health",
    "capabilities",
    "submit_order",
    "get_order",
    "list_open_orders",
    "list_recent_orders",
    "get_account",
    "list_positions",
    "cancel_paper_order",
    "ACCOUNT_CHECK",
    "PREVIEW_LIMIT_ORDER",
    "SUBMIT_LIMIT_ORDER",
    "GET_ORDER_BY_CLIENT_ID",
    "GET_ORDER",
    "CANCEL_ORDER",
    "LIST_ORDER_FILLS",
    "GET_POSITIONS",
    "GET_ACCOUNT_SNAPSHOT",
    "LIST_RECENT_ORDERS",
)

# paper-runtime.v3 (docs/volatile-swing-plan.md Step 6B,
# docs/alpaca-capability/README.md A2-A4): OTO entries with a GTC stop-market
# SELL leg, leg-aware reads through the parent, cancel (a parent cancels its
# held legs), stop replacement (a new broker order id), and plain SELL exits.
# There is deliberately no bracket operation.
ATTACHED_ORDER_OPERATIONS = (
    "SUBMIT_OTO_ORDER",
    "GET_ORDER_WITH_LEGS",
    "CANCEL_ATTACHED_ORDER",
    "REPLACE_STOP_ORDER",
    "SUBMIT_EXIT_ORDER",
)

SUPPORTED_OPERATIONS = V2_OPERATIONS + ATTACHED_ORDER_OPERATIONS

OPERATIONS_BY_VERSION: dict[str, tuple[str, ...]] = {
    LEGACY_PROTOCOL_VERSION: V2_OPERATIONS,
    PROTOCOL_VERSION: SUPPORTED_OPERATIONS,
}


def operations_for_version(protocol_version: object) -> tuple[str, ...]:
    """The operation allowlist for one protocol version; fail closed on an
    unknown version."""
    if not isinstance(protocol_version, str) or protocol_version not in OPERATIONS_BY_VERSION:
        raise RuntimeOperationError(
            ErrorCode.UNKNOWN_PROTOCOL_VERSION,
            f"unsupported protocol_version {protocol_version!r} — this runtime speaks "
            f"{list(SUPPORTED_PROTOCOL_VERSIONS)!r}",
        )
    return OPERATIONS_BY_VERSION[protocol_version]


MAX_REQUEST_BYTES = 65_536

_REQUEST_REQUIRED_FIELDS = frozenset({"protocol_version", "request_id", "operation", "sent_at", "payload"})


@dataclass(frozen=True)
class RequestEnvelope:
    protocol_version: str
    request_id: str
    operation: str
    sent_at: str
    payload: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class ResponseEnvelope:
    protocol_version: str
    request_id: str
    operation: str
    runtime_version: str
    success: bool
    retryable: bool
    error: dict[str, Any] | None
    payload: dict[str, Any]

    def to_json_line(self) -> str:
        return json.dumps(
            {
                "protocol_version": self.protocol_version,
                "request_id": self.request_id,
                "operation": self.operation,
                "runtime_version": self.runtime_version,
                "success": self.success,
                "retryable": self.retryable,
                "error": self.error,
                "payload": self.payload,
            },
            sort_keys=True,
        )


def parse_request_line(line: str) -> RequestEnvelope:
    """Parse and strictly validate one request line. Raises
    `RuntimeOperationError` (never a bare exception) on any malformed input —
    the dispatcher is responsible for turning that into an error response
    keyed by whatever request_id/operation could be salvaged, or none."""
    if not isinstance(line, str) or len(line.encode("utf-8")) > MAX_REQUEST_BYTES:
        raise RuntimeOperationError(ErrorCode.MALFORMED_REQUEST, "request exceeds 65536-byte limit")
    try:
        data = json.loads(line)
    except (json.JSONDecodeError, TypeError) as exc:
        raise RuntimeOperationError(ErrorCode.MALFORMED_REQUEST, f"invalid JSON: {exc}") from exc

    if not isinstance(data, dict):
        raise RuntimeOperationError(ErrorCode.MALFORMED_REQUEST, "request must be a JSON object")

    extra = set(data.keys()) - _REQUEST_REQUIRED_FIELDS
    if extra:
        raise RuntimeOperationError(
            ErrorCode.MALFORMED_REQUEST, f"request contains unexpected fields: {sorted(extra)}"
        )
    missing = _REQUEST_REQUIRED_FIELDS - set(data.keys())
    if missing:
        raise RuntimeOperationError(
            ErrorCode.MALFORMED_REQUEST, f"request missing required fields: {sorted(missing)}"
        )

    protocol_version = data["protocol_version"]
    allowed_operations = operations_for_version(protocol_version)

    operation = data["operation"]
    if operation not in allowed_operations:
        raise RuntimeOperationError(
            ErrorCode.UNKNOWN_OPERATION, f"unknown operation {operation!r} for {protocol_version}"
        )

    request_id = data["request_id"]
    if not isinstance(request_id, str) or not request_id:
        raise RuntimeOperationError(ErrorCode.MALFORMED_REQUEST, "request_id must be a non-empty string")

    sent_at = data["sent_at"]
    if not isinstance(sent_at, str) or not sent_at:
        raise RuntimeOperationError(ErrorCode.MALFORMED_REQUEST, "sent_at must be a non-empty ISO8601 string")

    payload = data["payload"]
    if not isinstance(payload, dict):
        raise RuntimeOperationError(ErrorCode.MALFORMED_PAYLOAD, "payload must be a JSON object")

    return RequestEnvelope(
        protocol_version=protocol_version, request_id=request_id, operation=operation,
        sent_at=sent_at, payload=payload,
    )


def build_success_response(
    request: RequestEnvelope, *, runtime_version: str, payload: dict[str, Any]
) -> ResponseEnvelope:
    return ResponseEnvelope(
        protocol_version=request.protocol_version, request_id=request.request_id, operation=request.operation,
        runtime_version=runtime_version, success=True, retryable=False, error=None, payload=payload,
    )


def salvage_protocol_version(line: object) -> str:
    """Best-effort protocol version for an error response to a request that
    failed parsing: the request's own version when it is a supported one
    (so a v2 client still gets a v2-tagged error it can read), otherwise the
    current version. Never raises."""
    try:
        data = json.loads(line) if isinstance(line, str) else None
    except (json.JSONDecodeError, TypeError, ValueError, RecursionError):
        return PROTOCOL_VERSION
    if isinstance(data, dict):
        version = data.get("protocol_version")
        if isinstance(version, str) and version in SUPPORTED_PROTOCOL_VERSIONS:
            return version
    return PROTOCOL_VERSION


def build_error_response(
    request_id: str, operation: str, *, runtime_version: str, error: RuntimeOperationError,
    protocol_version: str = PROTOCOL_VERSION,
) -> ResponseEnvelope:
    if protocol_version not in SUPPORTED_PROTOCOL_VERSIONS:
        protocol_version = PROTOCOL_VERSION
    return ResponseEnvelope(
        protocol_version=protocol_version, request_id=request_id, operation=operation,
        runtime_version=runtime_version, success=False, retryable=error.retryable,
        error={"code": error.code, "message": error.message}, payload={},
    )
