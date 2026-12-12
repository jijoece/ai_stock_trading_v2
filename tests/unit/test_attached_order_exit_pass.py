"""The volatile_swing attached-order exit pass and the manual-flow guard (docs/volatile-swing-plan.md Step 6B).

The lifecycle records signal, time and manual exit decisions for a broker-held position; `run_attached_exits`
turns each into one A4 option 2 exit at the broker. Same in-process paper runtime as
`test_attached_order_manager.py`.
"""
from __future__ import annotations

import json
from datetime import timedelta
from decimal import Decimal

import pytest

from tests.unit.test_attached_order_manager import AFTER_CLOSE, BOOK, IN_SESSION, PRE_OPEN, Harness, seed_intent
from trading_research.paper_books import attached_order_manager as manager
from trading_research.paper_books import external_broker as eb
from trading_research.storage import paper_books_repositories as repo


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
    h.manage()  # records the fill and applies it to the ledger


def _decide(h, decision: str, as_of, decision_id: str = "exit-1", symbol: str = "VOLA") -> None:
    h.conn.execute(
        "INSERT INTO paper_book_exit_decisions (exit_decision_id, book_id, symbol, as_of, decision, quantity, "
        "reference_price, reasons_json, policy_version, created_at) VALUES (?, ?, ?, ?, ?, '1', '51', ?, 'v', ?)",
        (decision_id, BOOK, symbol, as_of.isoformat(), decision, json.dumps([decision]), as_of.isoformat()),
    )
    h.conn.commit()


def _exits(h):
    return manager.run_attached_exits(h.conn, **h.kwargs())["results"]


def test_a_signal_exit_decision_cancels_the_stop_and_sells_at_the_broker(h):
    _filled(h)
    _decide(h, "EXIT_SIGNAL", AFTER_CLOSE)
    h.clock.now = IN_SESSION + timedelta(days=1)
    (result,) = _exits(h)
    assert (result["exit_reason"], result["exit"]) == ("SIGNAL_EXIT", "WORKING")
    assert h.leg().state == "canceled"
    (sell,) = h.orders("MARKET")
    assert sell.quantity == 1
    h.gateway.fill_attached(sell.broker_order_id, quantity=1, price="51.00")
    h.manage()
    assert Decimal(repo.load_position(h.conn, BOOK, "VOLA")["quantity"]) == 0  # type: ignore[index]
    assert _exits(h) == [], "nothing held: no further exit"


@pytest.mark.parametrize("decision, reason", [
    ("SIGNAL_EXIT_PENDING", "SIGNAL_EXIT"), ("TIME_STOP_PENDING", "TIME_STOP"),
])
def test_a_pending_decision_sells_at_the_next_open_as_the_backtest_does(h, decision, reason):
    # The lifecycle records these on the close before the backtest's exit session; acting on them then puts the
    # broker exit at the same open, not a session later.
    _filled(h)
    _decide(h, decision, AFTER_CLOSE)
    h.clock.now = IN_SESSION + timedelta(days=1)
    (result,) = _exits(h)
    assert (result["exit_reason"], result["exit"]) == (reason, "WORKING")
    assert len(h.orders("MARKET")) == 1


def test_each_decision_starts_at_most_one_attempt(h):
    _filled(h)
    _decide(h, "EXIT_MAX_HOLDING_PERIOD", AFTER_CLOSE)
    h.clock.now = IN_SESSION + timedelta(days=1)
    assert _exits(h)[0]["exit_reason"] == "TIME_STOP"
    (again,) = _exits(h)
    assert again["exit"] == "ALREADY_ATTEMPTED"
    assert len(h.orders("MARKET")) == 1


