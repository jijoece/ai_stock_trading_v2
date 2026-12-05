"""paper-runtime.v3 attached orders in the Alpaca PAPER gateway, against a
fake alpaca-py `TradingClient` (docs/volatile-swing-plan.md Step 6B.1).

Never touches the network and uses no credentials: the gateway is built
without credentials, then its client is replaced by an in-memory fake.
These tests pin request construction (OTO, never bracket; one GTC time in
force; stop-only leg), nested leg-aware reads, idempotent replay, the
unknown-outcome/reject split, the paper-endpoint guard on every write, and
fail-closed translation of broker responses.
"""
from __future__ import annotations

import itertools
from datetime import datetime, timezone
from decimal import Decimal
from types import SimpleNamespace
from typing import Any

import pytest

pytest.importorskip("lumibot")
pytest.importorskip("alpaca")

from alpaca.trading.enums import OrderClass, OrderSide, OrderStatus, OrderType, TimeInForce
from alpaca.trading.models import Order
from alpaca.trading.requests import LimitOrderRequest, MarketOrderRequest, ReplaceOrderRequest, StopOrderRequest

from trading_paper_runtime.attached_orders import ExitOrderRequest, OtoOrderRequest, StopReplaceRequest
from trading_paper_runtime.configuration import ALPACA_PAPER_BASE_URL, RuntimeConfiguration
from trading_paper_runtime.errors import ErrorCode, RuntimeOperationError
from trading_paper_runtime.lumibot_gateway import (
    LumiBotAlpacaPaperGateway,
    _order_to_attached,
    build_exit_order_request,
    build_oto_order_request,
    build_stop_replace_request,
)

_T0 = datetime(2026, 12, 3, 15, 0, tzinfo=timezone.utc)


class _HttpError(Exception):
    def __init__(self, status_code: int | None, message: str = "broker error") -> None:
        super().__init__(message)
        self.status_code = status_code
        self.message = message


class _FakeTradingClient:
    """In-memory stand-in for alpaca-py's TradingClient (paper)."""

    def __init__(self, base_url: str = ALPACA_PAPER_BASE_URL) -> None:
        self._base_url = base_url
        self.orders: dict[str, SimpleNamespace] = {}
        self.calls: list[tuple] = []
        self.submit_error: Exception | None = None
        self.submit_applies_before_error = False
        self.cancel_error: Exception | None = None
        self.replace_error: Exception | None = None
        self._ids = itertools.count(1)

    # -- helpers -----------------------------------------------------------

    def _new(self, **fields) -> SimpleNamespace:
        order_id = f"00000000-0000-0000-0000-{next(self._ids):012d}"
        base: dict[str, Any] = dict(
            id=order_id, client_order_id=f"alpaca-{order_id[-4:]}", qty="10", filled_qty="0",
            filled_avg_price=None, order_class=OrderClass.SIMPLE, type=OrderType.LIMIT, side=OrderSide.BUY,
            time_in_force=TimeInForce.GTC, limit_price=None, stop_price=None, status=OrderStatus.NEW,
            submitted_at=_T0, updated_at=_T0, legs=None, replaces=None, replaced_by=None, symbol="AMD",
            parent=None,
        )
        base.update(fields)
        order = SimpleNamespace(**base)
        self.orders[order_id] = order
        return order

    def _view(self, order: SimpleNamespace, nested: bool) -> SimpleNamespace:
        data = dict(vars(order))
        data.pop("parent")
        leg_ids = data.pop("leg_ids", None)
        data["legs"] = [self._view(self.orders[i], False) for i in leg_ids] if (nested and leg_ids) else None
        return SimpleNamespace(**data)

    # -- TradingClient surface -----------------------------------------------

    def submit_order(self, order_data):
        self.calls.append(("submit_order", order_data))
        if self.submit_error is not None and not self.submit_applies_before_error:
            raise self.submit_error
        request = order_data
        common = dict(
            client_order_id=request.client_order_id, qty=str(int(request.qty)), symbol=request.symbol,
            side=request.side, time_in_force=request.time_in_force, type=request.type,
            order_class=request.order_class or OrderClass.SIMPLE,
            limit_price=getattr(request, "limit_price", None), stop_price=getattr(request, "stop_price", None),
        )
        order = self._new(**common)
        if request.order_class == OrderClass.OTO:
            leg = self._new(
                qty=common["qty"], symbol=request.symbol, side=OrderSide.SELL, type=OrderType.STOP,
                order_class=OrderClass.OTO, time_in_force=request.time_in_force,
                stop_price=str(request.stop_loss.stop_price), status=OrderStatus.HELD, parent=order.id,
            )
            order.leg_ids = [leg.id]
        if self.submit_error is not None:
            raise self.submit_error
        return self._view(order, nested=False)

    def get_order_by_client_id(self, client_id):
        self.calls.append(("get_order_by_client_id", client_id))
        for order in self.orders.values():
            if order.client_order_id == client_id:
                return self._view(order, nested=False)
        raise _HttpError(404, "order not found")

    def get_order_by_id(self, order_id, filter=None):
        self.calls.append(("get_order_by_id", order_id, getattr(filter, "nested", None)))
        if order_id not in self.orders:
            raise _HttpError(404, "order not found")
        return self._view(self.orders[order_id], nested=bool(getattr(filter, "nested", False)))

    def cancel_order_by_id(self, order_id):
        self.calls.append(("cancel_order_by_id", order_id))
        if self.cancel_error is not None:
            raise self.cancel_error
        order = self.orders[order_id]
        order.status = OrderStatus.CANCELED
        for leg_id in getattr(order, "leg_ids", ()):
            if self.orders[leg_id].status == OrderStatus.HELD:
                self.orders[leg_id].status = OrderStatus.CANCELED

    def replace_order_by_id(self, order_id, order_data: Any = None):
        self.calls.append(("replace_order_by_id", order_id, order_data))
        if self.replace_error is not None:
            raise self.replace_error
        old = self.orders[order_id]
        new = self._new(**{
            **{k: v for k, v in vars(old).items() if k not in ("id", "leg_ids")},
            "stop_price": str(order_data.stop_price), "client_order_id": order_data.client_order_id,
            "replaces": old.id,
        })
        old.status = OrderStatus.REPLACED
        old.replaced_by = new.id
        if old.parent is not None:
            self.orders[old.parent].leg_ids.append(new.id)
        return self._view(new, nested=False)

    def write_calls(self) -> list[str]:
        return [c[0] for c in self.calls if c[0] in ("submit_order", "cancel_order_by_id", "replace_order_by_id")]


