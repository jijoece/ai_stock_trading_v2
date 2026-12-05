"""PR 47 review fixes in the volatile_swing attached-order path: exits with an unknown outcome, exits of a
partly filled entry, fill times of orders that ended unfilled, and OTO read-backs whose stop leg does not
protect the entry. In process against the deterministic gateway; no network or credentials."""
from __future__ import annotations

import dataclasses
from datetime import date, datetime, timedelta, timezone

import pytest

from tests.unit.test_attached_order_manager import (
    AFTER_CLOSE,
    BOOK,
    IN_SESSION,
    ChildError,
    Harness,
    paper_config,
    seed_intent,
)
from trading_paper_runtime import deterministic_gateway
from trading_paper_runtime.attached_orders import leg_protects_parent
from trading_research.paper_books import attached_order_manager as manager
from trading_research.storage.shadow_alerts_repositories import list_alerts

WEDNESDAY, THURSDAY = date(2027, 3, 3), date(2027, 3, 4)
WEDNESDAY_OPEN = datetime(2027, 3, 3, 14, 30, tzinfo=timezone.utc)   # 09:30 ET


@pytest.fixture
def h(tmp_path, monkeypatch):
    harness = Harness(tmp_path, monkeypatch)
    seed_intent(harness.conn)
    yield harness
    harness.conn.close()


def _filled(h):
    h.submit()
    h.gateway.fill_attached(h.parent().broker_order_id, quantity=1, price="50.00")
    h.clock.now = IN_SESSION


def _hide_exits(h, monkeypatch):
    """The broker accepted the exit SELL but a lookup by client id does not show it yet."""
    state = {"hidden": True}
    real = h.client.get_order_with_legs

    def lookup(book_id, *, client_order_id=None, broker_order_id=None):
        if state["hidden"] and client_order_id is not None and "-x-" in client_order_id:
            return None
        return real(book_id, client_order_id=client_order_id, broker_order_id=broker_order_id)

    monkeypatch.setattr(h.client, "get_order_with_legs", lookup)
    return state


def _working_stops(h):
    return [o for o in h.orders("STOP") if o.state in ("new", "accepted", "held")]


# ---- exit whose outcome is unknown ------------------------------------------------------------------


def test_an_accepted_but_invisible_exit_is_not_re_stopped(h, monkeypatch):
    _filled(h)
    visibility = _hide_exits(h, monkeypatch)
    h.gateway.inject_fault("submit_exit", "timeout_after")
    result = h.exit()
    assert result["exit"] == "EXIT_OUTCOME_UNKNOWN"
    (sell,) = h.orders("MARKET")
    assert sell.state == "new"                      # the SELL is live at the broker
    assert _working_stops(h) == []                  # and no stop competes with it
    assert h.blocked()
    assert list_alerts(h.conn, severity="CRITICAL", unresolved_only=True, limit=5)

    visibility["hidden"] = False                    # it becomes visible on a later pass
    (managed,) = h.manage()["results"]
    assert managed["exit"] == "WORKING" and _working_stops(h) == []
    h.gateway.fill_attached(sell.broker_order_id, quantity=1, price="51.00")
    (managed,) = h.manage()["results"]
    assert managed["exit"] == "FILLED"
    assert _working_stops(h) == []


def test_an_exit_still_invisible_after_the_window_restores_the_stop_once(h, monkeypatch):
    _filled(h)
    h.gateway.inject_fault("submit_exit", "timeout_before")   # the broker never received it
    assert h.exit()["exit"] == "EXIT_OUTCOME_UNKNOWN"
    assert h.orders("MARKET") == [] and _working_stops(h) == []

    h.clock.now = IN_SESSION + timedelta(minutes=2)            # inside the 300 s window: still waiting
    assert h.manage()["results"][0]["exit"] == "EXIT_OUTCOME_UNKNOWN"
    assert _working_stops(h) == []

    h.clock.now = IN_SESSION + timedelta(minutes=10)           # past it: not-found is final
    (managed,) = h.manage()["results"]
    assert managed["exit"] == "FAILED_STOP_REPLACED"
    (restop,) = _working_stops(h)
    assert (restop.stop_price, restop.quantity, restop.time_in_force) == ("45.01", 1, "GTC")
    h.manage()                                                  # the attempt is closed: no second stop
    assert len(_working_stops(h)) == 1


