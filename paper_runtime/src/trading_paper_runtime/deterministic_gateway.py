"""In-memory, deterministic `BrokerGateway` for offline isolated-runtime
tests (docs/milestone-4.md Step 16.C). No network, no credentials, no
randomness — every fill is either scripted via `.script_fill(...)` or left
at the default post-submit state (`ACCEPTED`, unfilled) until scripted.

This is *not* the same object as the main repo's
`trading_research.runtime.deterministic_adapter.DeterministicPaperAdapter`
— that one lives across the process boundary in the main project and is
never imported here (docs/milestone-4.md: "the isolated runtime must not
... access the main database" / no cross-boundary imports at all).
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import hashlib

from .attached_orders import (
    TERMINAL_STATES,
    WORKING_STATES,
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
from .errors import ErrorCode, RuntimeOperationError
from .lumibot_gateway import _map_status
from .models import AccountSnapshotPayload, FillPayload, OrderIntentPayload, OrderSnapshotPayload, PositionSnapshotPayload


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


# Attached-order (paper-runtime.v3) fake: a deterministic clock that only
# advances on broker actions and simulated session closes.
_ATTACHED_EPOCH = datetime(2026, 1, 5, 14, 30, tzinfo=timezone.utc)

# Fault-injection points and the modes each accepts. `timeout_before`: the
# broker never received the request. `timeout_after`: the broker applied it
# but the response was lost. `reject`: the broker definitively refused it.
ATTACHED_FAULT_MODES: dict[str, frozenset[str]] = {
    "submit_oto": frozenset({"timeout_before", "timeout_after", "reject"}),
    "submit_exit": frozenset({"timeout_before", "timeout_after", "reject"}),
    "replace": frozenset({"timeout_before", "timeout_after", "reject"}),
    "cancel": frozenset({"timeout_before", "timeout_after", "reject"}),
    "get_order_tree": frozenset({"timeout"}),
}

# How an OTO's stop leg responds to a *partial* parent fill. Alpaca's real
# behaviour is not yet shown (docs/alpaca-capability/README.md), so both are
# modelled: COVER_FILLED activates the leg for the filled quantity;
# HELD_UNTIL_COMPLETE keeps it held (unprotective) until the parent fills
# completely — the uncovered case the main process's coverage check exists for.
PARTIAL_FILL_LEG_POLICIES = ("COVER_FILLED", "HELD_UNTIL_COMPLETE")


@dataclass
class _AttachedOrder:
    broker_order_id: str
    client_order_id: str
    parent_broker_order_id: str | None
    order_class: str
    order_type: str
    symbol: str
    side: str
    quantity: int
    time_in_force: str
    state: str
    submitted_at: str
    updated_at: str
    submitted_session: int
    limit_price: str | None = None
    stop_price: str | None = None
    filled_quantity: int = 0
    average_fill_price: str | None = None
    replaces: str | None = None
    replaced_by: str | None = None
    leg_ids: list[str] = field(default_factory=list)
    filled_at: str | None = None  # like Alpaca: set when the order becomes fully filled


@dataclass
class _ScriptedOutcome:
    status: str
    filled_quantity: int
    average_fill_price: str | None
    raw_broker_status: str


@dataclass
class DeterministicBrokerGateway:
    broker_provider: str = "alpaca"
    lumibot_version: str | None = "deterministic-fake"
    starting_cash: str = "100000"

    _orders: dict[str, OrderSnapshotPayload] = field(default_factory=dict)
    _order_symbol: dict[str, str] = field(default_factory=dict)
    _order_side: dict[str, str] = field(default_factory=dict)
    _intent_fingerprint: dict[str, tuple] = field(default_factory=dict)
    _scripts: dict[str, _ScriptedOutcome] = field(default_factory=dict)
    _positions: dict[str, PositionSnapshotPayload] = field(default_factory=dict)
    _fills: dict[str, list[FillPayload]] = field(default_factory=dict)
    _cash: Decimal | None = None
    submit_calls: list = field(default_factory=list)

    # -- paper-runtime.v3 attached-order model -----------------------------
    partial_fill_leg_policy: str = "COVER_FILLED"
    # Alpaca expires a GTC order after a fixed age; modelled in sessions.
    gtc_age_limit_sessions: int = 90
    # False models a cancel that is acknowledged as `pending_cancel` and only
    # completes on `settle_pending_cancel` (the caller must confirm it).
    cancel_settles_immediately: bool = True
    _attached: dict[str, _AttachedOrder] = field(default_factory=dict)
    _attached_by_client: dict[str, str] = field(default_factory=dict)
    _attached_seq: int = 0
    _session_index: int = 0
    _clock_ticks: int = 0
    _seen_events: set[str] = field(default_factory=set)
    _faults: dict[str, list[str]] = field(default_factory=dict)
    _delayed_views: dict[str, list] = field(default_factory=dict)
    attached_calls: list[tuple[str, str]] = field(default_factory=list)

    def is_paper_mode_verified(self) -> bool:
        return True

    def account_fingerprint(self) -> str:
        return "acct_" + hashlib.sha256(b"deterministic-alpaca-paper-account").hexdigest()[:32]

    def script_fill(
        self, client_order_id: str, *, status: str, filled_quantity: int,
        average_fill_price: str | None, raw_broker_status: str,
    ) -> None:
        """Pre-register the outcome `get_order`/`list_open_orders` will
        report the next time this order is looked up — the deterministic
        stand-in for a real broker's asynchronous fill callback."""
        self._scripts[client_order_id] = _ScriptedOutcome(
            status=status, filled_quantity=filled_quantity,
            average_fill_price=average_fill_price, raw_broker_status=raw_broker_status,
        )

    def submit_order(self, intent: OrderIntentPayload) -> OrderSnapshotPayload:
        self.submit_calls.append(intent.idempotency_key)
        fingerprint = (intent.symbol, intent.side, intent.quantity, intent.order_type, intent.limit_price)
        if intent.idempotency_key in self._orders:
            existing_fingerprint = self._intent_fingerprint[intent.idempotency_key]
            if existing_fingerprint != fingerprint:
                raise RuntimeOperationError(
                    ErrorCode.IDEMPOTENCY_CONFLICT,
                    f"idempotency_key {intent.idempotency_key!r} was already used for a different order",
                )
            return self._orders[intent.idempotency_key]

        now = _now_iso()
        snapshot = OrderSnapshotPayload(
            intent_id=intent.intent_id, client_order_id=intent.idempotency_key,
            broker_order_id=f"det-broker-{intent.idempotency_key}", status="ACCEPTED",
            raw_broker_status="new", quantity=intent.quantity, filled_quantity=0,
            average_fill_price=None, submitted_at=now, updated_at=now,
            book_id=intent.book_id, symbol=intent.symbol, side=intent.side,
            limit_price=intent.limit_price, account_fingerprint=self.account_fingerprint(),
        )
        self._orders[intent.idempotency_key] = snapshot
        self._order_symbol[intent.idempotency_key] = intent.symbol
        self._order_side[intent.idempotency_key] = intent.side
        self._intent_fingerprint[intent.idempotency_key] = fingerprint
        return snapshot

    def get_order(self, client_order_id: str) -> OrderSnapshotPayload | None:
        existing = self._orders.get(client_order_id)
        if existing is None:
            attached_id = self._attached_by_client.get(client_order_id)
            return self._legacy_snapshot(self._attached[attached_id]) if attached_id else None
        script = self._scripts.get(client_order_id)
        if script is None:
            return existing
        updated = OrderSnapshotPayload(
            intent_id=existing.intent_id, client_order_id=existing.client_order_id,
            broker_order_id=existing.broker_order_id, status=script.status,
            raw_broker_status=script.raw_broker_status, quantity=existing.quantity,
            filled_quantity=script.filled_quantity, average_fill_price=script.average_fill_price,
            submitted_at=existing.submitted_at, updated_at=_now_iso(),
            book_id=existing.book_id, symbol=existing.symbol, side=existing.side,
            limit_price=existing.limit_price, time_in_force=existing.time_in_force,
            account_fingerprint=self.account_fingerprint(),
        )
        delta = updated.filled_quantity - existing.filled_quantity
        self._orders[client_order_id] = updated
        if delta > 0 and updated.average_fill_price:
            symbol = self._order_symbol[client_order_id]
            side = self._order_side[client_order_id]
            self._apply_position(symbol, side, delta, updated.average_fill_price)
            broker_id = updated.broker_order_id or client_order_id
            fill = FillPayload(
                fill_id=f"det-fill-{client_order_id}-{updated.filled_quantity}",
                broker_order_id=broker_id, client_order_id=client_order_id,
                book_id=updated.book_id or "", symbol=symbol, side=side,
                quantity=str(delta), price=updated.average_fill_price,
                filled_at=updated.updated_at, account_fingerprint=self.account_fingerprint(),
            )
            self._fills.setdefault(client_order_id, []).append(fill)
        return updated

    def _apply_position(self, symbol: str, side: str, qty: int, price: str) -> None:
        # Minimal long-only average-cost position model, for reconciliation
        # tests only — not a general ledger.
        existing = self._positions.get(symbol)
        self._cash = Decimal(self.starting_cash) if self._cash is None else self._cash
        value = Decimal(price) * qty
        if side == "SELL":
            if existing is None or Decimal(existing.quantity) < qty:
                raise RuntimeOperationError(ErrorCode.VALIDATION_FAILED, "sell exceeds confirmed long position")
            new_qty = Decimal(existing.quantity) - qty
            self._cash += value
            if new_qty == 0:
                self._positions.pop(symbol, None)
            else:
                self._positions[symbol] = PositionSnapshotPayload(
                    symbol=symbol, quantity=str(new_qty), average_entry_price=existing.average_entry_price,
                    market_value=str(new_qty * Decimal(existing.average_entry_price)), as_of=_now_iso(),
                )
            return
        self._cash -= value
        if existing is None:
            self._positions[symbol] = PositionSnapshotPayload(
                symbol=symbol, quantity=str(qty), average_entry_price=price,
                market_value=str(Decimal(price) * qty), as_of=_now_iso(),
            )
            return
        old_qty = Decimal(existing.quantity)
        old_avg = Decimal(existing.average_entry_price)
        new_qty = old_qty + qty
        new_avg = (old_qty * old_avg + qty * Decimal(price)) / new_qty
        self._positions[symbol] = PositionSnapshotPayload(
            symbol=symbol, quantity=str(new_qty), average_entry_price=str(new_avg),
            market_value=str(new_qty * new_avg), as_of=_now_iso(),
        )

    def get_order_by_broker_id(self, broker_order_id: str) -> OrderSnapshotPayload | None:
        attached = self._attached.get(broker_order_id)
        if attached is not None:
            return self._legacy_snapshot(attached)
        return next((order for order in self._orders.values() if order.broker_order_id == broker_order_id), None)

    def list_order_fills(self, client_order_id: str) -> list[FillPayload]:
        self.get_order(client_order_id)
        return list(self._fills.get(client_order_id, ()))

    def list_open_orders(self) -> list[OrderSnapshotPayload]:
        legacy = [
            self.get_order(coid) for coid, o in list(self._orders.items())
            if o.status not in ("FILLED", "CANCELLED", "REJECTED", "ERROR")
        ]
        # Like Alpaca's open-order query, a `held` leg is not listed as its
        # own order (docs/alpaca-capability/README.md finding 8); a working
        # (activated) stop leg is, and so counts as shares already committed.
        attached = [
            self._legacy_snapshot(order) for order in self._attached.values()
            if order.state in WORKING_STATES
        ]
        return [o for o in legacy if o is not None] + attached

    def list_recent_orders(self, limit: int) -> list[OrderSnapshotPayload]:
        ordered = sorted(self._orders.values(), key=lambda o: o.submitted_at, reverse=True)
        legacy = [self.get_order(o.client_order_id) for o in ordered[:limit]]
        attached = [
            self._legacy_snapshot(order)
            for order in sorted(self._attached.values(), key=lambda o: o.submitted_at, reverse=True)
            if order.state != "held"
        ]
        return ([o for o in legacy if o is not None] + attached)[:limit]

    def get_account(self) -> AccountSnapshotPayload:
        cash = Decimal(self.starting_cash) if self._cash is None else self._cash
        return AccountSnapshotPayload(
            cash=str(cash), equity=str(cash), buying_power=str(cash), currency="USD", as_of=_now_iso(),
        )

    def list_positions(self) -> list[PositionSnapshotPayload]:
        return list(self._positions.values())

    def cancel_order(self, client_order_id: str) -> OrderSnapshotPayload:
        existing = self._orders.get(client_order_id)
        attached_id = self._attached_by_client.get(client_order_id)
        if existing is None and attached_id is not None:
            self.cancel_attached_order(attached_id)
            return self._legacy_snapshot(self._attached[attached_id])
        if existing is None:
            raise RuntimeOperationError(ErrorCode.UNKNOWN_ORDER, f"no known order for {client_order_id!r}")
        if existing.status in ("FILLED", "CANCELLED", "REJECTED", "ERROR"):
            return existing
        updated = OrderSnapshotPayload(
            intent_id=existing.intent_id, client_order_id=existing.client_order_id,
            broker_order_id=existing.broker_order_id, status="CANCELLED",
            raw_broker_status="canceled", quantity=existing.quantity,
            filled_quantity=existing.filled_quantity, average_fill_price=existing.average_fill_price,
            submitted_at=existing.submitted_at, updated_at=_now_iso(),
            book_id=existing.book_id, symbol=existing.symbol, side=existing.side,
            limit_price=existing.limit_price, time_in_force=existing.time_in_force,
            account_fingerprint=self.account_fingerprint(),
        )
        self._orders[client_order_id] = updated
        self._scripts.pop(client_order_id, None)
        return updated

    # =====================================================================
    # paper-runtime.v3 attached orders (OTO entry + GTC stop leg, exits)
    # =====================================================================

    # -- fake internals ----------------------------------------------------

    def _tick(self) -> str:
        self._clock_ticks += 1
        moment = _ATTACHED_EPOCH + timedelta(days=self._session_index, seconds=self._clock_ticks)
        return moment.isoformat()

    def _next_broker_id(self, prefix: str) -> str:
        self._attached_seq += 1
        return f"det-{prefix}-{self._attached_seq:06d}"

    def _consume_fault(self, operation: str) -> str | None:
        queue = self._faults.get(operation)
        return queue.pop(0) if queue else None

    def _payload(self, order: _AttachedOrder, *, with_legs: bool = True) -> AttachedOrderPayload:
        legs: tuple[AttachedOrderPayload, ...] = ()
        if with_legs and order.parent_broker_order_id is None:
            legs = tuple(self._payload(self._attached[leg_id], with_legs=False) for leg_id in order.leg_ids)
        return AttachedOrderPayload(
            broker_order_id=order.broker_order_id, client_order_id=order.client_order_id,
            parent_broker_order_id=order.parent_broker_order_id, order_class=order.order_class,
            order_type=order.order_type, symbol=order.symbol, side=order.side,
            quantity=order.quantity, filled_quantity=order.filled_quantity,
            average_fill_price=order.average_fill_price, limit_price=order.limit_price,
            stop_price=order.stop_price, time_in_force=order.time_in_force,
            status=_map_status(order.state), broker_state=order.state,
            submitted_at=order.submitted_at, updated_at=order.updated_at,
            replaces=order.replaces, replaced_by=order.replaced_by, legs=legs, filled_at=order.filled_at,
        )

    def _legacy_snapshot(self, order: _AttachedOrder) -> OrderSnapshotPayload:
        return OrderSnapshotPayload(
            intent_id=order.client_order_id, client_order_id=order.client_order_id,
            broker_order_id=order.broker_order_id, status=_map_status(order.state),
            raw_broker_status=order.state, quantity=order.quantity,
            filled_quantity=order.filled_quantity, average_fill_price=order.average_fill_price,
            submitted_at=order.submitted_at, updated_at=order.updated_at,
            book_id=None, symbol=order.symbol, side=order.side, limit_price=order.limit_price,
            time_in_force=order.time_in_force, account_fingerprint=self.account_fingerprint(),
        )

    def _require_attached(self, broker_order_id: str) -> _AttachedOrder:
        order = self._attached.get(broker_order_id)
        if order is None:
            raise RuntimeOperationError(ErrorCode.UNKNOWN_ORDER, f"no known order {broker_order_id!r}")
        return order

    def _client_id_in_use(self, client_order_id: str) -> bool:
        return client_order_id in self._orders or client_order_id in self._attached_by_client

    def _held_for_orders(self, symbol: str) -> int:
        """Shares already committed to working SELL orders (Alpaca's
        `held_for_orders`). A held leg commits nothing until it activates."""
        held = 0
        for order in self._attached.values():
            if order.symbol == symbol and order.side == "SELL" and order.state in WORKING_STATES:
                held += order.quantity - order.filled_quantity
        for legacy in self._orders.values():
            if legacy.symbol == symbol and legacy.side == "SELL" and legacy.status not in (
                "FILLED", "CANCELLED", "REJECTED", "ERROR", "EXPIRED",
            ):
                held += legacy.quantity - legacy.filled_quantity
        return held

    def _position_quantity(self, symbol: str) -> int:
        position = self._positions.get(symbol)
        return int(Decimal(position.quantity)) if position is not None else 0

    def _cascade_held_legs(self, parent: _AttachedOrder, state: str) -> None:
        for leg_id in parent.leg_ids:
            leg = self._attached[leg_id]
            if leg.state == "held":
                leg.state = state
                leg.updated_at = self._tick()

    def _sync_legs_after_parent_fill(self, parent: _AttachedOrder) -> None:
        if parent.filled_quantity <= 0:
            return
        complete = parent.state == "filled"
        if self.partial_fill_leg_policy == "HELD_UNTIL_COMPLETE" and not complete:
            return
        for leg_id in parent.leg_ids:
            leg = self._attached[leg_id]
            if leg.state in TERMINAL_STATES or leg.filled_quantity > 0:
                continue
            if leg.state == "held" or leg.quantity != parent.filled_quantity:
                # The stop covers exactly the shares the parent has bought.
                leg.quantity = parent.filled_quantity
                if leg.state == "held":
                    leg.state = "new"
                leg.updated_at = self._tick()

    # -- fault / event scripting (test controls) ---------------------------

    def inject_fault(self, operation: str, mode: str) -> None:
        """Queue one fault for the next call of `operation` (FIFO)."""
        allowed = ATTACHED_FAULT_MODES.get(operation)
        if allowed is None or mode not in allowed:
            raise ValueError(f"unsupported fault {operation!r}/{mode!r}")
        self._faults.setdefault(operation, []).append(mode)

    def delay_visibility(self, broker_order_id: str, *, reads: int) -> None:
        """Delayed events: the next `reads` reads of this order return its
        current view even if the broker state changes meanwhile."""
        order = self._require_attached(broker_order_id)
        self._delayed_views[broker_order_id] = [self._payload(order), reads]

    def fill_attached(
        self, broker_order_id: str, *, quantity: int, price: str, event_id: str | None = None,
    ) -> AttachedOrderPayload:
        """Apply one broker fill event. A repeated `event_id` (a duplicated
        event) is ignored, so a replayed callback cannot double-fill."""
        order = self._require_attached(broker_order_id)
        if event_id is not None:
            if event_id in self._seen_events:
                return self._payload(self._root(order))
            self._seen_events.add(event_id)
        if order.state not in WORKING_STATES:
            raise RuntimeOperationError(
                ErrorCode.VALIDATION_FAILED, f"order {broker_order_id} is {order.state} and cannot fill",
            )
        remaining = order.quantity - order.filled_quantity
        if not (0 < quantity <= remaining):
            raise RuntimeOperationError(ErrorCode.VALIDATION_FAILED, f"fill quantity {quantity} exceeds {remaining}")
        fill_price = Decimal(price)
        if order.side == "SELL":
            # A fill can never sell shares that are not held.
            if self._position_quantity(order.symbol) < quantity:
                raise RuntimeOperationError(ErrorCode.VALIDATION_FAILED, "sell fill exceeds held position")
        previous_cost = Decimal(order.average_fill_price or "0") * order.filled_quantity
        order.filled_quantity += quantity
        order.average_fill_price = str((previous_cost + fill_price * quantity) / order.filled_quantity)
        order.state = "filled" if order.filled_quantity == order.quantity else "partially_filled"
        order.updated_at = self._tick()
        if order.state == "filled":
            order.filled_at = order.updated_at
        self._apply_position(order.symbol, order.side, quantity, str(fill_price))
        self._fills.setdefault(order.client_order_id, []).append(FillPayload(
            fill_id=f"det-fill-{order.broker_order_id}-{order.filled_quantity}",
            broker_order_id=order.broker_order_id, client_order_id=order.client_order_id,
            book_id="", symbol=order.symbol, side=order.side, quantity=str(quantity),
            price=str(fill_price), filled_at=order.updated_at, account_fingerprint=self.account_fingerprint(),
        ))
        if order.leg_ids:
            self._sync_legs_after_parent_fill(order)
        return self._payload(self._root(order))

    def trigger_stop(self, broker_order_id: str, *, price: str, event_id: str | None = None) -> AttachedOrderPayload:
        """A working stop triggers and fills its whole remaining quantity."""
        order = self._require_attached(broker_order_id)
        if order.order_type != "STOP":
            raise RuntimeOperationError(ErrorCode.VALIDATION_FAILED, "trigger_stop needs a STOP order")
        return self.fill_attached(
            broker_order_id, quantity=order.quantity - order.filled_quantity, price=price, event_id=event_id,
        )

    def reject_attached(self, broker_order_id: str) -> AttachedOrderPayload:
        """An asynchronous broker rejection after acceptance."""
        order = self._require_attached(broker_order_id)
        if order.state in TERMINAL_STATES:
            raise RuntimeOperationError(ErrorCode.VALIDATION_FAILED, f"order is already {order.state}")
        order.state = "rejected"
        order.updated_at = self._tick()
        self._cascade_held_legs(order, "canceled")
        return self._payload(self._root(order))

    def settle_pending_cancel(self, broker_order_id: str) -> AttachedOrderPayload:
        order = self._require_attached(broker_order_id)
        if order.state != "pending_cancel":
            raise RuntimeOperationError(ErrorCode.VALIDATION_FAILED, f"order is {order.state}, not pending_cancel")
        order.state = "canceled"
        order.updated_at = self._tick()
        self._cascade_held_legs(order, "canceled")
        return self._payload(self._root(order))

    def close_session(self) -> None:
        """Simulated session close: DAY orders expire; GTC orders persist
        until `gtc_age_limit_sessions` sessions after their submission (a
        replacement restarts the age). Held legs of an expired parent are
        cancelled with it."""
        self._session_index += 1
        self._clock_ticks = 0
        expired_parents = []
        for order in self._attached.values():
            if order.state in TERMINAL_STATES:
                continue
            if order.state == "held":
                # A held leg follows its parent (cascade below), never its own age.
                continue
            age = self._session_index - order.submitted_session
            if order.time_in_force == "DAY" or age >= self.gtc_age_limit_sessions:
                order.state = "expired"
                order.updated_at = self._tick()
                if order.leg_ids:
                    expired_parents.append(order)
        for parent in expired_parents:
            self._cascade_held_legs(parent, "canceled")

    def _root(self, order: _AttachedOrder) -> _AttachedOrder:
        if order.parent_broker_order_id is None:
            return order
        return self._attached[order.parent_broker_order_id]

    # -- AttachedOrderGateway ----------------------------------------------

    def submit_oto_order(self, request: OtoOrderRequest) -> AttachedOrderPayload:
        self.attached_calls.append(("submit_oto", request.client_order_id))
        fault = self._consume_fault("submit_oto")
        if fault == "reject":
            raise RuntimeOperationError(ErrorCode.BROKER_REJECTED, "broker rejected the OTO order", retryable=False)
        if fault == "timeout_before":
            raise RuntimeOperationError(
                ErrorCode.SUBMISSION_UNKNOWN, "submit_oto_order timed out; look up by client_order_id",
                retryable=False,
            )
        existing_id = self._attached_by_client.get(request.client_order_id)
        if existing_id is not None:
            existing = self._payload(self._attached[existing_id])
            check_oto_matches(existing, request)
            return existing
        if self._client_id_in_use(request.client_order_id):
            raise RuntimeOperationError(
                ErrorCode.IDEMPOTENCY_CONFLICT, "client_order_id already used by a different order",
            )
        now = self._tick()
        parent = _AttachedOrder(
            broker_order_id=self._next_broker_id("oto"), client_order_id=request.client_order_id,
            parent_broker_order_id=None, order_class="OTO", order_type="LIMIT", symbol=request.symbol,
            side="BUY", quantity=request.quantity, time_in_force=request.time_in_force, state="new",
            submitted_at=now, updated_at=now, submitted_session=self._session_index,
            limit_price=request.limit_price,
        )
        leg = _AttachedOrder(
            broker_order_id=self._next_broker_id("leg"),
            # The broker chooses a leg's client order id.
            client_order_id=f"det-leg-client-{self._attached_seq:06d}",
            parent_broker_order_id=parent.broker_order_id, order_class="OTO", order_type="STOP",
            symbol=request.symbol, side="SELL", quantity=request.quantity,
            # One time in force covers every leg (A3).
            time_in_force=request.time_in_force, state="held", submitted_at=now, updated_at=now,
            submitted_session=self._session_index, stop_price=request.stop_price,
        )
        parent.leg_ids.append(leg.broker_order_id)
        for order in (parent, leg):
            self._attached[order.broker_order_id] = order
            self._attached_by_client[order.client_order_id] = order.broker_order_id
        if fault == "timeout_after":
            raise RuntimeOperationError(
                ErrorCode.SUBMISSION_UNKNOWN, "submit_oto_order response lost; look up by client_order_id",
                retryable=False,
            )
        return self._payload(parent)

    def get_order_tree(
        self, *, client_order_id: str | None = None, broker_order_id: str | None = None,
    ) -> AttachedOrderPayload | None:
        if (client_order_id is None) == (broker_order_id is None):
            raise RuntimeOperationError(ErrorCode.VALIDATION_FAILED, "give exactly one of client_order_id/broker_order_id")
        if self._consume_fault("get_order_tree") == "timeout":
            raise RuntimeOperationError(ErrorCode.BROKER_TIMEOUT, "order read timed out")
        if client_order_id is not None:
            broker_order_id = self._attached_by_client.get(client_order_id)
        if broker_order_id is None or broker_order_id not in self._attached:
            return None
        delayed = self._delayed_views.get(broker_order_id)
        if delayed is not None and delayed[1] > 0:
            delayed[1] -= 1
            return delayed[0]
        return self._payload(self._attached[broker_order_id])

    def cancel_attached_order(self, broker_order_id: str) -> AttachedOrderPayload:
        self.attached_calls.append(("cancel", broker_order_id))
        order = self._require_attached(broker_order_id)
        fault = self._consume_fault("cancel")
        if fault == "reject":
            raise RuntimeOperationError(ErrorCode.BROKER_REJECTED, "broker refused the cancel", retryable=False)
        if fault == "timeout_before":
            raise RuntimeOperationError(
                ErrorCode.BROKER_TIMEOUT, "cancel timed out; re-read the order before acting", retryable=False,
            )
        if order.state == "replaced":
            raise RuntimeOperationError(
                ErrorCode.VALIDATION_FAILED,
                f"order is already replaced (replaced_by={order.replaced_by}); follow replaced_by",
            )
        if order.state in TERMINAL_STATES or order.state == "pending_cancel":
            return self._payload(order)
        if self.cancel_settles_immediately:
            order.state = "canceled"
            order.updated_at = self._tick()
            # Cancelling a parent cancels its *held* legs; an already active
            # leg (protecting filled shares) is left working.
            self._cascade_held_legs(order, "canceled")
        else:
            order.state = "pending_cancel"
            order.updated_at = self._tick()
        if fault == "timeout_after":
            raise RuntimeOperationError(
                ErrorCode.BROKER_TIMEOUT, "cancel response lost; re-read the order before acting", retryable=False,
            )
        return self._payload(order)

    def replace_stop_order(self, request: StopReplaceRequest) -> StopReplaceResult:
        self.attached_calls.append(("replace", request.broker_order_id))
        fault = self._consume_fault("replace")
        existing_id = self._attached_by_client.get(request.replacement_client_order_id)
        if existing_id is not None:
            replacement = self._payload(self._attached[existing_id])
            check_replacement_matches(replacement, request)
            return StopReplaceResult(
                replaced=self._payload(self._require_attached(request.broker_order_id)), replacement=replacement,
            )
        if self._client_id_in_use(request.replacement_client_order_id):
            raise RuntimeOperationError(ErrorCode.IDEMPOTENCY_CONFLICT, "replacement client id already in use")
        target = self._require_attached(request.broker_order_id)
        check_stop_replacement(self._payload(target, with_legs=False), request.stop_price)
        if fault == "reject":
            raise RuntimeOperationError(ErrorCode.BROKER_REJECTED, "broker refused the replace", retryable=False)
        if fault == "timeout_before":
            raise RuntimeOperationError(
                ErrorCode.SUBMISSION_UNKNOWN, "replace timed out; look up the replacement client id",
                retryable=False,
            )
        now = self._tick()
        replacement_order = _AttachedOrder(
            broker_order_id=self._next_broker_id("leg" if target.parent_broker_order_id else "stop"),
            client_order_id=request.replacement_client_order_id,
            parent_broker_order_id=target.parent_broker_order_id, order_class=target.order_class,
            order_type="STOP", symbol=target.symbol, side="SELL", quantity=target.quantity,
            time_in_force=target.time_in_force, state="held" if target.state == "held" else "new",
            submitted_at=now, updated_at=now, submitted_session=self._session_index,
            stop_price=request.stop_price, replaces=target.broker_order_id,
        )
        target.state = "replaced"
        target.replaced_by = replacement_order.broker_order_id
        target.updated_at = now
        self._attached[replacement_order.broker_order_id] = replacement_order
        self._attached_by_client[replacement_order.client_order_id] = replacement_order.broker_order_id
        if target.parent_broker_order_id is not None:
            self._attached[target.parent_broker_order_id].leg_ids.append(replacement_order.broker_order_id)
        if fault == "timeout_after":
            raise RuntimeOperationError(
                ErrorCode.SUBMISSION_UNKNOWN, "replace response lost; look up the replacement client id",
                retryable=False,
            )
        return StopReplaceResult(
            replaced=self._payload(target, with_legs=False),
            replacement=self._payload(replacement_order, with_legs=False),
        )

    def submit_exit_order(self, request: ExitOrderRequest) -> AttachedOrderPayload:
        self.attached_calls.append(("submit_exit", request.client_order_id))
        fault = self._consume_fault("submit_exit")
        if fault == "reject":
            raise RuntimeOperationError(ErrorCode.BROKER_REJECTED, "broker rejected the exit order", retryable=False)
        if fault == "timeout_before":
            raise RuntimeOperationError(
                ErrorCode.SUBMISSION_UNKNOWN, "submit_exit_order timed out; look up by client_order_id",
                retryable=False,
            )
        existing_id = self._attached_by_client.get(request.client_order_id)
        if existing_id is not None:
            existing = self._payload(self._attached[existing_id])
            check_exit_matches(existing, request)
            return existing
        if self._client_id_in_use(request.client_order_id):
            raise RuntimeOperationError(
                ErrorCode.IDEMPOTENCY_CONFLICT, "client_order_id already used by a different order",
            )
        held = self._held_for_orders(request.symbol)
        available = self._position_quantity(request.symbol) - held
        if request.quantity > available:
            # Alpaca 40310000 (A4): shares held by a resting stop cannot be
            # sold by a second order.
            raise RuntimeOperationError(
                ErrorCode.BROKER_REJECTED,
                f"insufficient qty available for order (requested {request.quantity}, "
                f"available {max(available, 0)}); held_for_orders={held}",
                retryable=False,
            )
        now = self._tick()
        order = _AttachedOrder(
            broker_order_id=self._next_broker_id("exit"), client_order_id=request.client_order_id,
            parent_broker_order_id=None, order_class="SIMPLE", order_type=request.order_type,
            symbol=request.symbol, side="SELL", quantity=request.quantity,
            time_in_force=request.time_in_force, state="new", submitted_at=now, updated_at=now,
            submitted_session=self._session_index, limit_price=request.limit_price,
            stop_price=request.stop_price,
        )
        self._attached[order.broker_order_id] = order
        self._attached_by_client[order.client_order_id] = order.broker_order_id
        if fault == "timeout_after":
            raise RuntimeOperationError(
                ErrorCode.SUBMISSION_UNKNOWN, "submit_exit_order response lost; look up by client_order_id",
                retryable=False,
            )
        return self._payload(order)
