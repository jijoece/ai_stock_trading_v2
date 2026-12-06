"""paper-runtime.v3 attached-order operations against the deterministic fake
(docs/volatile-swing-plan.md Step 6B.1; docs/alpaca-capability/README.md).

Covers protocol versioning (v2 unchanged, v3 additive, unknown operations
fail closed), every attached operation through the dispatcher, and the
fake's broker model: held -> new legs at the parent fill, partial fills,
held_for_orders (A4), replace-as-new-id, cancel cascade, GTC persistence
across session closes, delayed/duplicated events, timeouts and rejects.
No network, no credentials.
"""
from __future__ import annotations

import io
import json
from datetime import datetime, timedelta, timezone
from typing import Any

import pytest

from trading_paper_runtime import LEGACY_PROTOCOL_VERSION, PROTOCOL_VERSION
from trading_paper_runtime.attached_orders import (
    ALPACA_ORDER_STATES,
    AttachedOrderPayload,
    ExitOrderRequest,
)
from trading_paper_runtime.configuration import RuntimeConfiguration
from trading_paper_runtime.deterministic_gateway import DeterministicBrokerGateway
from trading_paper_runtime.dispatcher import Dispatcher
from trading_paper_runtime.errors import ErrorCode, RuntimeOperationError
from trading_paper_runtime.lumibot_gateway import _ALPACA_STATUS_MAP
from trading_paper_runtime.main import run
from trading_paper_runtime.protocol import (
    ATTACHED_ORDER_OPERATIONS,
    V2_OPERATIONS,
    RequestEnvelope,
    build_error_response,
    parse_request_line,
    salvage_protocol_version,
)

CONFIG = RuntimeConfiguration(
    broker_provider="alpaca", alpaca_api_key=None, alpaca_api_secret=None, alpaca_is_paper_flag=False,
)


def _expiry() -> str:
    return (datetime.now(timezone.utc) + timedelta(minutes=5)).isoformat()


def _request(operation: str, payload: dict, version: str = PROTOCOL_VERSION) -> RequestEnvelope:
    return RequestEnvelope(
        protocol_version=version, request_id="req-1", operation=operation,
        sent_at=datetime.now(timezone.utc).isoformat(), payload=payload,
    )


class _Desk:
    """A dispatcher over a fresh fake, with request builders."""

    def __init__(self, **gateway_kwargs) -> None:
        self.gateway = DeterministicBrokerGateway(**gateway_kwargs)
        self.dispatcher = Dispatcher(gateway=self.gateway, config=CONFIG)
        self.fingerprint = self.gateway.account_fingerprint()

    def call(self, operation: str, payload: dict) -> dict[str, Any]:
        return self.dispatcher.handle(_request(operation, payload))

    def oto_payload(self, **overrides) -> dict:
        base = {
            "book_id": "BASELINE", "paper_order_intent_id": "pb-intent-1",
            "client_order_id": "epb-baseline-oto-1", "symbol": "AMD", "side": "BUY", "quantity": 10,
            "order_class": "OTO", "limit_price": "100.00", "stop_price": "91.50", "time_in_force": "GTC",
            "asset_type": "equity", "extended_hours": False, "payload_hash": "a" * 64,
            "account_fingerprint": self.fingerprint, "expires_at": _expiry(),
        }
        base.update(overrides)
        return base

    def exit_payload(self, **overrides) -> dict:
        base = {
            "book_id": "BASELINE", "paper_order_intent_id": "pb-intent-2",
            "client_order_id": "epb-baseline-exit-1", "symbol": "AMD", "side": "SELL", "quantity": 10,
            "order_type": "LIMIT", "limit_price": "104.00", "stop_price": None, "time_in_force": "DAY",
            "asset_type": "equity", "extended_hours": False, "payload_hash": "b" * 64,
            "account_fingerprint": self.fingerprint, "expires_at": _expiry(),
        }
        base.update(overrides)
        return base

    def submit_oto(self, **overrides) -> dict[str, Any]:
        return self.call("SUBMIT_OTO_ORDER", self.oto_payload(**overrides))["order"]

    def tree(self, **lookup) -> dict:
        return self.call("GET_ORDER_WITH_LEGS", {"book_id": "BASELINE", **lookup})

    def cancel(self, broker_order_id: str) -> dict:
        return self.call("CANCEL_ATTACHED_ORDER", {
            "book_id": "BASELINE", "account_fingerprint": self.fingerprint, "broker_order_id": broker_order_id,
        })["order"]

    def replace(self, broker_order_id: str, stop_price: str, client_id: str = "epb-baseline-stop-r1") -> dict:
        return self.call("REPLACE_STOP_ORDER", {
            "book_id": "BASELINE", "account_fingerprint": self.fingerprint, "broker_order_id": broker_order_id,
            "stop_price": stop_price, "replacement_client_order_id": client_id,
        })

    def filled_entry(self, quantity: int = 10) -> tuple[dict, dict]:
        """Submit an OTO and fill the parent completely; return (parent, leg)."""
        order = self.submit_oto(quantity=quantity)
        self.gateway.fill_attached(order["broker_order_id"], quantity=quantity, price="99.80")
        parent = self.tree(broker_order_id=order["broker_order_id"])["order"]
        return parent, parent["legs"][0]