def test_a_definitively_rejected_exit_still_restores_the_stop_at_once(h):
    _filled(h)
    h.gateway.inject_fault("submit_exit", "reject")
    assert h.exit()["exit"] == "FAILED_STOP_REPLACED"
    assert len(_working_stops(h)) == 1


def test_restoring_protection_first_cancels_an_exit_sell_that_surfaces_late(h, monkeypatch):
    _filled(h)
    visibility = _hide_exits(h, monkeypatch)
    h.gateway.inject_fault("submit_exit", "timeout_after")     # accepted, but invisible to lookups
    assert h.exit()["exit"] == "EXIT_OUTCOME_UNKNOWN"
    (sell,) = h.orders("MARKET")
    real_failed = manager._exit_failed

    def surfaces_now(*args, **kwargs):
        visibility["hidden"] = False                           # visible when protection is about to be restored
        return real_failed(*args, **kwargs)

    monkeypatch.setattr(manager, "_exit_failed", surfaces_now)
    h.clock.now = IN_SESSION + timedelta(minutes=10)
    (managed,) = h.manage()["results"]
    assert managed["exit"] == "FAILED_STOP_REPLACED"
    assert sell.state == "canceled"                            # cancelled and confirmed before the stop
    assert len(_working_stops(h)) == 1


def test_no_stop_is_restored_while_the_late_exit_cancel_is_unconfirmed(h, monkeypatch):
    _filled(h)
    visibility = _hide_exits(h, monkeypatch)
    h.gateway.inject_fault("submit_exit", "timeout_after")
    h.exit()
    (sell,) = h.orders("MARKET")
    real_failed = manager._exit_failed

    def surfaces_now(*args, **kwargs):
        visibility["hidden"] = False
        h.gateway.inject_fault("cancel", "reject")             # the broker refuses the SELL's cancel
        return real_failed(*args, **kwargs)

    monkeypatch.setattr(manager, "_exit_failed", surfaces_now)
    h.clock.now = IN_SESSION + timedelta(minutes=10)
    assert h.manage()["results"][0]["exit"] == "WAITING_FOR_EXIT_CANCEL"
    assert sell.state == "new"
    assert _working_stops(h) == []                             # never a stop beside a working SELL

    # The attempt stays open: the next pass keeps working on that SELL instead of selling beside it.
    monkeypatch.setattr(manager, "_exit_failed", real_failed)
    h.clock.now = IN_SESSION + timedelta(minutes=11)
    h.manage()
    assert len(h.orders("MARKET")) == 1                        # no corrective or second exit SELL
    assert sell.state == "canceled"                            # this pass's cancel went through
    assert len(_working_stops(h)) == 1                         # and only then was protection restored
    h.manage()
    assert len(h.orders("MARKET")) == 1 and len(_working_stops(h)) == 1


def test_exit_waits_for_a_pending_stop_cancel_across_passes(h):
    _filled(h)
    h.gateway.cancel_settles_immediately = False
    assert h.exit()["exit"] == "WAITING_FOR_STOP_CANCEL"
    assert h.leg().state == "pending_cancel"
    h.manage()                                                 # still pending: no SELL beside the stop
    assert h.orders("MARKET") == []
    h.gateway.settle_pending_cancel(h.leg().broker_order_id)
    (managed,) = h.manage()["results"]
    assert managed["exit"] == "WORKING"
    (sell,) = h.orders("MARKET")
    assert sell.quantity == 1


def test_coverage_gap_waits_for_a_pending_stop_cancel_before_the_corrective_sell(h):
    # The stop is going away (`pending_cancel`) so it no longer covers, but it may still fill: a corrective
    # SELL placed beside it could sell the same share twice.
    _filled(h)
    h.gateway.cancel_settles_immediately = False
    h.gateway.cancel_attached_order(h.leg().broker_order_id)
    assert h.leg().state == "pending_cancel"
    for _ in range(2):
        (result,) = h.manage()["results"]
        assert result["status"] == manager.STATUS_COVERAGE_GAP and result["uncovered"] == 1
        assert result["waiting_for_cancel"] == h.leg().broker_order_id
        assert h.orders("MARKET") == []                        # no SELL beside the pending stop
    h.gateway.settle_pending_cancel(h.leg().broker_order_id)
    h.manage()
    (corrective,) = h.orders("MARKET")                         # only once the stop is confirmed cancelled
    assert corrective.side == "SELL" and corrective.quantity == 1


# ---- exit of a partly filled multi-share entry ------------------------------------------------------