def _gateway(api: _FakeTradingClient | None = None) -> tuple[LumiBotAlpacaPaperGateway, _FakeTradingClient]:
    config = RuntimeConfiguration(
        broker_provider="alpaca", alpaca_api_key=None, alpaca_api_secret=None, alpaca_is_paper_flag=True,
    )
    gateway = LumiBotAlpacaPaperGateway(config=config)
    api = api or _FakeTradingClient()
    gateway._api = api
    gateway._paper_verified = True
    return gateway, api


def _oto(**overrides) -> OtoOrderRequest:
    base: dict[str, Any] = dict(
        book_id="BASELINE", paper_order_intent_id="pb-1", client_order_id="epb-baseline-oto-1", symbol="AMD",
        quantity=10, limit_price="100.00", stop_price="91.50",
    )
    base.update(overrides)
    return OtoOrderRequest(**base)


def _exit(**overrides) -> ExitOrderRequest:
    base: dict[str, Any] = dict(
        book_id="BASELINE", paper_order_intent_id="pb-2", client_order_id="epb-baseline-exit-1", symbol="AMD",
        quantity=10, order_type="LIMIT", time_in_force="DAY", limit_price="104.00",
    )
    base.update(overrides)
    return ExitOrderRequest(**base)


# --- request construction --------------------------------------------------------


def test_oto_request_is_gtc_oto_with_stop_loss_only():
    request = build_oto_order_request(_oto())
    assert isinstance(request, LimitOrderRequest)
    assert request.order_class == OrderClass.OTO
    assert request.order_class != OrderClass.BRACKET
    assert request.time_in_force == TimeInForce.GTC
    assert request.side == OrderSide.BUY
    assert (request.qty, request.limit_price, request.symbol) == (10, 100.0, "AMD")
    assert request.stop_loss is not None and request.stop_loss.stop_price == 91.5
    assert request.stop_loss.limit_price is None  # stop-market leg
    assert request.take_profit is None
    assert request.client_order_id == "epb-baseline-oto-1"
    assert request.extended_hours is False


def test_oto_builder_refuses_anything_but_gtc_oto_buy():
    with pytest.raises(RuntimeOperationError):
        build_oto_order_request(_oto(time_in_force="DAY"))
    with pytest.raises(RuntimeOperationError):
        build_oto_order_request(_oto(order_class="BRACKET"))