def _code(excinfo) -> str:
    return excinfo.value.code


# --- protocol versioning -----------------------------------------------------


def test_v3_is_current_and_v2_still_supported():
    assert PROTOCOL_VERSION == "paper-runtime.v3"
    assert LEGACY_PROTOCOL_VERSION == "paper-runtime.v2"
    assert set(ATTACHED_ORDER_OPERATIONS).isdisjoint(V2_OPERATIONS)
    assert not any("BRACKET" in op.upper() for op in ATTACHED_ORDER_OPERATIONS)


def _line(operation: str, version: str, payload: dict | None = None) -> str:
    return json.dumps({
        "protocol_version": version, "request_id": "r", "operation": operation,
        "sent_at": "2026-12-03T15:00:00Z", "payload": payload or {},
    })


def test_v2_request_cannot_reach_v3_operations():
    for operation in ATTACHED_ORDER_OPERATIONS:
        with pytest.raises(RuntimeOperationError) as exc:
            parse_request_line(_line(operation, LEGACY_PROTOCOL_VERSION))
        assert _code(exc) == ErrorCode.UNKNOWN_OPERATION
        assert parse_request_line(_line(operation, PROTOCOL_VERSION)).operation == operation


def test_unknown_operation_and_version_still_fail_closed():
    with pytest.raises(RuntimeOperationError) as exc:
        parse_request_line(_line("SUBMIT_BRACKET_ORDER", PROTOCOL_VERSION))
    assert _code(exc) == ErrorCode.UNKNOWN_OPERATION
    with pytest.raises(RuntimeOperationError) as exc:
        parse_request_line(_line("health", "paper-runtime.v4"))
    assert _code(exc) == ErrorCode.UNKNOWN_PROTOCOL_VERSION


def test_in_process_v2_envelope_cannot_reach_v3_handler():
    desk = _Desk()
    with pytest.raises(RuntimeOperationError) as exc:
        desk.dispatcher.handle(_request("SUBMIT_OTO_ORDER", desk.oto_payload(), version=LEGACY_PROTOCOL_VERSION))
    assert _code(exc) == ErrorCode.UNKNOWN_OPERATION
    assert desk.gateway.attached_calls == []


def test_error_responses_echo_supported_request_version():
    assert salvage_protocol_version(_line("health", LEGACY_PROTOCOL_VERSION)) == LEGACY_PROTOCOL_VERSION
    assert salvage_protocol_version(_line("health", "paper-runtime.v9")) == PROTOCOL_VERSION
    assert salvage_protocol_version("{not json") == PROTOCOL_VERSION
    error = RuntimeOperationError(ErrorCode.INTERNAL_ERROR, "x")
    response = build_error_response("r", "op", runtime_version="t", error=error, protocol_version="bogus")
    assert response.protocol_version == PROTOCOL_VERSION


def test_v2_health_and_capabilities_shapes_are_unchanged():
    desk = _Desk()
    health = desk.dispatcher.handle(_request("health", {}, version=LEGACY_PROTOCOL_VERSION))
    assert health["protocol_version"] == LEGACY_PROTOCOL_VERSION
    assert "supported_protocol_versions" not in health
    capabilities = desk.dispatcher.handle(_request("capabilities", {}, version=LEGACY_PROTOCOL_VERSION))
    assert capabilities["supported_operations"] == list(V2_OPERATIONS)
    assert capabilities["supported_order_types"] == ["LIMIT"]
    assert "attached_orders" not in capabilities


def test_v3_health_and_capabilities_advertise_attached_orders():
    desk = _Desk()
    health = desk.call("health", {})
    assert health["protocol_version"] == PROTOCOL_VERSION
    assert health["supported_protocol_versions"] == [LEGACY_PROTOCOL_VERSION, PROTOCOL_VERSION]
    capabilities = desk.call("capabilities", {})
    assert set(ATTACHED_ORDER_OPERATIONS) <= set(capabilities["supported_operations"])
    attached = capabilities["attached_orders"]
    assert attached["bracket"] is False
    assert attached["order_classes"] == ["OTO"]
    assert attached["entry"]["time_in_force"] == ["GTC"]
    assert capabilities["real_money"] is False


class _LegacyOnlyGateway:
    """A paper-verified gateway with no attached-order methods."""

    def __init__(self) -> None:
        self._inner = DeterministicBrokerGateway()

    def is_paper_mode_verified(self) -> bool:
        return True

    def account_fingerprint(self) -> str:
        return self._inner.account_fingerprint()


