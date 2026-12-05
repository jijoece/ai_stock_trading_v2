"""Real, credentialed Alpaca-paper `BrokerGateway` (docs/milestone-4.md Step 7).

What is genuinely LumiBot here vs. what is not
-----------------------------------------------
This gateway constructs a real `lumibot.brokers.Alpaca` broker instance
(the same class LumiBot's own `Strategy`/`Trader` would use) purely to reuse
LumiBot's own credential wiring and to prove the connection is paper mode
before anything else happens, and it builds a real `lumibot.entities.Asset`
for every order to validate the symbol against LumiBot's own asset model.

LumiBot's `Broker.submit_order`/`get_order`/`get_tracked_positions` API is
designed around a `Strategy` instance tracking its own orders inside a
`Trader` event loop — the exact shape ADR 0001 (Milestone 3) and this
milestone's ADR 0002 deliberately do not adopt (see
"docs/adr/0001-lumibot-paper-runtime.md" Decision 1, reaffirmed by
"docs/adr/0002-isolated-lumibot-runtime.md"). Actual order transmission,
status lookup, cancellation, account, and position reads therefore go
through the same underlying `alpaca-py` `TradingClient` LumiBot's `Alpaca`
broker itself wraps (`broker.api`) — not a second, competing broker
integration. Every credential and endpoint check still runs through the
LumiBot-constructed broker object first.

No credentials are available in this repository's development environment
(confirmed absent from `.env` at implementation time), so this module has
not been exercised against a live paper-broker connection — see
`docs/milestone4-isolated-paper-broker.md` "Known limitations".
"""
from __future__ import annotations

from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from decimal import Decimal
import hashlib
from typing import Any

from .attached_orders import (
    AttachedOrderPayload,
    ExitOrderRequest,
    OtoOrderRequest,
    StopReplaceRequest,
    StopReplaceResult,
    check_exit_matches,
    check_oto_matches,
    check_replacement_matches,
    check_stop_replacement,
)
from .configuration import RuntimeConfiguration
from .errors import ErrorCode, RuntimeOperationError
from .models import (
    AccountSnapshotPayload, FillPayload, OrderIntentPayload, OrderSnapshotPayload, PositionSnapshotPayload,
)
from .normalization import (
    normalize_broker_reportable_status,
    normalize_exact_int,
    normalize_optional_decimal_string,
    normalize_side,
    normalize_time_in_force,
    normalize_timestamp_string,
)

# Alpaca (alpaca-py) raw order statuses -> internal runtime status
# (docs/milestone-4.md Step 8). Fail closed on anything not explicitly
# mapped, mirroring the main repo's runtime/lumibot/event_mapper.py posture.
_ALPACA_STATUS_MAP: dict[str, str] = {
    "new": "ACCEPTED",
    "accepted": "ACCEPTED",
    "pending_new": "SUBMITTED",
    "accepted_for_bidding": "ACCEPTED",
    "partially_filled": "PARTIALLY_FILLED",
    "filled": "FILLED",
    "done_for_day": "CANCELLED",
    "canceled": "CANCELLED",
    "expired": "EXPIRED",
    "pending_cancel": "CANCEL_REQUESTED",
    "stopped": "ERROR",
    "rejected": "REJECTED",
    "suspended": "ERROR",
    "calculated": "ACCEPTED",
    "replaced": "ACCEPTED",
    "pending_replace": "ACCEPTED",
    "held": "ACCEPTED",
}


def _map_status(raw: str) -> str:
    key = str(raw).strip().lower()
    if key not in _ALPACA_STATUS_MAP:
        raise RuntimeOperationError(
            ErrorCode.UNKNOWN_BROKER_STATUS, f"unrecognized Alpaca order status {raw!r} — fail closed"
        )
    # PR 9: assert the mapped value is inside the shared normalization
    # vocabulary. Without this, adding a row to `_ALPACA_STATUS_MAP` with a
    # status the main process does not know about would only surface much
    # later — as an unreadable persisted row, not as a mapping bug here.
    return normalize_broker_reportable_status(_ALPACA_STATUS_MAP[key], "mapped Alpaca order status")