def test_exit_requests_by_type():
    limit = build_exit_order_request(_exit())
    assert isinstance(limit, LimitOrderRequest)
    assert (limit.side, limit.time_in_force, limit.order_class, limit.limit_price) == (
        OrderSide.SELL, TimeInForce.DAY, OrderClass.SIMPLE, 104.0,
    )
    market = build_exit_order_request(_exit(order_type="MARKET", limit_price=None))
    assert isinstance(market, MarketOrderRequest) and market.time_in_force == TimeInForce.DAY
    stop = build_exit_order_request(_exit(order_type="STOP", limit_price=None, stop_price="91.50", time_in_force="GTC"))
    assert isinstance(stop, StopOrderRequest)
    assert (stop.stop_price, stop.time_in_force) == (91.5, TimeInForce.GTC)
    with pytest.raises(RuntimeOperationError):
        build_exit_order_request(_exit(side="BUY"))


def test_stop_replace_request_only_changes_stop_and_names_replacement():
    request = build_stop_replace_request(StopReplaceRequest(
        book_id="BASELINE", broker_order_id="b-1", stop_price="93.00", replacement_client_order_id="r-1",
    ))
    assert isinstance(request, ReplaceOrderRequest)
    assert (request.stop_price, request.client_order_id, request.qty, request.limit_price) == (93.0, "r-1", None, None)


# --- paper-only guard ----------------------------------------------------------------


def test_every_write_refuses_a_non_paper_endpoint():
    gateway, api = _gateway(_FakeTradingClient(base_url="https://api.alpaca.markets"))
    for call in (
        lambda: gateway.submit_oto_order(_oto()),
        lambda: gateway.submit_exit_order(_exit()),
        lambda: gateway.cancel_attached_order("b-1"),
        lambda: gateway.replace_stop_order(StopReplaceRequest("BASELINE", "b-1", "93.00", "r-1")),
    ):
        with pytest.raises(RuntimeOperationError) as exc:
            call()
        assert exc.value.code == ErrorCode.NOT_PAPER_MODE
    assert api.calls == []


def test_unverified_gateway_refuses_attached_operations():
    config = RuntimeConfiguration(
        broker_provider="alpaca", alpaca_api_key=None, alpaca_api_secret=None, alpaca_is_paper_flag=False,
    )
    gateway = LumiBotAlpacaPaperGateway(config=config)
    for call in (
        lambda: gateway.submit_oto_order(_oto()),
        lambda: gateway.get_order_tree(client_order_id="x"),
    ):
        with pytest.raises(RuntimeOperationError) as exc:
            call()
        assert exc.value.code == ErrorCode.NOT_PAPER_MODE


# --- submit OTO -------------------------------------------------------------------------


def test_submit_oto_submits_once_and_reads_back_nested():
    gateway, api = _gateway()
    order = gateway.submit_oto_order(_oto())
    assert [c[0] for c in api.calls] == ["get_order_by_client_id", "submit_order", "get_order_by_id"]
    assert api.calls[-1][2] is True  # nested read
    assert (order.order_class, order.order_type, order.time_in_force) == ("OTO", "LIMIT", "GTC")
    assert len(order.legs) == 1
    leg = order.legs[0]
    assert (leg.broker_state, leg.order_type, leg.side, leg.stop_price, leg.time_in_force) == (
        "held", "STOP", "SELL", "91.5", "GTC",
    )
    assert leg.parent_broker_order_id == order.broker_order_id


def test_submit_oto_replay_never_resubmits_and_detects_conflict():
    gateway, api = _gateway()
    first = gateway.submit_oto_order(_oto())
    assert gateway.submit_oto_order(_oto()) == first
    assert api.write_calls() == ["submit_order"]
    with pytest.raises(RuntimeOperationError) as exc:
        gateway.submit_oto_order(_oto(stop_price="92.00"))
    assert exc.value.code == ErrorCode.IDEMPOTENCY_CONFLICT
    assert api.write_calls() == ["submit_order"]


def test_submit_oto_lost_response_is_recovered_by_client_id_lookup():
    gateway, api = _gateway()
    api.submit_error = _HttpError(None, "read timed out")
    api.submit_applies_before_error = True
    order = gateway.submit_oto_order(_oto())
    assert order.client_order_id == "epb-baseline-oto-1"
    assert api.write_calls() == ["submit_order"]


def test_submit_oto_unknown_outcome_never_retries():
    gateway, api = _gateway()
    api.submit_error = _HttpError(503, "service unavailable")
    with pytest.raises(RuntimeOperationError) as exc:
        gateway.submit_oto_order(_oto())
    assert (exc.value.code, exc.value.retryable) == (ErrorCode.SUBMISSION_UNKNOWN, False)
    assert api.write_calls() == ["submit_order"]