def test_gateway_without_attached_support_fails_closed():
    dispatcher = Dispatcher(gateway=_LegacyOnlyGateway(), config=CONFIG)  # type: ignore[arg-type]
    capabilities = dispatcher.handle(_request("capabilities", {}))
    assert "attached_orders" not in capabilities
    assert not set(ATTACHED_ORDER_OPERATIONS) & set(capabilities["supported_operations"])
    with pytest.raises(RuntimeOperationError) as exc:
        dispatcher.handle(_request("GET_ORDER_WITH_LEGS", {"book_id": "BASELINE", "client_order_id": "x"}))
    assert _code(exc) == ErrorCode.UNKNOWN_OPERATION


def test_stdio_v2_client_gets_v2_lines_and_v3_client_can_submit_oto():
    desk = _Desk()
    lines = [
        _line("health", LEGACY_PROTOCOL_VERSION),
        _line("SUBMIT_OTO_ORDER", LEGACY_PROTOCOL_VERSION, desk.oto_payload()),
        _line("SUBMIT_OTO_ORDER", PROTOCOL_VERSION, desk.oto_payload()),
    ]
    stdout = io.StringIO()
    run(stdin=io.StringIO("\n".join(lines) + "\n"), stdout=stdout, gateway_factory=lambda config: desk.gateway)
    responses = [json.loads(line) for line in stdout.getvalue().splitlines() if line.strip()]
    assert [r["protocol_version"] for r in responses] == [
        LEGACY_PROTOCOL_VERSION, LEGACY_PROTOCOL_VERSION, PROTOCOL_VERSION,
    ]
    assert responses[0]["success"] is True
    assert responses[1]["success"] is False and responses[1]["error"]["code"] == ErrorCode.UNKNOWN_OPERATION
    assert responses[2]["success"] is True
    assert responses[2]["payload"]["order"]["legs"][0]["broker_state"] == "held"


def test_broker_state_vocabulary_matches_status_map():
    assert set(ALPACA_ORDER_STATES) == set(_ALPACA_STATUS_MAP)


# --- SUBMIT_OTO_ORDER --------------------------------------------------------


def test_submit_oto_creates_gtc_parent_with_held_gtc_stop_leg():
    desk = _Desk()
    response = desk.call("SUBMIT_OTO_ORDER", desk.oto_payload())
    assert response["environment"] == "paper"
    assert response["account_fingerprint"] == desk.fingerprint
    order = response["order"]
    assert (order["order_class"], order["order_type"], order["side"], order["time_in_force"]) == (
        "OTO", "LIMIT", "BUY", "GTC",
    )
    assert order["broker_state"] == "new"
    assert len(order["legs"]) == 1
    leg = order["legs"][0]
    assert (leg["order_type"], leg["side"], leg["time_in_force"], leg["stop_price"]) == ("STOP", "SELL", "GTC", "91.50")
    assert leg["broker_state"] == "held"
    assert leg["quantity"] == 10
    assert leg["parent_broker_order_id"] == order["broker_order_id"]


@pytest.mark.parametrize(
    "overrides",
    [
        {"order_class": "BRACKET"},
        {"time_in_force": "DAY"},
        {"side": "SELL"},
        {"stop_price": "100.00"},
        {"stop_price": "101.00"},
        {"limit_price": "100.001"},
        {"stop_price": "-1"},
        {"limit_price": "NaN"},
        {"quantity": 0},
        {"quantity": 1.5},
        {"quantity": True},
        {"symbol": "amd"},
        {"book_id": "OTHER"},
        {"extended_hours": True},
        {"asset_type": "option"},
        {"expires_at": "2020-01-01T00:00:00+00:00"},
    ],
)
def test_submit_oto_refuses_invalid_requests(overrides):
    desk = _Desk()
    with pytest.raises(RuntimeOperationError) as exc:
        desk.call("SUBMIT_OTO_ORDER", desk.oto_payload(**overrides))
    assert _code(exc) in (ErrorCode.VALIDATION_FAILED, ErrorCode.MALFORMED_PAYLOAD)
    assert desk.gateway.attached_calls == []


def test_submit_oto_refuses_extra_or_missing_fields_and_wrong_account():
    desk = _Desk()
    payload = desk.oto_payload(take_profit_limit_price="120.00")
    with pytest.raises(RuntimeOperationError) as exc:
        desk.call("SUBMIT_OTO_ORDER", payload)
    assert _code(exc) == ErrorCode.MALFORMED_PAYLOAD
    payload = desk.oto_payload()
    del payload["stop_price"]
    with pytest.raises(RuntimeOperationError):
        desk.call("SUBMIT_OTO_ORDER", payload)
    with pytest.raises(RuntimeOperationError) as exc:
        desk.call("SUBMIT_OTO_ORDER", desk.oto_payload(account_fingerprint="acct_other"))
    assert "fingerprint" in exc.value.message
    assert desk.gateway.attached_calls == []