def test_a_failed_exit_is_retried_only_by_a_later_decision(h):
    _filled(h)
    _decide(h, "EXIT_SIGNAL", AFTER_CLOSE)
    h.clock.now = IN_SESSION + timedelta(days=1)
    h.gateway.inject_fault("submit_exit", "reject")
    assert _exits(h)[0]["exit"] == "FAILED_STOP_REPLACED"
    assert _exits(h)[0]["exit"] == "ALREADY_ATTEMPTED"
    assert h.orders("MARKET") == []
    _decide(h, "EXIT_SIGNAL", AFTER_CLOSE + timedelta(days=1), decision_id="exit-2")
    h.clock.now = IN_SESSION + timedelta(days=2)
    (retry,) = _exits(h)
    assert retry["exit_decision_id"] == "exit-2" and retry["exit"] == "WORKING"


def test_an_overlapping_pass_does_not_retry_a_decision_another_pass_already_attempted(h):
    # Two passes both see no attempt for the decision; the first takes the lease, its SELL is rejected and the stop
    # re-placed. The second then reaches `request_attached_exit` with the same decision: the check under the lease
    # must refuse it, or it would take the re-placed stop down again for a retry the decision never allowed.
    _filled(h)
    _decide(h, "EXIT_SIGNAL", AFTER_CLOSE)
    h.clock.now = IN_SESSION + timedelta(days=1)
    h.gateway.inject_fault("submit_exit", "reject")
    assert _exits(h)[0]["exit"] == "FAILED_STOP_REPLACED"
    legs_before = len(h.orders())
    late = manager.request_attached_exit(h.conn, paper_order_intent_id="intent-1", exit_reason="SIGNAL_EXIT",
                                         exit_decision_id="exit-1", **h.kwargs())
    assert late == {"exit": "ALREADY_ATTEMPTED"}
    assert h.orders("MARKET") == []
    assert len(h.orders()) == legs_before, "no stop cancelled or order sent"


def test_stop_decisions_and_decisions_before_the_fill_are_left_alone(h):
    _decide(h, "EXIT_SIGNAL", PRE_OPEN - timedelta(days=1), decision_id="stale")
    _filled(h)
    _decide(h, "EXIT_STOP_LOSS", AFTER_CLOSE, decision_id="stop")
    h.clock.now = IN_SESSION + timedelta(days=1)
    assert _exits(h) == []
    assert h.leg().state == "new", "the broker stop keeps resting"


def test_a_manual_request_becomes_an_operator_exit(h):
    _filled(h)
    _decide(h, "EXIT_MANUAL_REQUEST", AFTER_CLOSE)
    h.clock.now = IN_SESSION + timedelta(days=1)
    assert _exits(h)[0]["exit_reason"] == "OPERATOR_EXIT"


def test_the_exit_pass_runs_in_the_regular_session_only(h):
    _filled(h)
    _decide(h, "EXIT_SIGNAL", AFTER_CLOSE)
    h.clock.now = AFTER_CLOSE + timedelta(hours=1)
    with pytest.raises(eb.ExternalPaperError) as exc:
        _exits(h)
    assert exc.value.code == "OUTSIDE_REGULAR_SESSION"
    assert h.leg().state == "new"


def test_the_exit_pass_is_behind_the_gate(h, monkeypatch):
    monkeypatch.setattr(manager, "LOCAL_LEDGER_FILL_BRIDGE_AVAILABLE", False)
    h.clock.now = IN_SESSION
    with pytest.raises(eb.ExternalPaperError) as exc:
        _exits(h)
    assert exc.value.code == "ATTACHED_ORDERS_GATE_CLOSED"


def test_the_manual_order_flow_refuses_an_attached_book(h):
    for action in (
        lambda: eb.preview_external_paper_order(h.conn, book_id=BOOK, paper_order_intent_id="intent-1",
                                                operator="op", runtime=h.client, config=h.config, clock=h.clock),
        lambda: eb.submit_external_paper_order(h.conn, book_id=BOOK, paper_order_intent_id="intent-1",
                                               preview_id="any", operator="op", reason="manual", runtime=h.client,
                                               config=h.config, clock=h.clock),
    ):
        with pytest.raises(eb.ExternalPaperError) as exc:
            action()
        assert exc.value.code == "ATTACHED_BOOK_MANUAL_ORDER_REFUSED"
    assert h.orders() == []