@pytest.mark.parametrize("status", [403, 422])
def test_submit_oto_definitive_reject(status):
    gateway, api = _gateway()
    api.submit_error = _HttpError(status, "insufficient buying power")
    with pytest.raises(RuntimeOperationError) as exc:
        gateway.submit_oto_order(_oto())
    assert (exc.value.code, exc.value.retryable) == (ErrorCode.BROKER_REJECTED, False)
    assert "insufficient buying power" in exc.value.message


def test_lookup_failure_other_than_404_blocks_submission():
    gateway, api = _gateway()

    def broken(client_id):
        raise _HttpError(500, "boom")

    api.get_order_by_client_id = broken
    with pytest.raises(RuntimeOperationError) as exc:
        gateway.submit_oto_order(_oto())
    assert exc.value.code == ErrorCode.BROKER_ERROR
    assert api.write_calls() == []


# --- exit ----------------------------------------------------------------------------------


def test_exit_held_for_orders_reject_is_definitive():
    gateway, api = _gateway()
    api.submit_error = _HttpError(403, "insufficient qty available for order (requested: 10, available: 0)")
    with pytest.raises(RuntimeOperationError) as exc:
        gateway.submit_exit_order(_exit())
    assert exc.value.code == ErrorCode.BROKER_REJECTED
    assert "insufficient qty" in exc.value.message


def test_exit_submits_simple_sell_and_replays():
    gateway, api = _gateway()
    order = gateway.submit_exit_order(_exit(order_type="STOP", limit_price=None, stop_price="91.50", time_in_force="GTC"))
    assert (order.order_class, order.order_type, order.side, order.legs) == ("SIMPLE", "STOP", "SELL", ())
    assert gateway.submit_exit_order(
        _exit(order_type="STOP", limit_price=None, stop_price="91.50", time_in_force="GTC")
    ) == order
    assert api.write_calls() == ["submit_order"]


# --- reads, cancel, replace -------------------------------------------------------------------


def test_get_order_tree_reads_through_parent_and_handles_absence():
    gateway, api = _gateway()
    assert gateway.get_order_tree(client_order_id="missing") is None
    assert gateway.get_order_tree(broker_order_id="missing") is None
    order = gateway.submit_oto_order(_oto())
    tree = gateway.get_order_tree(client_order_id="epb-baseline-oto-1")
    assert tree == order
    with pytest.raises(RuntimeOperationError):
        gateway.get_order_tree()


def test_cancel_parent_cancels_held_leg_and_skips_terminal():
    gateway, api = _gateway()
    order = gateway.submit_oto_order(_oto())
    cancelled = gateway.cancel_attached_order(order.broker_order_id)
    assert cancelled.broker_state == "canceled"
    assert cancelled.legs[0].broker_state == "canceled"
    assert gateway.cancel_attached_order(order.broker_order_id).broker_state == "canceled"
    assert api.write_calls() == ["submit_order", "cancel_order_by_id"]
    with pytest.raises(RuntimeOperationError) as exc:
        gateway.cancel_attached_order("missing")
    assert exc.value.code == ErrorCode.UNKNOWN_ORDER


@pytest.mark.parametrize("status,code", [(422, ErrorCode.BROKER_REJECTED), (None, ErrorCode.BROKER_TIMEOUT)])
def test_cancel_errors(status, code):
    gateway, api = _gateway()
    order = gateway.submit_oto_order(_oto())
    api.cancel_error = _HttpError(status, "order is not cancelable")
    with pytest.raises(RuntimeOperationError) as exc:
        gateway.cancel_attached_order(order.broker_order_id)
    assert exc.value.code == code


def _filled_leg(api: _FakeTradingClient, gateway: LumiBotAlpacaPaperGateway) -> str:
    order = gateway.submit_oto_order(_oto())
    parent = api.orders[order.broker_order_id]
    parent.status, parent.filled_qty, parent.filled_avg_price = OrderStatus.FILLED, "10", "99.8"
    leg_id = parent.leg_ids[0]
    api.orders[leg_id].status = OrderStatus.NEW
    return leg_id


def test_replace_stop_creates_new_id_and_replays():
    gateway, api = _gateway()
    leg_id = _filled_leg(api, gateway)
    request = StopReplaceRequest("BASELINE", leg_id, "93.00", "epb-baseline-stop-r1")
    result = gateway.replace_stop_order(request)
    assert result.replacement.broker_order_id != leg_id
    assert (result.replaced.broker_state, result.replaced.replaced_by) == ("replaced", result.replacement.broker_order_id)
    assert result.replacement.replaces == leg_id
    assert Decimal(str(result.replacement.stop_price)) == Decimal("93")
    sent = [c for c in api.calls if c[0] == "replace_order_by_id"]
    assert len(sent) == 1 and sent[0][1] == leg_id
    assert gateway.replace_stop_order(request) == result
    assert len([c for c in api.calls if c[0] == "replace_order_by_id"]) == 1