def test_submit_oto_is_idempotent_and_refuses_client_id_reuse():
    desk = _Desk()
    first = desk.submit_oto()
    again = desk.submit_oto()
    assert again == first
    assert len([o for o in desk.gateway._attached.values() if o.parent_broker_order_id is None]) == 1
    with pytest.raises(RuntimeOperationError) as exc:
        desk.submit_oto(stop_price="92.00")
    assert _code(exc) == ErrorCode.IDEMPOTENCY_CONFLICT


def test_sub_dollar_prices_allow_four_decimals():
    desk = _Desk()
    order = desk.submit_oto(symbol="SNDL", limit_price="0.8125", stop_price="0.7001")
    assert order["limit_price"] == "0.8125"


def test_dispatcher_refuses_oto_readback_without_a_stop_leg():
    class _NoLegGateway(DeterministicBrokerGateway):
        def submit_oto_order(self, request):
            tree = super().submit_oto_order(request)
            return AttachedOrderPayload(**{**{k: getattr(tree, k) for k in tree.__dataclass_fields__}, "legs": ()})

    gateway = _NoLegGateway()
    dispatcher = Dispatcher(gateway=gateway, config=CONFIG)
    desk = _Desk()
    payload = desk.oto_payload(account_fingerprint=gateway.account_fingerprint())
    with pytest.raises(RuntimeOperationError) as exc:
        dispatcher.handle(_request("SUBMIT_OTO_ORDER", payload))
    assert _code(exc) == ErrorCode.SUBMISSION_UNKNOWN


def test_attached_operations_require_verified_paper_gateway():
    class _Unverified(DeterministicBrokerGateway):
        def is_paper_mode_verified(self) -> bool:
            return False

    gateway = _Unverified()
    dispatcher = Dispatcher(gateway=gateway, config=CONFIG)
    desk = _Desk()
    for operation, payload in (
        ("SUBMIT_OTO_ORDER", desk.oto_payload()),
        ("GET_ORDER_WITH_LEGS", {"book_id": "BASELINE", "client_order_id": "x"}),
        ("SUBMIT_EXIT_ORDER", desk.exit_payload()),
    ):
        with pytest.raises(RuntimeOperationError) as exc:
            dispatcher.handle(_request(operation, payload))
        assert _code(exc) == ErrorCode.NOT_PAPER_MODE
    assert gateway.attached_calls == []


# --- fills, legs and GET_ORDER_WITH_LEGS ----------------------------------------


def test_full_parent_fill_activates_the_stop_leg():
    desk = _Desk()
    parent, leg = desk.filled_entry()
    assert parent["broker_state"] == "filled"
    assert parent["filled_quantity"] == 10
    assert leg["broker_state"] == "new"
    assert leg["status"] == "ACCEPTED"
    assert leg["quantity"] == 10


def test_partial_fill_cover_filled_sizes_the_stop_to_the_filled_quantity():
    desk = _Desk()
    order = desk.submit_oto()
    desk.gateway.fill_attached(order["broker_order_id"], quantity=4, price="99.90")
    tree = desk.tree(broker_order_id=order["broker_order_id"])["order"]
    assert tree["broker_state"] == "partially_filled"
    assert (tree["legs"][0]["broker_state"], tree["legs"][0]["quantity"]) == ("new", 4)
    desk.gateway.fill_attached(order["broker_order_id"], quantity=6, price="100.00")
    tree = desk.tree(broker_order_id=order["broker_order_id"])["order"]
    assert tree["filled_quantity"] == 10
    assert tree["average_fill_price"] == "99.96"
    assert (tree["legs"][0]["broker_state"], tree["legs"][0]["quantity"]) == ("new", 10)


def test_partial_fill_held_until_complete_leaves_the_position_uncovered():
    desk = _Desk(partial_fill_leg_policy="HELD_UNTIL_COMPLETE")
    order = desk.submit_oto()
    desk.gateway.fill_attached(order["broker_order_id"], quantity=4, price="99.90")
    leg = desk.tree(broker_order_id=order["broker_order_id"])["order"]["legs"][0]
    assert leg["broker_state"] == "held"  # filled shares are not protected yet
    desk.gateway.fill_attached(order["broker_order_id"], quantity=6, price="99.90")
    leg = desk.tree(broker_order_id=order["broker_order_id"])["order"]["legs"][0]
    assert (leg["broker_state"], leg["quantity"]) == ("new", 10)


def test_held_leg_is_not_listed_as_an_open_order_but_a_working_leg_is():
    desk = _Desk()
    order = desk.submit_oto()
    open_ids = {o.broker_order_id for o in desk.gateway.list_open_orders()}
    parent_id: str = order["broker_order_id"]
    leg_id = order["legs"][0]["broker_order_id"]
    assert parent_id in open_ids and leg_id not in open_ids
    desk.gateway.fill_attached(parent_id, quantity=10, price="99.80")
    assert leg_id in {o.broker_order_id for o in desk.gateway.list_open_orders()}