def test_exit_cancels_a_partly_filled_entry_before_its_stop(tmp_path, monkeypatch):
    h = Harness(tmp_path, monkeypatch, one_share=False)
    seed_intent(h.conn)
    h.submit()
    parent = h.parent()
    h.gateway.fill_attached(parent.broker_order_id, quantity=1, price="50.00")
    h.clock.now = IN_SESSION
    h.manage()
    result = h.exit()
    assert parent.state == "canceled"                          # no more shares can be bought
    assert result["exit"] == "WORKING"
    (sell,) = h.orders("MARKET")
    assert sell.quantity == 1
    with pytest.raises(ChildError):                            # the remainder can no longer fill
        h.gateway.fill_attached(parent.broker_order_id, quantity=2, price="50.00")
    h.gateway.fill_attached(sell.broker_order_id, quantity=1, price="51.00")
    assert h.exit()["exit"] == "FILLED"
    (managed,) = h.manage()["results"]
    assert managed["held"] == 0


def test_exit_waits_while_the_entry_cancel_is_unconfirmed_and_keeps_the_stop(tmp_path, monkeypatch):
    h = Harness(tmp_path, monkeypatch, one_share=False)
    seed_intent(h.conn)
    h.submit()
    h.gateway.fill_attached(h.parent().broker_order_id, quantity=1, price="50.00")
    h.clock.now = IN_SESSION
    h.manage()
    h.gateway.inject_fault("cancel", "reject")
    result = h.exit()
    assert result == {"exit": "WAITING_FOR_ENTRY_CANCEL", "entry_state": "partially_filled"}
    assert h.orders("MARKET") == []
    assert [o.state for o in h.orders("STOP")] == ["new"]      # the stop still rests


def test_exit_keeps_waiting_while_the_entry_cancel_is_pending_across_passes(tmp_path, monkeypatch):
    # The first pass's entry cancel is acknowledged (`pending_cancel`) but unfinished; a later pass must not
    # treat the not-working BUY as gone, take the stop down and sell while the BUY can still fill.
    h = Harness(tmp_path, monkeypatch, one_share=False)
    seed_intent(h.conn)
    h.submit()
    parent = h.parent()
    h.gateway.fill_attached(parent.broker_order_id, quantity=1, price="50.00")
    h.clock.now = IN_SESSION
    h.manage()
    h.gateway.cancel_settles_immediately = False
    assert h.exit() == {"exit": "WAITING_FOR_ENTRY_CANCEL", "entry_state": "pending_cancel"}
    h.gateway.cancel_settles_immediately = True                # later cancels (e.g. the stop's) settle at once
    for _ in range(2):
        (managed,) = h.manage()["results"]
        assert managed["exit"] == "WAITING_FOR_ENTRY_CANCEL"
        assert h.orders("MARKET") == []
        assert [o.state for o in h.orders("STOP")] == ["new"]  # the stop still rests
    h.gateway.settle_pending_cancel(parent.broker_order_id)
    (managed,) = h.manage()["results"]
    assert managed["exit"] == "WORKING"
    (sell,) = h.orders("MARKET")
    assert sell.quantity == 1


def test_coverage_gap_waits_for_a_pending_entry_cancel_before_the_corrective_sell(tmp_path, monkeypatch):
    # A partly filled parent BUY in `pending_cancel` may still buy more shares; a corrective SELL placed now
    # would leave those uncovered with the once-per-incident attempt already spent.
    h = Harness(tmp_path, monkeypatch, one_share=False, policy="HELD_UNTIL_COMPLETE")
    seed_intent(h.conn)
    h.submit()
    parent = h.parent()
    h.gateway.fill_attached(parent.broker_order_id, quantity=1, price="50.00")
    h.clock.now = IN_SESSION
    h.gateway.cancel_settles_immediately = False
    for _ in range(2):
        (result,) = h.manage()["results"]
        assert result["status"] == manager.STATUS_COVERAGE_GAP and result["uncovered"] == 1
        assert result["parent_after_cancel"] == "pending_cancel"
        assert result["waiting_for_entry_cancel"] == parent.broker_order_id
        assert h.orders("MARKET") == []                        # no SELL while the BUY can still fill
    h.gateway.settle_pending_cancel(parent.broker_order_id)
    (result,) = h.manage()["results"]
    assert "waiting_for_entry_cancel" not in result
    (corrective,) = h.orders("MARKET")                         # only once the BUY is confirmed cancelled
    assert corrective.side == "SELL" and corrective.quantity == 1