@dataclass
class LumiBotAlpacaPaperGateway:
    """Implements `broker_gateway.BrokerGateway` against a real, credentialed
    Alpaca paper-trading connection, constructed via LumiBot's `Alpaca`
    broker for credential handling and paper-mode verification."""

    config: RuntimeConfiguration
    broker_provider: str = "alpaca"
    lumibot_version: str | None = field(default=None, init=False)

    _broker: object | None = field(default=None, init=False, repr=False)
    _api: object | None = field(default=None, init=False, repr=False)
    _paper_verified: bool = field(default=False, init=False)
    _init_error: str | None = field(default=None, init=False, repr=False)

    def __post_init__(self) -> None:
        try:
            import lumibot

            self.lumibot_version = getattr(lumibot, "__version__", "unknown")
        except ImportError:
            self.lumibot_version = None
            self._init_error = "lumibot is not installed in this environment"
            return

        if not self.config.has_credentials:
            self._init_error = "ALPACA_API_KEY / ALPACA_API_SECRET are not both set"
            return
        if not self.config.alpaca_is_paper_flag:
            self._init_error = "ALPACA_IS_PAPER is not exactly 'true' — refusing to assume paper mode"
            return
        if not self.config.paper_endpoint_configured:
            self._init_error = "Alpaca base URL is not the exact paper endpoint"
            return

        try:
            from lumibot.brokers import Alpaca

            broker_config = {
                "API_KEY": self.config.alpaca_api_key,
                "API_SECRET": self.config.alpaca_api_secret,
                "OAUTH_TOKEN": None,
                "PAPER": True,
            }
            self._broker = Alpaca(
                broker_config, connect_stream=False, start_orders_thread=False,
            )
            self._api = self._broker.api
        except Exception:  # broker construction/auth failures must not crash health checks
            self._init_error = "failed to construct Alpaca broker"
            self._broker = None
            self._api = None
            return

        self._paper_verified = self._verify_paper_endpoint()
        if not self._paper_verified:
            self._init_error = "Alpaca TradingClient base URL did not verify as the paper endpoint"

    def _verify_paper_endpoint(self) -> bool:
        try:
            from alpaca.common.enums import BaseURL

            base_url = getattr(self._api, "_base_url", None)
            return base_url == BaseURL.TRADING_PAPER or str(base_url).rstrip("/") == self.config.alpaca_base_url
        except Exception:
            return False

    def is_paper_mode_verified(self) -> bool:
        return self._paper_verified and self._api is not None

    def _require_verified(self) -> None:
        if not self.is_paper_mode_verified():
            raise RuntimeOperationError(
                ErrorCode.NOT_PAPER_MODE,
                self._init_error or "Alpaca paper broker connection is not verified",
            )

    def account_fingerprint(self) -> str:
        self._require_verified()
        try:
            account = self._api.get_account()
            account_id = str(account.id)
        except Exception as exc:
            raise RuntimeOperationError(ErrorCode.BROKER_ERROR, "account verification failed") from exc
        return "acct_" + hashlib.sha256(f"alpaca-paper:{account_id}".encode()).hexdigest()[:32]

    def _validate_asset(self, symbol: str) -> None:
        # Genuine LumiBot entity construction — validates the symbol against
        # LumiBot's own Asset model before anything is sent to Alpaca.
        from lumibot.entities import Asset

        Asset(symbol=symbol, asset_type=Asset.AssetType.STOCK)

    def submit_order(self, intent: OrderIntentPayload) -> OrderSnapshotPayload:
        self._require_verified()
        self._validate_asset(intent.symbol)

        from alpaca.trading.enums import OrderSide, TimeInForce
        from alpaca.trading.requests import LimitOrderRequest

        client_order_id = intent.idempotency_key

        existing = self.get_order(client_order_id)
        if existing is not None:
            return existing  # idempotent replay — never resubmit (docs/milestone-4.md Step 8)

        common_kwargs = dict(
            symbol=intent.symbol, qty=intent.quantity,
            side=OrderSide.BUY if intent.side == "BUY" else OrderSide.SELL,
            time_in_force=TimeInForce.DAY, client_order_id=client_order_id,
        )
        order_request = LimitOrderRequest(limit_price=float(intent.limit_price), **common_kwargs)

        try:
            order = self._api.submit_order(order_data=order_request)
        except Exception as exc:
            # Ambiguous outcome: the broker may or may not have received the
            # order. Never fabricate acknowledgement and never blind-retry —
            # look the order up by client_order_id before deciding anything.
            recovered = self.get_order(client_order_id)
            if recovered is not None:
                return recovered
            raise RuntimeOperationError(
                ErrorCode.SUBMISSION_UNKNOWN,
                "submit_order outcome is unknown after the broker call; "
                "query get_order with the same client_order_id before retrying — do not resubmit",
                retryable=False,
            ) from exc

        return self._order_to_snapshot(order)

    def get_order(self, client_order_id: str) -> OrderSnapshotPayload | None:
        self._require_verified()
        try:
            order = self._api.get_order_by_client_id(client_order_id)
        except Exception as exc:
            if _is_authoritative_not_found(exc):
                return None
            raise RuntimeOperationError(ErrorCode.BROKER_ERROR, "get_order failed") from exc
        return self._order_to_snapshot(order)

    def get_order_by_broker_id(self, broker_order_id: str) -> OrderSnapshotPayload | None:
        self._require_verified()
        try:
            order = self._api.get_order_by_id(broker_order_id)
        except Exception as exc:
            if _is_authoritative_not_found(exc):
                return None
            raise RuntimeOperationError(ErrorCode.BROKER_ERROR, "get_order_by_id failed") from exc
        return self._order_to_snapshot(order)

    def list_order_fills(self, client_order_id: str) -> list[FillPayload]:
        self._require_verified()
        order = self.get_order(client_order_id)
        if order is None:
            raise RuntimeOperationError(ErrorCode.UNKNOWN_ORDER, f"no known order for {client_order_id!r}")
        activities_api = getattr(self._api, "get_account_activities", None)
        if activities_api is None:
            if not order.filled_quantity or not order.average_fill_price or not order.broker_order_id:
                return []
            return [FillPayload(
                fill_id=f"alpaca-cumulative-{order.broker_order_id}-{order.filled_quantity}",
                broker_order_id=order.broker_order_id, client_order_id=client_order_id,
                book_id=order.book_id or "", symbol=order.symbol or "", side=order.side or "",
                quantity=str(order.filled_quantity), price=order.average_fill_price,
                filled_at=order.updated_at, account_fingerprint=self.account_fingerprint(),
            )]
        try:
            activities = activities_api(activity_types=["FILL"])
        except Exception as exc:
            raise RuntimeOperationError(ErrorCode.BROKER_ERROR, "list fills failed") from exc
        fingerprint = self.account_fingerprint()
        result = []
        for activity in activities:
            if str(getattr(activity, "order_id", "")) != str(order.broker_order_id):
                continue
            # PR 9: no `"0"` defaults. A FILL activity missing its quantity
            # or price is a malformed observation, not a zero-price fill —
            # the payload's `__post_init__` rejects it, and the whole read
            # fails closed rather than returning a fabricated fill that
            # `paper_books` would book as free shares.
            result.append(FillPayload(
                fill_id=str(getattr(activity, "id", "")), broker_order_id=str(order.broker_order_id),
                client_order_id=client_order_id, book_id=order.book_id or "",
                symbol=str(getattr(activity, "symbol", None) or order.symbol or ""),
                side=getattr(activity, "side", None) or order.side,
                quantity=getattr(activity, "qty", None), price=getattr(activity, "price", None),
                filled_at=getattr(activity, "transaction_time", None) or order.updated_at,
                account_fingerprint=fingerprint,
            ))
        return result

    def list_open_orders(self) -> list[OrderSnapshotPayload]:
        self._require_verified()
        from alpaca.trading.enums import QueryOrderStatus
        from alpaca.trading.requests import GetOrdersRequest

        orders = self._api.get_orders(filter=GetOrdersRequest(status=QueryOrderStatus.OPEN))
        return [self._order_to_snapshot(o) for o in orders]

    def list_recent_orders(self, limit: int) -> list[OrderSnapshotPayload]:
        self._require_verified()
        from alpaca.trading.enums import QueryOrderStatus
        from alpaca.trading.requests import GetOrdersRequest

        orders = self._api.get_orders(
            filter=GetOrdersRequest(status=QueryOrderStatus.ALL, limit=limit, direction="desc")
        )
        return [self._order_to_snapshot(o) for o in orders]

    def get_account(self) -> AccountSnapshotPayload:
        self._require_verified()
        account = self._api.get_account()
        # PR 9: raw values are handed to the payload, whose `__post_init__`
        # is the single normalization boundary. Previously `str(account.cash)`
        # turned a missing value into the literal `"None"`, and a missing
        # `currency` was silently defaulted to `"USD"` rather than rejected
        # — a broker that stops reporting its account currency is a
        # malformed observation, not evidence the account is USD.
        return AccountSnapshotPayload(
            cash=getattr(account, "cash", None), equity=getattr(account, "equity", None),
            buying_power=getattr(account, "buying_power", None),
            currency=getattr(account, "currency", None),
            as_of=datetime.now(timezone.utc).isoformat(),
        )

    def list_positions(self) -> list[PositionSnapshotPayload]:
        self._require_verified()
        positions = self._api.get_all_positions()
        now = datetime.now(timezone.utc).isoformat()
        # PR 9: quantity/cost-basis normalization happens in the payload's
        # `__post_init__`, so an unparseable broker value fails closed here
        # instead of reaching ledger reconciliation as a string.
        return [
            PositionSnapshotPayload(
                symbol=str(getattr(p, "symbol", "")),
                quantity=getattr(p, "qty", None),
                average_entry_price=getattr(p, "avg_entry_price", None),
                market_value=getattr(p, "market_value", None),
                as_of=now,
            )
            for p in positions
        ]

    def cancel_order(self, client_order_id: str) -> OrderSnapshotPayload:
        self._require_verified()
        existing = self.get_order(client_order_id)
        if existing is None:
            raise RuntimeOperationError(ErrorCode.UNKNOWN_ORDER, f"no known order for {client_order_id!r}")
        if existing.broker_order_id:
            try:
                self._api.cancel_order_by_id(existing.broker_order_id)
            except Exception as exc:
                raise RuntimeOperationError(ErrorCode.BROKER_ERROR, "cancel_order failed") from exc
        updated = self.get_order(client_order_id)
        result = updated if updated is not None else existing
        if result.status in ("ACCEPTED", "SUBMITTED"):
            result = replace(
                result, status="CANCEL_REQUESTED",
                raw_broker_status=f"cancel_requested:{result.raw_broker_status or 'unknown'}",
            )
        return result

    def _order_to_snapshot(self, order: object) -> OrderSnapshotPayload:
        """Translate one raw `alpaca-py` order into the normalized contract.

        PR 9: every field goes through `normalization.py` rather than a bare
        `str(...)`. Three concrete defects this closes:

        * `limit_price` used `str(getattr(order, "limit_price", "")) or None`,
          which yields the *string* `"None"` for a market order — truthy, so
          it survived the `or None`, and then crashed the main process's
          `Decimal(...)` parse.
        * `time_in_force` read `getattr(<enum-or-str>, "value", "day")`, so a
          broker reporting a plain string `"gtc"` silently normalized to
          `DAY`, misstating the order's lifetime.
        * nothing asserted the mapped status was in the shared vocabulary.

        Also no longer fabricated: a missing `filled_qty` used to become the
        integer `0` via `order.filled_qty or 0` — indistinguishable from a
        broker genuinely reporting zero shares filled — and a missing
        `submitted_at`/`updated_at` used to become *this process's* current
        clock reading, fabricating a broker timestamp that was never
        observed. Both now fail closed through `normalize_exact_int`/
        `normalize_timestamp_string` instead.
        """
        raw_status = getattr(order.status, "value", order.status)
        status = _map_status(raw_status)
        raw_side = getattr(order, "side", None)
        raw_tif = getattr(order, "time_in_force", None)
        return OrderSnapshotPayload(
            intent_id=str(order.client_order_id), client_order_id=str(order.client_order_id),
            broker_order_id=str(order.id) if getattr(order, "id", None) else None,
            status=status, raw_broker_status=str(raw_status),
            quantity=normalize_exact_int(order.qty, "broker order quantity"),
            filled_quantity=normalize_exact_int(
                getattr(order, "filled_qty", None), "broker order filled_qty"
            ),
            average_fill_price=normalize_optional_decimal_string(
                getattr(order, "filled_avg_price", None), "broker order filled_avg_price"
            ),
            # A naive (tzinfo-less) broker timestamp is treated as UTC by
            # `normalize_timestamp_string` — Alpaca's paper API reports UTC —
            # rather than silently defaulted from this process's own clock.
            # This is a documented contract rule (docs/library-migration/
            # DECISIONS.md D8), not an unstated coercion.
            submitted_at=normalize_timestamp_string(
                getattr(order, "submitted_at", None), "broker order submitted_at"
            ),
            updated_at=normalize_timestamp_string(
                getattr(order, "updated_at", None), "broker order updated_at"
            ),
            book_id=_book_from_client_order_id(str(order.client_order_id)),
            symbol=str(getattr(order, "symbol", "")) or None,
            side=normalize_side(getattr(raw_side, "value", raw_side), "broker order side"),
            limit_price=normalize_optional_decimal_string(
                getattr(order, "limit_price", None), "broker order limit_price"
            ),
            # Milestone 11 follow-up 3: no default, ever. An earlier version
            # of this rule defaulted an absent `time_in_force` to `"DAY"`
            # when the order's `client_order_id` matched this project's own
            # namespace prefix (`"intent-"`/`"epb-"`) — but a namespace
            # prefix is not proof of ownership, only a pattern in
            # broker-echoed data that a manually placed or unrelated
            # application's order could coincidentally (or deliberately)
            # match. `list_open_orders`/`list_recent_orders` are
            # account-wide broker reads with no trusted submission context
            # to fall back on, so an absent `time_in_force` now always fails
            # closed, regardless of `client_order_id`.
            time_in_force=normalize_time_in_force(
                getattr(raw_tif, "value", raw_tif) if raw_tif is not None else None,
                "broker order time_in_force",
            ),
            account_fingerprint=self.account_fingerprint(),
        )

    # =====================================================================
    # paper-runtime.v3 attached orders (docs/volatile-swing-plan.md Step 6B)
    # =====================================================================
    #
    # Alpaca PAPER only. Every write re-proves the paper endpoint
    # immediately before the call (not only at construction), so nothing
    # here can reach a non-paper endpoint even if the client object were
    # swapped. No bracket order is ever built: OTO with one stop-loss leg
    # only (docs/alpaca-capability/README.md finding 5). These methods have
    # not been run against the network; tests exercise request
    # construction and response translation with fakes.

    def _require_paper_write(self) -> None:
        self._require_verified()
        if not self._verify_paper_endpoint():
            raise RuntimeOperationError(
                ErrorCode.NOT_PAPER_MODE,
                "Alpaca client endpoint is not the paper endpoint — refusing attached-order write",
            )

    def _client(self) -> Any:
        """The alpaca-py TradingClient (untyped here: the SDK is imported
        lazily and only inside this child process)."""
        return self._api

    def _lookup_by_client_id(self, client_order_id: str) -> Any | None:
        try:
            return self._client().get_order_by_client_id(client_order_id)
        except Exception as exc:
            if _is_authoritative_not_found(exc):
                return None
            raise RuntimeOperationError(
                ErrorCode.BROKER_ERROR, "get_order_by_client_id failed", retryable=True,
            ) from exc

    def _read_nested(self, broker_order_id: str) -> Any | None:
        """Nested read: an OTO parent carries its legs (finding 8)."""
        from alpaca.trading.requests import GetOrderByIdRequest

        try:
            return self._client().get_order_by_id(broker_order_id, filter=GetOrderByIdRequest(nested=True))
        except Exception as exc:
            if _is_authoritative_not_found(exc):
                return None
            raise RuntimeOperationError(
                ErrorCode.BROKER_ERROR, "get_order_by_id failed", retryable=True,
            ) from exc

    def _tree_or_unknown(self, broker_order_id: str, action: str) -> AttachedOrderPayload:
        order = self._read_nested(broker_order_id)
        if order is None:
            raise RuntimeOperationError(
                ErrorCode.SUBMISSION_UNKNOWN,
                f"{action}: the broker accepted the request but the order {broker_order_id!r} cannot be "
                "read back; reconcile with GET_ORDER_WITH_LEGS before any further action",
                retryable=False,
            )
        return _order_to_attached(order)

    def get_order_tree(
        self, *, client_order_id: str | None = None, broker_order_id: str | None = None,
    ) -> AttachedOrderPayload | None:
        self._require_verified()
        if (client_order_id is None) == (broker_order_id is None):
            raise RuntimeOperationError(
                ErrorCode.VALIDATION_FAILED, "give exactly one of client_order_id/broker_order_id",
            )
        if client_order_id is not None:
            found = self._lookup_by_client_id(client_order_id)
            if found is None:
                return None
            broker_order_id = str(found.id)
        assert broker_order_id is not None
        order = self._read_nested(broker_order_id)
        return None if order is None else _order_to_attached(order)

    def _submit_once(self, client_order_id: str, order_request: object, action: str) -> AttachedOrderPayload:
        """Submit exactly once. On any exception, look the order up by its
        client order id before deciding; never blind-retry."""
        try:
            order = self._client().submit_order(order_data=order_request)
        except Exception as exc:
            recovered = self._lookup_by_client_id(client_order_id)
            if recovered is not None:
                return self._tree_or_unknown(str(recovered.id), action)
            if _http_status(exc) in _DEFINITIVE_REJECT_STATUSES:
                raise RuntimeOperationError(
                    ErrorCode.BROKER_REJECTED,
                    f"{action} was rejected by the broker (HTTP {_http_status(exc)}): {_broker_message(exc)}",
                    retryable=False,
                ) from exc
            raise RuntimeOperationError(
                ErrorCode.SUBMISSION_UNKNOWN,
                f"{action} outcome is unknown after the broker call; look the order up by client_order_id "
                "before retrying — do not resubmit",
                retryable=False,
            ) from exc
        return self._tree_or_unknown(str(order.id), action)

    def submit_oto_order(self, request: OtoOrderRequest) -> AttachedOrderPayload:
        self._require_paper_write()
        self._validate_asset(request.symbol)
        existing = self.get_order_tree(client_order_id=request.client_order_id)
        if existing is not None:
            check_oto_matches(existing, request)
            return existing  # idempotent replay — never resubmit
        return self._submit_once(request.client_order_id, build_oto_order_request(request), "submit_oto_order")

    def submit_exit_order(self, request: ExitOrderRequest) -> AttachedOrderPayload:
        self._require_paper_write()
        self._validate_asset(request.symbol)
        existing = self.get_order_tree(client_order_id=request.client_order_id)
        if existing is not None:
            check_exit_matches(existing, request)
            return existing
        return self._submit_once(request.client_order_id, build_exit_order_request(request), "submit_exit_order")

    def cancel_attached_order(self, broker_order_id: str) -> AttachedOrderPayload:
        self._require_paper_write()
        current = self._read_nested(broker_order_id)
        if current is None:
            raise RuntimeOperationError(ErrorCode.UNKNOWN_ORDER, f"no known order {broker_order_id!r}")
        payload = _order_to_attached(current)
        if payload.broker_state == "replaced":
            raise RuntimeOperationError(
                ErrorCode.VALIDATION_FAILED,
                f"order is already replaced (replaced_by={payload.replaced_by}); follow replaced_by",
            )
        if payload.is_terminal or payload.broker_state == "pending_cancel":
            return payload
        try:
            # Cancelling an OTO parent cancels its held legs at the broker.
            self._client().cancel_order_by_id(broker_order_id)
        except Exception as exc:
            if _http_status(exc) in _DEFINITIVE_REJECT_STATUSES:
                raise RuntimeOperationError(
                    ErrorCode.BROKER_REJECTED,
                    f"cancel was refused by the broker (HTTP {_http_status(exc)}): {_broker_message(exc)}",
                    retryable=False,
                ) from exc
            raise RuntimeOperationError(
                ErrorCode.BROKER_TIMEOUT, "cancel outcome unknown; re-read the order before acting",
                retryable=False,
            ) from exc
        return self._tree_or_unknown(broker_order_id, "cancel_attached_order")

    def replace_stop_order(self, request: StopReplaceRequest) -> StopReplaceResult:
        self._require_paper_write()
        existing = self.get_order_tree(client_order_id=request.replacement_client_order_id)
        if existing is not None:
            check_replacement_matches(existing, request)
            replaced = self.get_order_tree(broker_order_id=request.broker_order_id)
            if replaced is None:
                raise RuntimeOperationError(ErrorCode.UNKNOWN_ORDER, f"no known order {request.broker_order_id!r}")
            return StopReplaceResult(replaced=replaced, replacement=existing)
        target = self.get_order_tree(broker_order_id=request.broker_order_id)
        if target is None:
            raise RuntimeOperationError(ErrorCode.UNKNOWN_ORDER, f"no known order {request.broker_order_id!r}")
        check_stop_replacement(target, request.stop_price)
        try:
            replacement = self._client().replace_order_by_id(
                request.broker_order_id, order_data=build_stop_replace_request(request),
            )
        except Exception as exc:
            recovered = self._lookup_by_client_id(request.replacement_client_order_id)
            if recovered is None and _http_status(exc) in _DEFINITIVE_REJECT_STATUSES:
                raise RuntimeOperationError(
                    ErrorCode.BROKER_REJECTED,
                    f"replace was refused by the broker (HTTP {_http_status(exc)}): {_broker_message(exc)}",
                    retryable=False,
                ) from exc
            if recovered is None:
                raise RuntimeOperationError(
                    ErrorCode.SUBMISSION_UNKNOWN,
                    "replace outcome is unknown; look up replacement_client_order_id before acting",
                    retryable=False,
                ) from exc
            replacement = recovered
        new_order = self._tree_or_unknown(str(replacement.id), "replace_stop_order")
        old_order = self._tree_or_unknown(request.broker_order_id, "replace_stop_order")
        return StopReplaceResult(replaced=old_order, replacement=new_order)