def test_get_order_with_legs_lookups():
    desk = _Desk()
    order = desk.submit_oto()
    by_client = desk.tree(client_order_id="epb-baseline-oto-1")
    assert by_client["found"] is True
    assert by_client["order"] == desk.tree(broker_order_id=order["broker_order_id"])["order"]
    leg = desk.tree(broker_order_id=order["legs"][0]["broker_order_id"])["order"]
    assert leg["parent_broker_order_id"] == order["broker_order_id"]
    missing = desk.tree(client_order_id="nope")
    assert (missing["found"], missing["order"]) == (False, None)
    for bad in ({}, {"client_order_id": "a", "broker_order_id": "b"}, {"symbol": "AMD"}):
        with pytest.raises(RuntimeOperationError) as exc:
            desk.call("GET_ORDER_WITH_LEGS", {"book_id": "BASELINE", **bad})
        assert _code(exc) == ErrorCode.MALFORMED_PAYLOAD


def test_triggered_stop_sells_the_position():
    desk = _Desk()
    _, leg = desk.filled_entry()
    desk.gateway.trigger_stop(leg["broker_order_id"], price="91.40")
    leg_after = desk.tree(broker_order_id=leg["broker_order_id"])["order"]
    assert (leg_after["broker_state"], leg_after["filled_quantity"]) == ("filled", 10)
    assert desk.gateway._position_quantity("AMD") == 0


def test_fill_cannot_sell_shares_not_held():
    desk = _Desk()
    order = desk.submit_oto()
    leg_id = order["legs"][0]["broker_order_id"]
    with pytest.raises(RuntimeOperationError):
        desk.gateway.trigger_stop(leg_id, price="90.00")  # still held: cannot fill


# --- held_for_orders (A4) and SUBMIT_EXIT_ORDER --------------------------------


def test_resting_stop_holds_shares_so_a_competing_sell_is_refused():
    desk = _Desk()
    desk.filled_entry()
    with pytest.raises(RuntimeOperationError) as exc:
        desk.call("SUBMIT_EXIT_ORDER", desk.exit_payload())
    assert _code(exc) == ErrorCode.VALIDATION_FAILED
    # The broker itself refuses it too (Alpaca 40310000), independent of
    # the dispatcher's pre-check.
    request = ExitOrderRequest(
        book_id="BASELINE", paper_order_intent_id="i", client_order_id="direct-exit", symbol="AMD",
        quantity=10, order_type="LIMIT", time_in_force="DAY", limit_price="104.00",
    )
    with pytest.raises(RuntimeOperationError) as exc:
        desk.gateway.submit_exit_order(request)
    assert _code(exc) == ErrorCode.BROKER_REJECTED
    assert "held_for_orders=10" in exc.value.message


def test_exit_after_cancelling_the_stop_is_accepted_and_idempotent():
    desk = _Desk()
    _, leg = desk.filled_entry()
    cancelled = desk.cancel(leg["broker_order_id"])
    assert cancelled["broker_state"] == "canceled"
    exit_order = desk.call("SUBMIT_EXIT_ORDER", desk.exit_payload())["order"]
    assert (exit_order["order_class"], exit_order["side"], exit_order["order_type"]) == ("SIMPLE", "SELL", "LIMIT")
    assert desk.call("SUBMIT_EXIT_ORDER", desk.exit_payload())["order"] == exit_order
    with pytest.raises(RuntimeOperationError) as exc:
        desk.call("SUBMIT_EXIT_ORDER", desk.exit_payload(limit_price="103.00"))
    assert _code(exc) == ErrorCode.IDEMPOTENCY_CONFLICT


def test_exit_market_and_gtc_stop_variants():
    desk = _Desk()
    _, leg = desk.filled_entry()
    desk.cancel(leg["broker_order_id"])
    stop = desk.call("SUBMIT_EXIT_ORDER", desk.exit_payload(
        client_order_id="epb-baseline-restop-1", order_type="STOP", limit_price=None, stop_price="91.50",
        time_in_force="GTC",
    ))["order"]
    assert (stop["order_type"], stop["time_in_force"], stop["stop_price"]) == ("STOP", "GTC", "91.50")
    desk.cancel(stop["broker_order_id"])
    market = desk.call("SUBMIT_EXIT_ORDER", desk.exit_payload(
        client_order_id="epb-baseline-mkt-1", order_type="MARKET", limit_price=None,
    ))["order"]
    assert (market["order_type"], market["limit_price"]) == ("MARKET", None)