def test_coverage_gap_waits_while_the_entry_cancel_is_refused(tmp_path, monkeypatch):
    h = Harness(tmp_path, monkeypatch, one_share=False, policy="HELD_UNTIL_COMPLETE")
    seed_intent(h.conn)
    h.submit()
    h.gateway.fill_attached(h.parent().broker_order_id, quantity=1, price="50.00")
    h.clock.now = IN_SESSION
    h.gateway.inject_fault("cancel", "reject")
    (result,) = h.manage()["results"]
    assert result["parent_after_cancel"] == "partially_filled"
    assert h.orders("MARKET") == []
    (result,) = h.manage()["results"]                          # the next cancel goes through
    assert h.parent().state == "canceled"
    (corrective,) = h.orders("MARKET")
    assert corrective.quantity == 1


# ---- fill times -------------------------------------------------------------------------------------


def _fills(h):
    return h.conn.execute(
        "SELECT broker_order_id, quantity, filled_at FROM paper_external_broker_fills ORDER BY rowid"
    ).fetchall()


def test_a_filled_order_is_dated_by_the_broker_fill_time(h):
    _filled(h)
    h.manage()
    (row,) = _fills(h)
    assert row["filled_at"] == manager._parse_ts(h.parent().filled_at).isoformat()


def test_a_partial_fill_on_an_order_cancelled_on_a_later_session_is_not_dated_to_the_cancel(tmp_path, monkeypatch):
    h = Harness(tmp_path, monkeypatch, one_share=False)
    seed_intent(h.conn)
    h.submit()
    parent = h.parent()
    h.gateway.fill_attached(parent.broker_order_id, quantity=1, price="50.00")   # session 0, not yet recorded
    h.gateway.close_session()
    h.gateway.cancel_attached_order(parent.broker_order_id)                     # ends on session 1
    assert parent.filled_at is None and parent.state == "canceled"
    h.clock.now = IN_SESSION + timedelta(days=1)
    h.manage()
    assert [row for row in _fills(h) if row["broker_order_id"] == parent.broker_order_id] == []
    assert h.blocked()
    statuses = {row["status"] for row in h.conn.execute("SELECT status FROM paper_external_reconciliations")}
    assert manager.STATUS_FILL_TIME_UNRECOVERABLE in statuses
    assert manager.reconcile_attached_orders(h.conn, **h.kwargs())["consistent"] is False


def test_an_order_that_ended_on_its_submission_date_keeps_its_end_time(tmp_path, monkeypatch):
    h = Harness(tmp_path, monkeypatch, one_share=False)
    seed_intent(h.conn)
    h.submit()
    parent = h.parent()
    h.gateway.fill_attached(parent.broker_order_id, quantity=1, price="50.00")
    h.gateway.cancel_attached_order(parent.broker_order_id)                     # same session
    h.clock.now = IN_SESSION
    h.manage()
    rows = [row for row in _fills(h) if row["broker_order_id"] == parent.broker_order_id]
    assert len(rows) == 1 and rows[0]["quantity"] == "1"


def _aligned_multi_share(tmp_path, monkeypatch) -> Harness:
    """A 3-share entry whose broker clock starts at the harness's Wednesday open (session 1 is Thursday)."""
    monkeypatch.setattr(deterministic_gateway, "_ATTACHED_EPOCH", WEDNESDAY_OPEN)
    h = Harness(tmp_path, monkeypatch, one_share=False)
    seed_intent(h.conn)
    h.submit()
    assert h.parent().quantity == 3
    return h


def _parent_fills(h):
    return [row for row in _fills(h) if row["broker_order_id"] == h.parent().broker_order_id]


def test_a_cumulative_fill_spanning_two_sessions_is_not_dated_to_the_last_one(tmp_path, monkeypatch):
    # 1 share Wednesday at $40, 2 Thursday at $50, with no pass in between: Alpaca shows only 3 @ $46.67 filled
    # Thursday. Recording that would compare Wednesday's execution against Thursday's open in the soak report.
    h = _aligned_multi_share(tmp_path, monkeypatch)
    parent = h.parent()
    h.gateway.fill_attached(parent.broker_order_id, quantity=1, price="40.00")
    h.gateway.close_session()
    h.gateway.fill_attached(parent.broker_order_id, quantity=2, price="50.00")
    assert parent.state == "filled" and manager._session_of(manager._parse_ts(parent.filled_at)) == THURSDAY
    h.clock.now = IN_SESSION + timedelta(days=1)
    h.manage()
    assert _parent_fills(h) == []
    statuses = {row["status"] for row in h.conn.execute("SELECT status FROM paper_external_reconciliations")}
    assert manager.STATUS_FILL_TIME_UNRECOVERABLE in statuses
    assert h.blocked()


