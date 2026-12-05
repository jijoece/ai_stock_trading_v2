"""The broker boundary every gateway implementation satisfies
(docs/milestone-4.md Step 7). `dispatcher.py` programs against this
Protocol only — it never imports LumiBot or a specific broker SDK directly,
mirroring how the main repo's `execution/adapter_protocol.py` keeps
orchestration code framework-neutral.

`DeterministicBrokerGateway` (offline, in-memory) and
`LumiBotAlpacaPaperGateway` (real, credentialed) are the two implementations
in this package.
"""
from __future__ import annotations

from typing import Protocol, runtime_checkable

from .attached_orders import (
    AttachedOrderPayload, ExitOrderRequest, OtoOrderRequest, StopReplaceRequest, StopReplaceResult,
)
from .models import AccountSnapshotPayload, FillPayload, OrderIntentPayload, OrderSnapshotPayload, PositionSnapshotPayload


class BrokerGateway(Protocol):
    broker_provider: str
    lumibot_version: str | None

    def is_paper_mode_verified(self) -> bool:
        """True only if the underlying broker connection has been proven to
        point at a paper-trading endpoint — never inferred from a default."""
        ...

    def submit_order(self, intent: OrderIntentPayload) -> OrderSnapshotPayload:
        """Submit exactly once for a given `intent.idempotency_key`; a
        second call with the same key must return the existing order
        (docs/milestone-4.md Step 8), never submit a second broker order."""
        ...

    def get_order(self, client_order_id: str) -> OrderSnapshotPayload | None:
        ...

    def get_order_by_broker_id(self, broker_order_id: str) -> OrderSnapshotPayload | None:
        ...

    def list_order_fills(self, client_order_id: str) -> list[FillPayload]:
        ...

    def account_fingerprint(self) -> str:
        """Stable one-way identifier; never the raw broker account ID."""
        ...

    def list_open_orders(self) -> list[OrderSnapshotPayload]:
        ...

    def list_recent_orders(self, limit: int) -> list[OrderSnapshotPayload]:
        ...

    def get_account(self) -> AccountSnapshotPayload:
        ...

    def list_positions(self) -> list[PositionSnapshotPayload]:
        ...

    def cancel_order(self, client_order_id: str) -> OrderSnapshotPayload:
        ...


@runtime_checkable
class AttachedOrderGateway(Protocol):
    """paper-runtime.v3 attached-order operations (docs/volatile-swing-plan.md
    Step 6B). A gateway that does not implement all of these cannot serve the
    v3 attached-order operations; the dispatcher fails closed for it.

    Every method returns broker truth read back after the action, never an
    optimistic projection of what the action should have done."""

    def submit_oto_order(self, request: OtoOrderRequest) -> AttachedOrderPayload:
        """GTC LIMIT BUY parent + GTC stop-market SELL leg, exactly once per
        `request.client_order_id`; a replay returns the existing order tree."""
        ...

    def get_order_tree(
        self, *, client_order_id: str | None = None, broker_order_id: str | None = None,
    ) -> AttachedOrderPayload | None:
        """Nested read: an OTO parent carries its legs."""
        ...

    def cancel_attached_order(self, broker_order_id: str) -> AttachedOrderPayload:
        """Cancel one order; cancelling a parent cancels its held legs."""
        ...

    def replace_stop_order(self, request: StopReplaceRequest) -> StopReplaceResult:
        """Replace a stop's price; the broker assigns a new order id."""
        ...

    def submit_exit_order(self, request: ExitOrderRequest) -> AttachedOrderPayload:
        """A plain SELL (LIMIT, MARKET, or GTC STOP), exactly once per
        `request.client_order_id`."""
        ...