@pytest.mark.parametrize(
    "overrides",
    [
        {"side": "BUY"},
        {"order_type": "MARKET", "limit_price": None, "time_in_force": "GTC"},
        {"order_type": "STOP", "limit_price": None, "stop_price": "90.00", "time_in_force": "DAY"},
        {"order_type": "STOP", "stop_price": "90.00", "time_in_force": "GTC"},
        {"order_type": "LIMIT", "stop_price": "90.00"},
        {"order_type": "STOP_LIMIT"},
        {"order_type": "MARKET", "limit_price": "100.00"},
        {"quantity": 11},
        {"symbol": "NVDA"},
    ],
)
def test_exit_refuses_invalid_or_uncovered_requests(overrides):
    desk = _Desk()
    _, leg = desk.filled_entry()
    desk.cancel(leg["broker_order_id"])
    with pytest.raises(RuntimeOperationError) as exc:
        desk.call("SUBMIT_EXIT_ORDER", desk.exit_payload(**overrides))
    assert _code(exc) in (ErrorCode.VALIDATION_FAILED, ErrorCode.MALFORMED_PAYLOAD)
    assert not [call for call in desk.gateway.attached_calls if call[0] == "submit_exit"]


# --- CANCEL_ATTACHED_ORDER -------------------------------------------------------


def test_cancelling_an_unfilled_parent_cancels_its_held_leg():
    desk = _Desk()
    order = desk.submit_oto()
    parent = desk.cancel(order["broker_order_id"])
    assert parent["broker_state"] == "canceled"
    assert parent["legs"][0]["broker_state"] == "canceled"


def test_cancelling_a_partially_filled_parent_keeps_the_active_stop():
    desk = _Desk()
    order = desk.submit_oto()
    desk.gateway.fill_attached(order["broker_order_id"], quantity=4, price="99.90")
    parent = desk.cancel(order["broker_order_id"])
    assert parent["broker_state"] == "canceled"
    assert (parent["legs"][0]["broker_state"], parent["legs"][0]["quantity"]) == ("new", 4)


def test_cancel_terminal_is_a_no_op_and_unknown_or_replaced_fail():
    desk = _Desk()
    _, leg = desk.filled_entry()
    parent_id = leg["parent_broker_order_id"]
    assert desk.cancel(parent_id)["broker_state"] == "filled"
    with pytest.raises(RuntimeOperationError) as exc:
        desk.cancel("det-missing")
    assert _code(exc) == ErrorCode.UNKNOWN_ORDER
    desk.replace(leg["broker_order_id"], "93.00")
    with pytest.raises(RuntimeOperationError) as exc:
        desk.cancel(leg["broker_order_id"])
    assert "replaced_by" in exc.value.message


def test_pending_cancel_settles_with_cascade():
    desk = _Desk(cancel_settles_immediately=False)
    order = desk.submit_oto()
    parent = desk.cancel(order["broker_order_id"])
    assert parent["broker_state"] == "pending_cancel"
    assert parent["legs"][0]["broker_state"] == "held"
    assert desk.cancel(order["broker_order_id"])["broker_state"] == "pending_cancel"
    settled = desk.gateway.settle_pending_cancel(order["broker_order_id"]).to_dict()
    assert settled["broker_state"] == "canceled"
    assert settled["legs"][0]["broker_state"] == "canceled"


# --- REPLACE_STOP_ORDER ------------------------------------------------------------


def test_replacing_a_stop_leg_creates_a_new_order_id():
    desk = _Desk()
    _, leg = desk.filled_entry()
    result = desk.replace(leg["broker_order_id"], "93.00")
    old, new = result["replaced"], result["order"]
    assert new["broker_order_id"] != leg["broker_order_id"]
    assert (old["broker_state"], old["replaced_by"]) == ("replaced", new["broker_order_id"])
    assert (new["replaces"], new["stop_price"], new["broker_state"]) == (leg["broker_order_id"], "93.00", "new")
    assert (new["time_in_force"], new["quantity"], new["client_order_id"]) == ("GTC", 10, "epb-baseline-stop-r1")
    parent = desk.tree(broker_order_id=leg["parent_broker_order_id"])["order"]
    assert [l["broker_state"] for l in parent["legs"]] == ["replaced", "new"]
    # Only the replacement holds shares.
    assert desk.gateway._held_for_orders("AMD") == 10
    # A replay of the same replacement returns it without a second order.
    assert desk.replace(leg["broker_order_id"], "93.00") == result
    assert len(parent["legs"]) == 2


def test_replacing_a_held_leg_keeps_it_held():
    desk = _Desk()
    order = desk.submit_oto()
    new = desk.replace(order["legs"][0]["broker_order_id"], "92.00")["order"]
    assert new["broker_state"] == "held"
    tree = desk.gateway.get_order_tree(broker_order_id=order["broker_order_id"])
    assert tree is not None and tree.legs[1].broker_state == "held"


def test_replace_never_loosens_and_never_reuses_ids():
    desk = _Desk()
    _, leg = desk.filled_entry()
    with pytest.raises(RuntimeOperationError) as exc:
        desk.replace(leg["broker_order_id"], "90.00")
    assert "loosen" in exc.value.message
    result = desk.replace(leg["broker_order_id"], "93.00")
    with pytest.raises(RuntimeOperationError) as exc:
        desk.replace(leg["broker_order_id"], "94.00", client_id="epb-baseline-stop-r2")
    assert "already replaced" in exc.value.message
    with pytest.raises(RuntimeOperationError) as exc:
        desk.replace(result["order"]["broker_order_id"], "94.00", client_id="epb-baseline-stop-r1")
    assert _code(exc) == ErrorCode.IDEMPOTENCY_CONFLICT
    with pytest.raises(RuntimeOperationError) as exc:
        desk.replace(leg["parent_broker_order_id"], "95.00", client_id="epb-baseline-stop-r3")
    assert "stop-market SELL" in exc.value.message