def _two_session_validity(h, monkeypatch) -> None:
    """Keep the entry working through Thursday so an after-close Wednesday pass does not cancel it."""
    controls = h.strategy.research_controls[manager.STRATEGY_ID]
    monkeypatch.setitem(h.strategy.research_controls, manager.STRATEGY_ID,
                        dataclasses.replace(controls, signal_validity_sessions=2))


def test_increments_observed_once_per_session_are_each_dated_to_their_own_session(tmp_path, monkeypatch):
    h = _aligned_multi_share(tmp_path, monkeypatch)
    _two_session_validity(h, monkeypatch)
    parent = h.parent()
    h.gateway.fill_attached(parent.broker_order_id, quantity=1, price="40.00")
    h.clock.now = AFTER_CLOSE                                  # Wednesday's last pass records the first share
    h.manage()
    assert parent.state == "partially_filled"
    h.gateway.close_session()
    h.gateway.fill_attached(parent.broker_order_id, quantity=2, price="50.00")
    h.clock.now = IN_SESSION + timedelta(days=1)
    h.manage()
    rows = _parent_fills(h)
    prices = h.conn.execute("SELECT quantity, price FROM paper_external_broker_fills WHERE broker_order_id = ?"
                            " ORDER BY rowid", (parent.broker_order_id,)).fetchall()
    assert [(row["quantity"], row["price"]) for row in prices] == [("1", "40.000000"), ("2", "50.000000")]
    sessions = [manager._session_of(manager._parse_ts(row["filled_at"])) for row in rows]
    assert sessions == [WEDNESDAY, THURSDAY]
    statuses = {row["status"] for row in h.conn.execute("SELECT status FROM paper_external_reconciliations")}
    assert manager.STATUS_FILL_TIME_UNRECOVERABLE not in statuses


def test_an_increment_after_a_mid_session_pass_cannot_be_dated_and_fails_closed(tmp_path, monkeypatch):
    # A pass at Wednesday 10:00 does not rule out more Wednesday executions that afternoon, so a cumulative
    # increment first seen Thursday may span both sessions and is not recorded with a guessed date.
    h = _aligned_multi_share(tmp_path, monkeypatch)
    _two_session_validity(h, monkeypatch)
    parent = h.parent()
    h.gateway.fill_attached(parent.broker_order_id, quantity=1, price="40.00")
    h.clock.now = IN_SESSION
    h.manage()
    h.gateway.close_session()
    h.gateway.fill_attached(parent.broker_order_id, quantity=2, price="50.00")
    h.clock.now = IN_SESSION + timedelta(days=1)
    h.manage()
    assert [row["quantity"] for row in _parent_fills(h)] == ["1"]
    statuses = {row["status"] for row in h.conn.execute("SELECT status FROM paper_external_reconciliations")}
    assert manager.STATUS_FILL_TIME_UNRECOVERABLE in statuses


def test_a_multi_share_fill_within_the_submission_session_is_recorded(tmp_path, monkeypatch):
    h = _aligned_multi_share(tmp_path, monkeypatch)
    parent = h.parent()
    h.gateway.fill_attached(parent.broker_order_id, quantity=1, price="40.00")
    h.gateway.fill_attached(parent.broker_order_id, quantity=2, price="50.00")
    h.clock.now = AFTER_CLOSE
    h.manage()
    (row,) = _parent_fills(h)
    assert row["quantity"] == "3"
    assert manager._session_of(manager._parse_ts(row["filled_at"])) == WEDNESDAY


# ---- sizing setting changed after submission --------------------------------------------------------