def test_replace_refuses_loosening_without_calling_the_broker():
    gateway, api = _gateway()
    leg_id = _filled_leg(api, gateway)
    with pytest.raises(RuntimeOperationError) as exc:
        gateway.replace_stop_order(StopReplaceRequest("BASELINE", leg_id, "90.00", "r-1"))
    assert "loosen" in exc.value.message
    assert "replace_order_by_id" not in api.write_calls()


@pytest.mark.parametrize("status,code", [(422, ErrorCode.BROKER_REJECTED), (504, ErrorCode.SUBMISSION_UNKNOWN)])
def test_replace_errors(status, code):
    gateway, api = _gateway()
    leg_id = _filled_leg(api, gateway)
    api.replace_error = _HttpError(status, "nope")
    with pytest.raises(RuntimeOperationError) as exc:
        gateway.replace_stop_order(StopReplaceRequest("BASELINE", leg_id, "93.00", "r-1"))
    assert exc.value.code == code


# --- translation fails closed ------------------------------------------------------------------


def _alpaca_order(**overrides) -> Order:
    data = {
        "id": "61e69015-8549-4bfd-b9c3-01e75843f47d", "client_order_id": "epb-baseline-oto-1",
        "created_at": "2026-12-03T15:00:00Z", "updated_at": "2026-12-03T15:00:01Z",
        "submitted_at": "2026-12-03T15:00:00Z", "symbol": "AMD", "qty": "10", "filled_qty": "0",
        "order_class": "oto", "type": "limit", "side": "buy", "time_in_force": "gtc",
        "limit_price": "100", "stop_price": None, "status": "new", "extended_hours": False,
        "legs": [{
            "id": "61e69015-8549-4bfd-b9c3-01e75843f47e", "client_order_id": "leg-client",
            "created_at": "2026-12-03T15:00:00Z", "updated_at": "2026-12-03T15:00:00Z",
            "submitted_at": "2026-12-03T15:00:00Z", "symbol": "AMD", "qty": "10", "filled_qty": "0",
            "order_class": "oto", "type": "stop", "side": "sell", "time_in_force": "gtc",
            "limit_price": None, "stop_price": "91.5", "status": "held", "extended_hours": False,
        }],
    }
    data.update(overrides)
    return Order(**data)


def test_real_alpaca_order_model_translates_with_legs():
    payload = _order_to_attached(_alpaca_order())
    assert (payload.order_class, payload.order_type, payload.side, payload.time_in_force) == ("OTO", "LIMIT", "BUY", "GTC")
    assert payload.broker_state == "new"
    assert payload.legs[0].broker_state == "held"
    assert payload.legs[0].parent_broker_order_id == payload.broker_order_id


@pytest.mark.parametrize(
    "overrides",
    [
        {"order_class": "bracket"},
        {"order_class": "oco"},
        {"type": "trailing_stop", "trail_percent": "5"},
        {"type": "stop_limit", "stop_price": "99"},
    ],
)
def test_translation_fails_closed_on_unsupported_orders(overrides):
    with pytest.raises(RuntimeOperationError):
        _order_to_attached(_alpaca_order(**overrides))


def test_translation_fails_closed_on_unknown_state_and_missing_fields():
    order = SimpleNamespace(**{**vars(_FakeTradingClient()._new()), "status": "mystery"})
    with pytest.raises(RuntimeOperationError):
        _order_to_attached(order)
    order = SimpleNamespace(**{**vars(_FakeTradingClient()._new()), "time_in_force": None, "limit_price": "1"})
    with pytest.raises(RuntimeOperationError):
        _order_to_attached(order)
    order = SimpleNamespace(**{**vars(_FakeTradingClient()._new()), "filled_qty": None, "limit_price": "1"})
    with pytest.raises(RuntimeOperationError):
        _order_to_attached(order)


def test_no_bracket_anywhere_in_the_gateway_source():
    import inspect

    from trading_paper_runtime import lumibot_gateway

    source = inspect.getsource(lumibot_gateway)
    assert "OrderClass.BRACKET" not in source
    assert "TakeProfitRequest" not in source
    assert "api.alpaca.markets" not in source.replace("paper-api.alpaca.markets", "")