# --- GTC persistence across session closes ---------------------------------------------


def test_gtc_parent_and_leg_survive_session_closes_but_day_exit_expires():
    desk = _Desk()
    resting = desk.submit_oto(client_order_id="epb-baseline-oto-rest", symbol="TSLA")
    _, leg = desk.filled_entry()
    for _ in range(5):
        desk.gateway.close_session()
    assert desk.tree(broker_order_id=resting["broker_order_id"])["order"]["broker_state"] == "new"
    assert desk.tree(broker_order_id=leg["broker_order_id"])["order"]["broker_state"] == "new"
    desk.cancel(leg["broker_order_id"])
    day_exit = desk.call("SUBMIT_EXIT_ORDER", desk.exit_payload())["order"]
    desk.gateway.close_session()
    assert desk.tree(broker_order_id=day_exit["broker_order_id"])["order"]["broker_state"] == "expired"


def test_gtc_age_limit_expires_parent_and_cancels_held_leg():
    desk = _Desk(gtc_age_limit_sessions=3)
    order = desk.submit_oto()
    for _ in range(3):
        desk.gateway.close_session()
    tree = desk.tree(broker_order_id=order["broker_order_id"])["order"]
    assert tree["broker_state"] == "expired"
    assert tree["legs"][0]["broker_state"] == "canceled"


# --- delayed / duplicated events ----------------------------------------------------------


def test_delayed_visibility_returns_stale_view_then_truth():
    desk = _Desk()
    order = desk.submit_oto()
    desk.gateway.delay_visibility(order["broker_order_id"], reads=2)
    desk.gateway.fill_attached(order["broker_order_id"], quantity=10, price="99.80")
    stale = [desk.tree(broker_order_id=order["broker_order_id"])["order"]["broker_state"] for _ in range(2)]
    assert stale == ["new", "new"]
    fresh = desk.tree(broker_order_id=order["broker_order_id"])["order"]
    assert fresh["broker_state"] == "filled"
    assert fresh["legs"][0]["broker_state"] == "new"


def test_duplicated_fill_event_is_applied_once():
    desk = _Desk()
    order = desk.submit_oto()
    for _ in range(2):
        desk.gateway.fill_attached(order["broker_order_id"], quantity=5, price="99.90", event_id="evt-1")
    tree = desk.tree(broker_order_id=order["broker_order_id"])["order"]
    assert tree["filled_quantity"] == 5
    assert desk.gateway._position_quantity("AMD") == 5
    assert len(desk.gateway.list_order_fills("epb-baseline-oto-1")) == 1


# --- timeouts and rejects --------------------------------------------------------------------


def test_submit_oto_timeout_before_leaves_nothing_at_the_broker():
    desk = _Desk()
    desk.gateway.inject_fault("submit_oto", "timeout_before")
    with pytest.raises(RuntimeOperationError) as exc:
        desk.submit_oto()
    assert (_code(exc), exc.value.retryable) == (ErrorCode.SUBMISSION_UNKNOWN, False)
    assert desk.tree(client_order_id="epb-baseline-oto-1")["found"] is False


def test_submit_oto_timeout_after_is_recovered_by_lookup_without_duplicate():
    desk = _Desk()
    desk.gateway.inject_fault("submit_oto", "timeout_after")
    with pytest.raises(RuntimeOperationError) as exc:
        desk.submit_oto()
    assert _code(exc) == ErrorCode.SUBMISSION_UNKNOWN
    found = desk.tree(client_order_id="epb-baseline-oto-1")
    assert found["found"] is True
    assert desk.submit_oto() == found["order"]
    assert len(desk.gateway._attached) == 2  # one parent + one leg


def test_rejects_are_definitive_and_create_nothing():
    desk = _Desk()
    desk.gateway.inject_fault("submit_oto", "reject")
    with pytest.raises(RuntimeOperationError) as exc:
        desk.submit_oto()
    assert (_code(exc), exc.value.retryable) == (ErrorCode.BROKER_REJECTED, False)
    assert desk.gateway._attached == {}
    _, leg = desk.filled_entry()
    desk.gateway.inject_fault("replace", "reject")
    with pytest.raises(RuntimeOperationError) as exc:
        desk.replace(leg["broker_order_id"], "93.00")
    assert _code(exc) == ErrorCode.BROKER_REJECTED
    assert desk.tree(broker_order_id=leg["broker_order_id"])["order"]["broker_state"] == "new"
    desk.gateway.inject_fault("cancel", "reject")
    with pytest.raises(RuntimeOperationError) as exc:
        desk.cancel(leg["broker_order_id"])
    assert _code(exc) == ErrorCode.BROKER_REJECTED
    desk.cancel(leg["broker_order_id"])
    desk.gateway.inject_fault("submit_exit", "reject")
    with pytest.raises(RuntimeOperationError) as exc:
        desk.call("SUBMIT_EXIT_ORDER", desk.exit_payload())
    assert _code(exc) == ErrorCode.BROKER_REJECTED