@pytest.mark.parametrize("submitted_one_share", [True, False])
def test_entries_stay_managed_after_the_one_share_setting_changes(tmp_path, monkeypatch, submitted_one_share):
    # The entry's identity (and client order id) includes the quantity it was submitted with; rebuilding it from
    # the current setting would stop its stop, coverage and exit from being managed.
    h = Harness(tmp_path, monkeypatch, one_share=submitted_one_share)
    seed_intent(h.conn)                                        # a 3-share intent
    h.submit()
    parent = h.parent()
    submitted = parent.quantity
    assert submitted == (1 if submitted_one_share else 3)
    h.gateway.fill_attached(parent.broker_order_id, quantity=submitted, price="50.00")
    h.clock.now = IN_SESSION
    h.config = paper_config(one_share=not submitted_one_share)
    (managed,) = h.manage()["results"]
    assert managed["status"] == "OK" and managed["held"] == submitted == managed["covered"]
    assert manager.STATUS_MANAGER_FAULT not in {
        row["status"] for row in h.conn.execute("SELECT status FROM paper_external_reconciliations")}
    assert h.exit()["exit"] == "WORKING"
    (sell,) = h.orders("MARKET")
    assert sell.quantity == submitted


def test_an_unknown_entry_identity_is_still_refused(tmp_path, monkeypatch):
    h = Harness(tmp_path, monkeypatch)
    seed_intent(h.conn)
    with pytest.raises(manager.eb.ExternalPaperError) as excinfo:
        manager._plan_for(h.conn, config=h.config, strategy_config=h.strategy, book_id=BOOK,
                          entry_client_id="vsa-baseline-e-not-a-derived-id", intent_id="intent-1")
    assert excinfo.value.code == "FROZEN_INTENT_MISMATCH"


# ---- OTO read-back must show a protecting leg ------------------------------------------------------


class _Order:
    def __init__(self, quantity, filled, tif="GTC"):
        self.quantity, self.filled_quantity, self.time_in_force = quantity, filled, tif


@pytest.mark.parametrize("parent, leg, protects", [
    ((3, 0), (3, 0, "GTC"), True),
    ((3, 0), (3, 0, "DAY"), False),      # a DAY stop does not survive the close
    ((3, 0), (1, 0, "GTC"), False),      # undersized before any fill
    ((3, 2), (2, 0, "GTC"), True),       # covers every filled share
    ((3, 2), (1, 0, "GTC"), False),      # leaves a filled share unprotected
])
def test_leg_protects_parent(parent, leg, protects):
    assert leg_protects_parent(_Order(*parent), _Order(leg[0], leg[1], leg[2])) is protects


def _tamper_leg(h, monkeypatch, **fields):
    real = h.gateway.submit_oto_order

    def tampered(request):
        real(request)
        for leg_id in h.parent().leg_ids:
            for name, value in fields.items():
                setattr(h.gateway._attached[leg_id], name, value)
        return h.gateway._payload(h.parent())

    monkeypatch.setattr(h.gateway, "submit_oto_order", tampered)


def test_an_oto_read_back_with_a_day_leg_is_not_acknowledged(h, monkeypatch):
    _tamper_leg(h, monkeypatch, time_in_force="DAY")
    result = h.submit()
    # The runtime reports the outcome unknown; the manager's lookup then refuses the tree.
    assert result["status"] == "MISMATCH" and "stop leg is not GTC" in result["problems"]


def test_an_oto_read_back_with_an_undersized_leg_is_not_acknowledged(tmp_path, monkeypatch):
    h = Harness(tmp_path, monkeypatch, one_share=False)
    seed_intent(h.conn)
    _tamper_leg(h, monkeypatch, quantity=1)
    result = h.submit()
    assert result["status"] == "MISMATCH"
    assert "stop leg does not cover the entry quantity" in result["problems"]


def test_manager_tree_check_flags_an_undersized_leg():
    plan = manager.EntryPlan(
        intent={"symbol": "VOLA"}, client_order_id="c", payload_hash="h", quantity=3,
        limit_price=manager.Decimal("50.12"), stop_price=manager.Decimal("45.01"),
        signal_session=None, entry_session=None, last_valid_session=None,  # type: ignore[arg-type]
    )
    leg = {"broker_state": "new", "stop_price": "45.01", "time_in_force": "GTC", "quantity": 1,
           "filled_quantity": 0}
    order = {"client_order_id": "c", "order_class": "OTO", "order_type": "LIMIT", "side": "BUY",
             "time_in_force": "GTC", "symbol": "VOLA", "quantity": 3, "filled_quantity": 0,
             "limit_price": "50.12", "legs": [leg]}
    assert "stop leg does not cover the entry quantity" in manager._check_entry_tree(order, plan)
    assert manager._check_entry_tree({**order, "legs": [{**leg, "quantity": 3}]}, plan) == []