# --- paper-runtime.v3 request construction / response translation ---------

# HTTP statuses on which Alpaca definitively did not create (or change) the
# order: 403 (for example 40310000 insufficient qty / buying power) and
# 422 (unprocessable). Anything else — timeouts, 5xx, transport errors — is
# an unknown outcome.
_DEFINITIVE_REJECT_STATUSES = frozenset({400, 403, 422})

_ORDER_CLASS_MAP = {"simple": "SIMPLE", "": "SIMPLE", "oto": "OTO"}
_ORDER_TYPE_MAP = {"limit": "LIMIT", "market": "MARKET", "stop": "STOP"}


def _raw(value: Any) -> Any:
    return getattr(value, "value", value)


def _http_status(exc: Exception) -> int | None:
    status = getattr(exc, "status_code", None)
    if status is None:
        status = getattr(getattr(exc, "response", None), "status_code", None)
    return status if isinstance(status, int) else None


def _broker_message(exc: Exception) -> str:
    # The broker's own message only (no request echo, never credentials);
    # truncated so an unexpected body cannot flood the response line.
    # alpaca-py's APIError.message parses the body and raises on non-JSON.
    try:
        message = getattr(exc, "message", None)
    except Exception:
        message = None
    return str(message or type(exc).__name__)[:200]