def test_async_reject_after_acceptance_cancels_the_held_leg():
    desk = _Desk()
    order = desk.submit_oto()
    tree = desk.gateway.reject_attached(order["broker_order_id"]).to_dict()
    assert tree["broker_state"] == "rejected"
    assert tree["legs"][0]["broker_state"] == "canceled"


def test_cancel_and_replace_timeouts_require_a_reread():
    desk = _Desk()
    _, leg = desk.filled_entry()
    desk.gateway.inject_fault("replace", "timeout_after")
    with pytest.raises(RuntimeOperationError) as exc:
        desk.replace(leg["broker_order_id"], "93.00")
    assert _code(exc) == ErrorCode.SUBMISSION_UNKNOWN
    replacement = desk.tree(client_order_id="epb-baseline-stop-r1")["order"]
    assert replacement["replaces"] == leg["broker_order_id"]
    desk.gateway.inject_fault("cancel", "timeout_before")
    with pytest.raises(RuntimeOperationError) as exc:
        desk.cancel(replacement["broker_order_id"])
    assert _code(exc) == ErrorCode.BROKER_TIMEOUT
    assert desk.tree(broker_order_id=replacement["broker_order_id"])["order"]["broker_state"] == "new"
    desk.gateway.inject_fault("cancel", "timeout_after")
    with pytest.raises(RuntimeOperationError):
        desk.cancel(replacement["broker_order_id"])
    assert desk.tree(broker_order_id=replacement["broker_order_id"])["order"]["broker_state"] == "canceled"


def test_exit_timeouts_and_read_timeout():
    desk = _Desk()
    _, leg = desk.filled_entry()
    desk.cancel(leg["broker_order_id"])
    desk.gateway.inject_fault("submit_exit", "timeout_before")
    with pytest.raises(RuntimeOperationError) as exc:
        desk.call("SUBMIT_EXIT_ORDER", desk.exit_payload())
    assert _code(exc) == ErrorCode.SUBMISSION_UNKNOWN
    assert desk.tree(client_order_id="epb-baseline-exit-1")["found"] is False
    desk.gateway.inject_fault("submit_exit", "timeout_after")
    with pytest.raises(RuntimeOperationError):
        desk.call("SUBMIT_EXIT_ORDER", desk.exit_payload())
    assert desk.tree(client_order_id="epb-baseline-exit-1")["found"] is True
    desk.gateway.inject_fault("get_order_tree", "timeout")
    with pytest.raises(RuntimeOperationError) as exc:
        desk.tree(client_order_id="epb-baseline-exit-1")
    assert _code(exc) == ErrorCode.BROKER_TIMEOUT


def test_unsupported_fault_injection_is_refused():
    with pytest.raises(ValueError):
        DeterministicBrokerGateway().inject_fault("submit_bracket", "reject")


# --- payload fail-closed ---------------------------------------------------------------


def _leg_kwargs(**overrides) -> dict:
    base = dict(
        broker_order_id="leg-1", client_order_id="c-leg", parent_broker_order_id="p-1", order_class="OTO",
        order_type="STOP", symbol="AMD", side="SELL", quantity=10, filled_quantity=0, average_fill_price=None,
        limit_price=None, stop_price="91.50", time_in_force="GTC", status="ACCEPTED", broker_state="held",
        submitted_at="2026-12-03T15:00:00+00:00", updated_at="2026-12-03T15:00:00+00:00",
    )
    base.update(overrides)
    return base


@pytest.mark.parametrize(
    "overrides",
    [
        {"broker_state": "mystery"},
        {"order_class": "BRACKET"},
        {"order_type": "TRAILING_STOP"},
        {"stop_price": None},
        {"filled_quantity": 11},
        {"filled_quantity": 1},
        {"time_in_force": "IOC_UNKNOWN"},
    ],
)
def test_attached_payload_fails_closed(overrides):
    with pytest.raises(RuntimeOperationError):
        AttachedOrderPayload(**_leg_kwargs(**overrides))


def test_parent_may_carry_only_a_stop_sell_leg():
    take_profit = AttachedOrderPayload(**_leg_kwargs(order_type="LIMIT", limit_price="120.00", stop_price=None))
    with pytest.raises(RuntimeOperationError):
        AttachedOrderPayload(**_leg_kwargs(
            broker_order_id="p-1", client_order_id="c-p", parent_broker_order_id=None, order_type="LIMIT",
            side="BUY", limit_price="100.00", stop_price=None, broker_state="new", legs=(take_profit,),
        ))
