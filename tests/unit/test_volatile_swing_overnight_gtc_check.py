"""Overnight GTC stop check tooling (docs/volatile-swing-plan.md Step 6B gate). OPERATOR ONLY to run.

Exercised only against the deterministic paper-runtime gateway, in process, over the paper-runtime.v3 wire.
No network, no credentials, no subprocess.
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import pytest

from tests.unit.test_attached_order_manager import IN_SESSION, PRE_OPEN, Harness
from trading_research.paper_books import attached_order_manager as manager
from trading_research.paper_books import overnight_gtc_check as check

NEXT_PRE_OPEN = datetime(2027, 3, 4, 12, 0, tzinfo=timezone.utc)     # Thu 07:00 ET
NEXT_IN_SESSION = datetime(2027, 3, 4, 15, 0, tzinfo=timezone.utc)   # Thu 10:00 ET
SAME_EVENING = datetime(2027, 3, 3, 23, 0, tzinfo=timezone.utc)      # Wed 18:00 ET


class CheckHarness(Harness):
    def __init__(self, tmp_path, monkeypatch) -> None:
        super().__init__(tmp_path, monkeypatch)
        self.clock.now = IN_SESSION
        self.state = tmp_path / "check-state.json"
        self.evidence_out = tmp_path / "out" / "overnight-gtc-evidence.json"


@pytest.fixture
def h(tmp_path, monkeypatch):
    harness = CheckHarness(tmp_path, monkeypatch)
    yield harness
    harness.conn.close()


def place(h, **overrides):
    kwargs = dict(book_id="BASELINE", symbol="VOLA", limit_price="50.25", stop_price="20.00", operator="op",
                  state_path=h.state, confirm_paper_order=True, clock=h.clock)
    kwargs.update(overrides)
    return check.place_overnight_check(h.client, **kwargs)


def observe(h):
    return check.observe_overnight_check(h.client, state_path=h.state, evidence_path=h.evidence_out, operator="op",
                                         clock=h.clock)


def flatten(h):
    return check.flatten_overnight_check(h.client, state_path=h.state, operator="op", confirm_paper_order=True,
                                         clock=h.clock)


def parent(h):
    (order,) = [o for o in h.gateway._attached.values() if o.order_class == "OTO" and o.leg_ids]
    return order


def leg(h):
    return h.gateway._attached[parent(h).leg_ids[-1]]


def placed_and_filled_overnight(h):
    place(h)
    h.gateway.fill_attached(parent(h).broker_order_id, quantity=1, price="50.20")
    h.gateway.close_session()
    h.clock.now = NEXT_PRE_OPEN


@pytest.mark.parametrize("overrides, code", [
    ({"confirm_paper_order": False}, "CONFIRMATION_REQUIRED"),
    ({"stop_price": "30.00"}, "STOP_NOT_FAR_BELOW_MARKET"),
    ({"limit_price": "50.255"}, "INVALID_PRICE"),
    ({"symbol": "vola"}, "INVALID_SYMBOL"),
])
def test_place_refuses_unsafe_or_unconfirmed_requests_before_any_order(h, overrides, code):
    with pytest.raises(check.OvernightCheckError) as raised:
        place(h, **overrides)
    assert raised.value.code == code
    assert h.gateway._attached == {}


def test_place_refuses_outside_the_regular_session(h):
    h.clock.now = PRE_OPEN
    with pytest.raises(check.OvernightCheckError, match="regular session"):
        place(h)
    assert h.gateway._attached == {}


def test_place_submits_one_share_oto_gtc_with_a_far_stop_and_records_its_state(h):
    state = place(h)
    order = parent(h)
    assert (order.order_class, order.side, order.quantity, order.time_in_force, order.limit_price) == (
        "OTO", "BUY", 1, "GTC", "50.25")
    assert (leg(h).order_type, leg(h).side, leg(h).stop_price, leg(h).time_in_force) == ("STOP", "SELL", "20.00", "GTC")
    saved = json.loads(h.state.read_text())
    assert saved == state and saved["status"] == "PLACED"
    assert saved["parent_broker_order_id"] == order.broker_order_id
    assert saved["stop_leg_broker_order_id"] == leg(h).broker_order_id
    assert saved["account_fingerprint"] == h.gateway.account_fingerprint()
    assert saved["placed_session"] == "2027-03-03"
    with pytest.raises(check.OvernightCheckError, match="exists"):
        place(h)   # never a second check order while one is recorded
    assert len([o for o in h.gateway._attached.values() if o.side == "BUY"]) == 1


def test_lost_placement_response_is_resolved_by_client_id_never_resubmitted(h):
    h.gateway.inject_fault("submit_oto", "timeout_after")
    state = place(h)
    assert state["status"] == "PLACED" and state["parent_broker_order_id"] == parent(h).broker_order_id
    assert [c for c in h.gateway.attached_calls if c[0] == "submit_oto"] == [("submit_oto", state["parent_client_order_id"])]


def test_observe_refuses_on_the_placement_session(h):
    place(h)
    h.gateway.fill_attached(parent(h).broker_order_id, quantity=1, price="50.20")
    h.clock.now = SAME_EVENING
    with pytest.raises(check.OvernightCheckError) as raised:
        observe(h)
    assert raised.value.code == "TOO_EARLY" and not h.evidence_out.exists()


def test_observe_next_session_writes_evidence_the_gate_accepts(h):
    placed_and_filled_overnight(h)
    evidence = observe(h)
    assert evidence["result"] == "SURVIVED" and evidence["reasons"] == []
    written = json.loads(h.evidence_out.read_text())
    assert written == evidence
    validated = manager.load_overnight_gtc_evidence(h.evidence_out)
    assert validated["parent_broker_order_id"] == parent(h).broker_order_id
    assert validated["stop_leg_broker_order_id"] == leg(h).broker_order_id
    assert (validated["observed_parent_state"], validated["observed_stop_leg_state"],
            validated["observed_stop_leg_time_in_force"]) == ("filled", "new", "GTC")
    assert (validated["placed_session"], validated["observed_session"]) == ("2027-03-03", "2027-03-04")
    with pytest.raises(check.OvernightCheckError, match="never overwritten"):
        observe(h)


def test_a_stop_that_did_not_survive_is_recorded_and_refused_by_the_gate(h):
    place(h)
    h.gateway.fill_attached(parent(h).broker_order_id, quantity=1, price="50.20")
    leg(h).state = "expired"   # as if the broker dropped the GTC leg at the close
    h.gateway.close_session()
    h.clock.now = NEXT_PRE_OPEN
    evidence = observe(h)
    assert evidence["result"] == "NOT_SURVIVED" and any("expired" in reason for reason in evidence["reasons"])
    with pytest.raises(ValueError, match="SURVIVED"):
        manager.load_overnight_gtc_evidence(h.evidence_out)


def test_an_unfilled_check_is_not_evidence(h):
    place(h)
    h.gateway.close_session()
    h.clock.now = NEXT_PRE_OPEN
    evidence = observe(h)
    assert evidence["result"] == "NOT_SURVIVED" and evidence["observed_parent_state"] == "new"


def test_observe_refuses_another_account(h):
    placed_and_filled_overnight(h)
    state = json.loads(h.state.read_text())
    state["account_fingerprint"] = "acct_someone_else"
    h.state.write_text(json.dumps(state))
    with pytest.raises(check.OvernightCheckError) as raised:
        observe(h)
    assert raised.value.code == "ACCOUNT_FINGERPRINT_MISMATCH"


def test_flatten_outside_the_session_keeps_the_stop(h):
    placed_and_filled_overnight(h)
    with pytest.raises(check.OvernightCheckError, match="regular session"):
        flatten(h)
    assert leg(h).state == "new"
    assert not [o for o in h.gateway._attached.values() if o.order_type == "MARKET"]


def test_flatten_cancels_the_stop_then_sells_the_share_once(h):
    placed_and_filled_overnight(h)
    h.clock.now = NEXT_IN_SESSION
    state = flatten(h)
    assert leg(h).state == "canceled"
    (sell,) = [o for o in h.gateway._attached.values() if o.order_type == "MARKET"]
    assert (sell.side, sell.quantity, sell.time_in_force) == ("SELL", 1, "DAY")
    assert state["status"] == "FLATTEN_SELL_WORKING"
    h.gateway.fill_attached(sell.broker_order_id, quantity=1, price="50.10")
    state = flatten(h)
    assert state["status"] == "FLATTENED"
    assert len([o for o in h.gateway._attached.values() if o.order_type == "MARKET"]) == 1
    assert h.gateway._position_quantity("VOLA") == 0


def test_flatten_of_an_unfilled_check_only_cancels(h):
    place(h)
    h.clock.now = IN_SESSION + timedelta(minutes=5)
    state = flatten(h)
    assert parent(h).state == "canceled" and leg(h).state == "canceled"
    assert state["status"] == "FLATTENED"
    assert not [o for o in h.gateway._attached.values() if o.order_type == "MARKET"]


def _markets(h):
    return [o for o in h.gateway._attached.values() if o.order_type == "MARKET"]


def test_flatten_keeps_the_stop_while_the_parent_cancel_is_refused(h):
    # A BUY whose cancel the broker refused can still fill; removing its stop now would leave that share bare.
    place(h)
    h.clock.now = IN_SESSION + timedelta(minutes=5)
    h.gateway.inject_fault("cancel", "reject")
    with pytest.raises(check.OvernightCheckError) as excinfo:
        flatten(h)
    assert excinfo.value.code == "PARENT_CANCEL_UNCONFIRMED"
    assert parent(h).state == "new" and leg(h).state == "held"   # the stop leg is untouched
    assert check._read_state(h.state)["status"] == "FLATTEN_INCOMPLETE"
    state = flatten(h)                                            # re-run: the cancel goes through
    assert parent(h).state == "canceled" and leg(h).state == "canceled"
    assert state["status"] == "FLATTENED"


def test_flatten_waits_for_a_pending_parent_cancel_and_sells_what_it_bought(h):
    place(h)
    h.clock.now = IN_SESSION + timedelta(minutes=5)
    h.gateway.cancel_settles_immediately = False
    with pytest.raises(check.OvernightCheckError) as excinfo:
        flatten(h)
    assert excinfo.value.code == "PARENT_CANCEL_UNCONFIRMED"
    assert parent(h).state == "pending_cancel" and leg(h).state == "held"
    assert _markets(h) == []
    # A pending-cancel BUY can still execute at a real broker: model the late fill, then the cancel settling.
    parent(h).state = "new"
    h.gateway.fill_attached(parent(h).broker_order_id, quantity=1, price="50.00")
    assert leg(h).state in ("new", "accepted")                    # the share is protected by its stop
    h.gateway.cancel_settles_immediately = True
    state = flatten(h)
    assert leg(h).state == "canceled"
    (sell,) = _markets(h)                                         # the late-filled share is sold, not stranded
    assert (sell.side, sell.quantity) == ("SELL", 1)
    assert state["status"] == "FLATTEN_SELL_WORKING"


def test_flatten_does_not_resell_a_share_the_stop_sold_during_its_cancel(h, monkeypatch):
    # The stop fills while its cancel is processed: the share is gone, so no SELL may follow (at a broker that
    # does not check the position, a second SELL would open a short).
    placed_and_filled_overnight(h)
    h.clock.now = NEXT_IN_SESSION
    stop_id = leg(h).broker_order_id
    real_cancel = h.gateway.cancel_attached_order

    def stop_fills_first(broker_order_id):
        if broker_order_id == stop_id:
            h.gateway.trigger_stop(stop_id, price="20.00")
        return real_cancel(broker_order_id)

    monkeypatch.setattr(h.gateway, "cancel_attached_order", stop_fills_first)
    state = flatten(h)
    assert leg(h).state == "filled"
    assert _markets(h) == []
    assert h.gateway._position_quantity("VOLA") == 0
    assert state["status"] == "FLATTENED"


def test_a_flatten_sell_that_expired_unfilled_is_replaced_next_session(h):
    placed_and_filled_overnight(h)
    h.clock.now = NEXT_IN_SESSION
    assert flatten(h)["status"] == "FLATTEN_SELL_WORKING"
    (first,) = _markets(h)
    h.gateway.close_session()                                     # the DAY SELL expires unfilled
    assert first.state == "expired" and leg(h).state == "canceled"

    h.clock.now = NEXT_IN_SESSION + timedelta(hours=10)           # Thu evening: no stop, so say so and wait
    with pytest.raises(check.OvernightCheckError, match="no stop protects it"):
        flatten(h)
    assert len(_markets(h)) == 1

    h.clock.now = NEXT_IN_SESSION + timedelta(days=1)             # Fri session: a new attempt, a new id
    state = flatten(h)
    assert state["status"] == "FLATTEN_SELL_WORKING"
    first_again, second = sorted(_markets(h), key=lambda o: o.broker_order_id)
    assert first_again is first and second.client_order_id != first.client_order_id
    assert (second.side, second.quantity, second.state) == ("SELL", 1, "new")
    assert state["flatten_sell_client_order_id"] == second.client_order_id
    h.gateway.fill_attached(second.broker_order_id, quantity=1, price="50.05")
    state = flatten(h)
    assert state["status"] == "FLATTENED" and len(_markets(h)) == 2
    assert h.gateway._position_quantity("VOLA") == 0


class _NoShutdown:
    """The operator entry shuts its runtime down; keep the shared in-process client alive across calls."""

    def __init__(self, client) -> None:
        self._client = client
        self.shutdowns = 0

    def __getattr__(self, name):
        return getattr(self._client, name)

    def shutdown(self) -> None:
        self.shutdowns += 1


def test_main_runs_the_commands_and_reports_refusals(h, capsys, monkeypatch):
    common = ["--state", str(h.state), "--operator", "op"]
    original_now = check._now
    monkeypatch.setattr(check, "_now", lambda clock: original_now(clock or h.clock))
    runtime = _NoShutdown(h.client)
    place_args = [*common, "place", "--symbol", "VOLA", "--limit-price", "50.25", "--stop-price", "20.00"]
    assert check.main(place_args, runtime_factory=lambda: runtime) == 2
    assert "CONFIRMATION_REQUIRED" in capsys.readouterr().err
    assert check.main([*place_args, "--confirm-paper-order"], runtime_factory=lambda: runtime) == 0
    assert json.loads(h.state.read_text())["status"] == "PLACED"
    assert runtime.shutdowns == 2


def test_the_tool_imports_no_model_code():
    import ast
    from pathlib import Path

    source = Path(check.__file__).read_text()
    names = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.ImportFrom):
            names.append(node.module or "")
        elif isinstance(node, ast.Import):
            names.extend(alias.name for alias in node.names)
    assert not [name for name in names if any(word in name for word in ("llm", "anthropic", "openai", "claude",
                                                                        "lumibot", "alpaca"))]