def build_oto_order_request(request: OtoOrderRequest) -> object:
    """A GTC LIMIT BUY with one stop-loss leg. `order_class=OTO`, never
    BRACKET; no take-profit leg; one time in force for every leg (A3)."""
    from alpaca.trading.enums import OrderClass, OrderSide, TimeInForce
    from alpaca.trading.requests import LimitOrderRequest, StopLossRequest

    if request.order_class != "OTO" or request.time_in_force != "GTC" or request.side != "BUY":
        raise RuntimeOperationError(ErrorCode.VALIDATION_FAILED, "only a GTC OTO LIMIT BUY can be built")
    return LimitOrderRequest(
        symbol=request.symbol, qty=request.quantity, side=OrderSide.BUY, time_in_force=TimeInForce.GTC,
        limit_price=float(Decimal(request.limit_price)), order_class=OrderClass.OTO,
        stop_loss=StopLossRequest(stop_price=float(Decimal(request.stop_price))),
        client_order_id=request.client_order_id, extended_hours=False,
    )


def build_exit_order_request(request: ExitOrderRequest) -> object:
    from alpaca.trading.enums import OrderClass, OrderSide, TimeInForce
    from alpaca.trading.requests import LimitOrderRequest, MarketOrderRequest, StopOrderRequest

    if request.side != "SELL":
        raise RuntimeOperationError(ErrorCode.VALIDATION_FAILED, "an exit order must be a SELL")
    common = dict(
        symbol=request.symbol, qty=request.quantity, side=OrderSide.SELL,
        time_in_force=TimeInForce.GTC if request.time_in_force == "GTC" else TimeInForce.DAY,
        order_class=OrderClass.SIMPLE, client_order_id=request.client_order_id, extended_hours=False,
    )
    if request.order_type == "LIMIT" and request.limit_price is not None:
        return LimitOrderRequest(limit_price=float(Decimal(request.limit_price)), **common)
    if request.order_type == "STOP" and request.stop_price is not None:
        return StopOrderRequest(stop_price=float(Decimal(request.stop_price)), **common)
    if request.order_type == "MARKET":
        return MarketOrderRequest(**common)
    raise RuntimeOperationError(ErrorCode.VALIDATION_FAILED, f"cannot build a {request.order_type} exit")


