"""Broker fills of the volatile_swing attached orders reach the local paper-book ledger
(docs/volatile-swing-plan.md Step 6B, "broker fills are not applied to the local book ledger").

Same in-process paper runtime and deterministic gateway as `test_attached_order_manager.py`.
"""
from __future__ import annotations

from datetime import timedelta
from decimal import Decimal

import pytest

from tests.unit.test_attached_order_manager import BOOK, IN_SESSION, SIGNAL_CLOSE, Harness, seed_intent
from trading_research.paper_books import attached_order_manager as manager
from trading_research.paper_books import cash_ledger
from trading_research.storage import paper_books_repositories as repo

STARTING_CASH = Decimal("25000")
INTENT_NOTIONAL = Decimal("3") * Decimal("50.1234")


def _reserve(h, intent_id="intent-1", notional=INTENT_NOTIONAL):
    # The strategy bridge reserves the intent's full notional when it creates the intent.
    cash_ledger.reserve_for_order(h.conn, BOOK, intent_id, notional, SIGNAL_CLOSE)


@pytest.fixture
def h(tmp_path, monkeypatch):
    harness = Harness(tmp_path, monkeypatch)
    seed_intent(harness.conn)
    _reserve(harness)
    yield harness
    harness.conn.close()


def _position(h, symbol="VOLA") -> dict:
    position = repo.load_position(h.conn, BOOK, symbol)
    assert position is not None, f"no local position for {symbol}"
    return position


def _no_position(h, symbol="VOLA") -> bool:
    return repo.load_position(h.conn, BOOK, symbol) is None


def _local_fills(h):
    return h.conn.execute(
        "SELECT side, fill_quantity, fill_price, paper_order_intent_id FROM paper_book_fills WHERE book_id = ?"
        " ORDER BY fill_timestamp, side", (BOOK,),
    ).fetchall()


def _filled(h, price="50.00"):
    h.submit()
    h.gateway.fill_attached(h.parent().broker_order_id, quantity=1, price=price)
    h.clock.now = IN_SESSION
    h.manage()


def test_entry_fill_opens_a_local_position_at_the_broker_price_and_settles_cash(h):
    _filled(h)
    position = _position(h)
    assert Decimal(position["quantity"]) == 1 and Decimal(position["average_cost_usd"]) == Decimal("50.00")
    assert cash_ledger.settled_cash(h.conn, BOOK) == STARTING_CASH - Decimal("50.00")
    ((side, quantity, price, intent_id),) = _local_fills(h)
    assert (side, Decimal(quantity), Decimal(price), intent_id) == ("BUY", 1, Decimal("50.00"), "intent-1")


def test_a_one_share_entry_releases_the_rest_of_the_intents_reservation(h):
    assert cash_ledger.reserved_cash(h.conn, BOOK) == INTENT_NOTIONAL
    _filled(h)
    assert cash_ledger.remaining_buy_reservation(h.conn, BOOK, "intent-1") == 0
    assert cash_ledger.available_cash(h.conn, BOOK) == STARTING_CASH - Decimal("50.00")


def test_an_entry_cancelled_unfilled_releases_its_whole_reservation(h):
    h.submit()
    h.clock.now = IN_SESSION + timedelta(days=7)   # past the validity window
    h.manage()
    assert h.parent().state == "canceled"
    assert cash_ledger.remaining_buy_reservation(h.conn, BOOK, "intent-1") == 0
    assert cash_ledger.available_cash(h.conn, BOOK) == STARTING_CASH
    assert _no_position(h)


def test_a_broker_stop_fill_closes_the_local_position_and_books_the_loss(h):
    _filled(h)
    h.gateway.trigger_stop(h.leg().broker_order_id, price="45.00")
    h.manage()
    position = _position(h)
    assert Decimal(position["quantity"]) == 0
    assert Decimal(position["realized_pnl_usd"]) == Decimal("-5.00")
    assert cash_ledger.settled_cash(h.conn, BOOK) == STARTING_CASH - Decimal("5.00")
    assert [row["side"] for row in _local_fills(h)] == ["BUY", "SELL"]


def test_an_exit_fill_closes_the_local_position(h):
    _filled(h)
    h.exit()
    (sell,) = h.orders("MARKET")
    h.gateway.fill_attached(sell.broker_order_id, quantity=1, price="51.00")
    assert h.exit()["exit"] == "FILLED"
    h.manage()
    assert Decimal(_position(h)["quantity"]) == 0
    assert cash_ledger.settled_cash(h.conn, BOOK) == STARTING_CASH + Decimal("1.00")


def test_repeated_passes_never_apply_a_fill_twice(h):
    _filled(h)
    for _ in range(3):
        h.manage()
        manager.reconcile_attached_orders(h.conn, **h.kwargs())
    assert len(_local_fills(h)) == 1
    assert Decimal(_position(h)["quantity"]) == 1
    assert cash_ledger.settled_cash(h.conn, BOOK) == STARTING_CASH - Decimal("50.00")


def test_reconciliation_passes_when_broker_tracked_and_ledger_agree(h):
    _filled(h)
    report = manager.reconcile_attached_orders(h.conn, **h.kwargs())
    assert report["consistent"] is True


def test_reconciliation_flags_a_ledger_that_disagrees_with_the_broker(h):
    _filled(h)
    # A local position the broker does not hold (as if a fill were applied twice or by hand).
    h.conn.execute("UPDATE paper_book_positions SET quantity = '2', available_quantity = '2' "
                   "WHERE book_id = ? AND symbol = 'VOLA'", (BOOK,))
    h.conn.commit()
    report = manager.reconcile_attached_orders(h.conn, **h.kwargs())
    assert report["consistent"] is False
    (book_scope,) = [s for s in report["scopes"] if s["client_order_id"] == manager.book_reconcile_scope(BOOK)]
    assert book_scope["status"] == "POSITION_MISMATCH" and "ledger 2" in book_scope["problems"][0]
    assert h.blocked()


def test_a_sell_the_ledger_cannot_cover_is_not_recorded_and_halts_entries(tmp_path, monkeypatch):
    # The BUY's execution time is lost (filled on one session, cancelled on the next), so it never reaches the
    # ledger; the stop fill that follows must not drive the local position short.
    h = Harness(tmp_path, monkeypatch, one_share=False)
    seed_intent(h.conn)
    h.submit()
    parent = h.parent()
    h.gateway.fill_attached(parent.broker_order_id, quantity=1, price="50.00")
    h.gateway.close_session()
    h.gateway.cancel_attached_order(parent.broker_order_id)
    h.clock.now = IN_SESSION + timedelta(days=1)
    h.manage()
    assert _no_position(h), "the untimed BUY is not applied"
    h.gateway.trigger_stop(h.leg().broker_order_id, price="45.00")
    (result,) = h.manage()["results"]
    assert result["status"] != manager.STATUS_MANAGER_FAULT, "coverage management still ran"
    assert _local_fills(h) == []
    assert h.conn.execute("SELECT COUNT(*) FROM paper_external_broker_fills").fetchone()[0] == 0
    statuses = {row["status"] for row in h.conn.execute("SELECT status FROM paper_external_reconciliations")}
    assert manager.STATUS_LEDGER_MISMATCH in statuses
    assert h.blocked()