def build_stop_replace_request(request: StopReplaceRequest) -> object:
    """Only the stop price changes; the broker assigns a new order id and
    the request's client id names the replacement."""
    from alpaca.trading.requests import ReplaceOrderRequest

    return ReplaceOrderRequest(
        stop_price=float(Decimal(request.stop_price)), client_order_id=request.replacement_client_order_id,
    )


def _order_to_attached(order: Any, parent_broker_order_id: str | None = None) -> AttachedOrderPayload:
    """Translate one raw alpaca-py order (with nested legs) into the v3
    contract, failing closed on any class, type or state it does not know.

    Alpaca's order object does not report its parent, so a leg read on its
    own (not through its parent) carries `parent_broker_order_id=None`;
    legs are meant to be read through the parent."""
    raw_status = _raw(getattr(order, "status", None))
    raw_class = str(_raw(getattr(order, "order_class", None)) or "").lower()
    raw_type = str(_raw(getattr(order, "type", None) or getattr(order, "order_type", None)) or "").lower()
    if raw_class not in _ORDER_CLASS_MAP:
        raise RuntimeOperationError(
            ErrorCode.VALIDATION_FAILED, f"unsupported broker order class {raw_class!r} — fail closed",
        )
    if raw_type not in _ORDER_TYPE_MAP:
        raise RuntimeOperationError(
            ErrorCode.VALIDATION_FAILED, f"unsupported broker order type {raw_type!r} — fail closed",
        )
    broker_order_id = str(getattr(order, "id", "") or "")
    raw_legs = getattr(order, "legs", None) or ()
    legs = tuple(_order_to_attached(leg, broker_order_id) for leg in raw_legs)
    replaces = getattr(order, "replaces", None)
    replaced_by = getattr(order, "replaced_by", None)
    raw_tif = getattr(order, "time_in_force", None)
    # Raw broker values go to the payload unchanged; its `__post_init__` is
    # the single fail-closed normalization boundary (a missing quantity,
    # time in force or timestamp is refused there, never defaulted).
    raw: Any = {
        "quantity": getattr(order, "qty", None), "filled_quantity": getattr(order, "filled_qty", None),
        "time_in_force": _raw(raw_tif) if raw_tif is not None else None,
        "submitted_at": getattr(order, "submitted_at", None), "updated_at": getattr(order, "updated_at", None),
        "filled_at": getattr(order, "filled_at", None),
    }
    return AttachedOrderPayload(
        broker_order_id=broker_order_id, client_order_id=str(getattr(order, "client_order_id", "") or ""),
        parent_broker_order_id=parent_broker_order_id, order_class=_ORDER_CLASS_MAP[raw_class],
        order_type=_ORDER_TYPE_MAP[raw_type], symbol=str(getattr(order, "symbol", "") or ""),
        side=_raw(getattr(order, "side", None)),
        quantity=raw["quantity"], filled_quantity=raw["filled_quantity"],
        average_fill_price=getattr(order, "filled_avg_price", None),
        limit_price=getattr(order, "limit_price", None), stop_price=getattr(order, "stop_price", None),
        time_in_force=raw["time_in_force"],
        status=_map_status(str(raw_status)), broker_state=str(raw_status),
        submitted_at=raw["submitted_at"], updated_at=raw["updated_at"],
        replaces=None if replaces is None else str(replaces),
        replaced_by=None if replaced_by is None else str(replaced_by), legs=legs, filled_at=raw["filled_at"],
    )


def _book_from_client_order_id(client_order_id: str) -> str | None:
    if client_order_id.startswith("epb-baseline-"):
        return "BASELINE"
    if client_order_id.startswith("epb-enhanced-"):
        return "ENHANCED"
    return None


def _is_authoritative_not_found(exc: Exception) -> bool:
    """Only an explicit HTTP 404 is authoritative broker absence."""
    status = getattr(exc, "status_code", None)
    if status is None:
        response = getattr(exc, "response", None)
        status = getattr(response, "status_code", None)
    return status == 404
