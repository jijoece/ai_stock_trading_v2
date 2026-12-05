"""D19 soak report for the volatile_swing paper book (docs/volatile-swing-plan.md Step 6B, stage 7). Read-only;
no network or credentials."""
from __future__ import annotations

import json
import sqlite3
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

import pytest

from tests.unit.test_attached_order_manager import BOOK, IN_SESSION, Harness, seed_intent
from trading_research.evaluation.market_calendar import add_trading_days
from trading_research.forward_testing import volatile_swing_soak as soak
from trading_research.paper_books import attached_order_manager as manager
from trading_research.paper_books import cash_ledger
from trading_research.storage.database import connect


def criterion(report, name):
    return next(item for item in report["criteria"] if item["name"] == name)


# ---- end to end through the order manager ------------------------------------------------------------


@pytest.fixture
def traded(tmp_path, monkeypatch):
    """One closed round trip by stop and one by a signal exit, both recorded by the manager."""
    h = Harness(tmp_path, monkeypatch)
    seed_intent(h.conn)
    seed_intent(h.conn, "intent-2", symbol="SWNG", limit="20.00", stop="18.00")
    h.submit()
    h.submit("intent-2")
    parents = sorted((o for o in h.gateway._attached.values() if o.order_class == "OTO" and o.leg_ids),
                     key=lambda o: o.symbol)
    swng, vola = parents
    h.gateway.fill_attached(vola.broker_order_id, quantity=1, price="50.00")    # limit 50.12: better than limit
    h.gateway.fill_attached(swng.broker_order_id, quantity=1, price="20.00")
    h.clock.now = IN_SESSION
    h.manage()
    h.gateway.trigger_stop(h.gateway._attached[vola.leg_ids[-1]].broker_order_id, price="44.92")  # stop 45.01
    h.exit(intent_id="intent-2")
    (sell,) = [o for o in h.gateway._attached.values() if o.order_type == "MARKET"]
    h.gateway.fill_attached(sell.broker_order_id, quantity=1, price="20.97")
    h.exit(intent_id="intent-2")
    h.manage()
    manager.reconcile_attached_orders(h.conn, **h.kwargs())
    yield h
    h.conn.close()


def test_report_classifies_fills_and_measures_slippage_against_the_engine_reference(traded):
    session = IN_SESSION.date()
    opens = {("SWNG", session): Decimal("21.00"), ("VOLA", session): Decimal("51.00")}
    report = soak.build_soak_report(traded.conn, book_id=BOOK, opens=opens)
    by_kind = {(fill["symbol"], fill["kind"]): fill for fill in report["fills"]}
    assert set(by_kind) == {("VOLA", "ENTRY"), ("VOLA", "STOP"), ("SWNG", "ENTRY"), ("SWNG", "EXIT")}
    vola_entry = by_kind[("VOLA", "ENTRY")]
    assert vola_entry["reference_price"] == "50.12" and Decimal(vola_entry["adverse_slippage_bps"]) < 0
    stop = by_kind[("VOLA", "STOP")]
    # Stop 45.0050 is placed at 45.01 (never looser); 9 cents below it is 20.00 bps, inside the 2x allowance.
    assert (stop["reference_price"], stop["adverse_slippage_bps"], stop["allowance_bps"]) == ("45.01", "20.00", "20")
    assert stop["within_allowance"] is True
    exit_fill = by_kind[("SWNG", "EXIT")]
    assert (exit_fill["reference_price"], exit_fill["adverse_slippage_bps"]) == ("21.00", "14.29")
    assert exit_fill["within_allowance"] is False
    assert report["round_trips"]["closed"] == 2
    pnls = sorted(Decimal(trip["pnl_usd"]) for trip in report["trips"])
    assert pnls == [Decimal("-5.08"), Decimal("0.97")]
    assert criterion(report, "expectancy")["value"] == "-2.06"
    assert report["d19"] == "FAIL"


def test_market_exit_without_a_session_open_fails_closed(traded):
    report = soak.build_soak_report(traded.conn, book_id=BOOK)
    slippage = criterion(report, "slippage_within_assumption")
    # Every fill (entries and the stop included) needs its session open; none is referenced without one.
    assert slippage["passed"] is False and slippage["value"]["unreferenced_fills"] == 4
    assert any("no reference price" in reason for reason in slippage["reasons"])


def test_entry_and_stop_fills_without_a_session_open_are_unreferenced_not_measured_at_the_level(traded):
    session = IN_SESSION.date()
    report = soak.build_soak_report(traded.conn, book_id=BOOK, opens={("SWNG", session): Decimal("21.00")})
    by_kind = {(fill["symbol"], fill["kind"]): fill for fill in report["fills"]}
    for key in (("VOLA", "ENTRY"), ("VOLA", "STOP")):
        assert by_kind[key]["reference_price"] is None and by_kind[key]["adverse_slippage_bps"] is None
    slippage = criterion(report, "slippage_within_assumption")
    assert slippage["passed"] is False and slippage["value"]["unreferenced_fills"] == 2


def test_report_is_read_only(traded, tmp_path):
    path = tmp_path / "vs.sqlite3"
    before = traded.conn.total_changes
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    soak.build_soak_report(conn, book_id=BOOK)
    with pytest.raises(sqlite3.OperationalError):
        conn.execute("INSERT INTO paper_external_broker_fills (external_fill_id) VALUES ('x')")
    conn.close()
    assert traded.conn.total_changes == before


# ---- D19 thresholds on synthetic evidence ------------------------------------------------------------


def seed_round_trips(conn, count: int, *, start: date, exit_price: str, open_price: str = "10.00",
                     exit_fill_price: str | None = None) -> dict:
    cash_ledger.open_book(conn, book_id=BOOK, starting_cash_usd=Decimal("25000"), config_hash="cfg",
                          clock=lambda: datetime(2027, 1, 1, tzinfo=timezone.utc))
    opens = {}
    session = start
    for index in range(count):
        entry_id, intent_id = f"vsa-baseline-e-{index:032d}", f"intent-{index}"
        exit_id = f"vsa-baseline-x-{index:032d}"
        conn.execute(
            "INSERT INTO paper_external_order_events (external_order_event_id, external_order_scope_id, book_id, "
            "paper_order_intent_id, client_order_id, account_fingerprint, previous_state, new_state, payload_hash, "
            "quantity, limit_price, operator, reason, created_at, policy_version, config_hash, scope_sequence) "
            "VALUES (?, ?, ?, ?, ?, 'acct_x', 'NONE', 'PREVIEWED', 'h', '1', '10.00', 'op', 'r', ?, 'p', 'c', 1)",
            (f"ev-{index}", entry_id, BOOK, intent_id, entry_id, session.isoformat()),
        )
        exit_session = add_trading_days(session, 2)
        for client_id, side, price, day in ((entry_id, "BUY", "10.00", session),
                                             (exit_id, "SELL", exit_fill_price or exit_price, exit_session)):
            filled_at = datetime(day.year, day.month, day.day, 15, 0, tzinfo=timezone.utc).isoformat()
            conn.execute(
                "INSERT INTO paper_external_broker_fills VALUES (?, ?, ?, ?, ?, 'acct_x', 'AAA', ?, '1', ?, ?, 'h', ?)",
                (f"f-{index}-{side}", BOOK, intent_id, client_id, f"b-{index}-{side}", side, price, filled_at,
                 filled_at),
            )
        opens[("AAA", session)] = Decimal(open_price)
        opens[("AAA", exit_session)] = Decimal(exit_price)
        session = add_trading_days(session, 3)
    conn.commit()
    return opens


def test_d19_passes_with_three_months_thirty_trips_slippage_inside_and_non_negative_expectancy(tmp_path):
    conn = connect(tmp_path / "soak.sqlite3")
    opens = seed_round_trips(conn, 31, start=date(2027, 1, 4), exit_price="10.20", exit_fill_price="10.19")
    report = soak.build_soak_report(conn, book_id=BOOK, opens=opens)
    assert report["round_trips"]["closed"] == 31
    assert [item["passed"] for item in report["criteria"]] == [True, True, True, True, True]
    assert criterion(report, "slippage_within_assumption")["value"]["entry_exit_mean_bps"] == "4.90"
    assert report["d19"] == "PASS"
    json.dumps(report)  # serialisable


@pytest.mark.parametrize("count, start, exit_price, fill, failing", [
    (29, date(2027, 1, 4), "10.20", "10.19", "round_trips"),
    (31, date(2027, 1, 4), "9.90", "9.90", "expectancy"),
    (31, date(2027, 1, 4), "10.20", "10.15", "slippage_within_assumption"),
])
def test_d19_fails_on_each_criterion(tmp_path, count, start, exit_price, fill, failing):
    conn = connect(tmp_path / "soak.sqlite3")
    opens = seed_round_trips(conn, count, start=start, exit_price=exit_price, exit_fill_price=fill)
    report = soak.build_soak_report(conn, book_id=BOOK, opens=opens)
    assert [item["name"] for item in report["criteria"] if not item["passed"]] == [failing]
    assert report["d19"] == "FAIL"


def test_d19_fails_when_the_snapshot_omits_entry_opens_even_if_exits_are_covered(tmp_path):
    conn = connect(tmp_path / "soak.sqlite3")
    opens = seed_round_trips(conn, 31, start=date(2027, 1, 4), exit_price="10.20", exit_fill_price="10.19",
                             open_price="9.00")  # gap-down entries: the engine's reference is the 9.00 open
    complete = soak.build_soak_report(conn, book_id=BOOK, opens=opens)
    assert criterion(complete, "slippage_within_assumption")["passed"] is False
    exits_only = {key: value for key, value in opens.items() if value != Decimal("9.00")}
    partial = soak.build_soak_report(conn, book_id=BOOK, opens=exits_only)
    slippage = criterion(partial, "slippage_within_assumption")
    assert slippage["passed"] is False and slippage["value"]["unreferenced_fills"] == 31
    assert partial["d19"] == "FAIL"


def test_d19_needs_three_calendar_months(tmp_path):
    conn = connect(tmp_path / "soak.sqlite3")
    opens = seed_round_trips(conn, 30, start=date(2027, 1, 4), exit_price="10.20", exit_fill_price="10.20")
    # 30 trips three sessions apart span about 4.3 months; keep only the fills of the first two months.
    cutoff = (date(2027, 1, 4) + timedelta(days=60)).isoformat()
    conn.execute("DROP TRIGGER trg_paper_external_fills_no_delete")
    conn.execute("DELETE FROM paper_external_broker_fills WHERE filled_at > ?", (cutoff,))
    report = soak.build_soak_report(conn, book_id=BOOK, opens=opens)
    assert criterion(report, "calendar_span")["passed"] is False
    assert report["d19"] == "FAIL"


def test_d19_fails_while_any_broker_fill_could_not_be_recorded(tmp_path):
    conn = connect(tmp_path / "soak.sqlite3")
    opens = seed_round_trips(conn, 31, start=date(2027, 1, 4), exit_price="10.20", exit_fill_price="10.19")
    assert soak.build_soak_report(conn, book_id=BOOK, opens=opens)["d19"] == "PASS"
    details = {"orders": [{"broker_order_id": "b-lost", "client_order_id": "vsa-baseline-e-lost",
                           "broker_state": "canceled", "unrecorded_quantity": "1"}]}
    for stamp in ("2027-05-01T15:00:00+00:00", "2027-05-02T15:00:00+00:00"):   # re-recorded on every pass
        conn.execute(
            "INSERT INTO paper_external_reconciliations VALUES (?, ?, NULL, 'vsa-baseline-e-lost', 'acct_x', ?, ?, ?, "
            "1, ?, 'p', 'c')",
            (f"rec-{stamp}", BOOK, manager.STATUS_FILL_TIME_UNRECOVERABLE,
             json.dumps([manager.STATUS_FILL_TIME_UNRECOVERABLE]), json.dumps(details), stamp),
        )
    conn.commit()
    report = soak.build_soak_report(conn, book_id=BOOK, opens=opens)
    evidence = criterion(report, "fill_evidence_complete")
    assert evidence["passed"] is False and evidence["value"] == {"unrecoverable_fills": 1}
    assert report["d19"] == "FAIL"


@pytest.mark.parametrize("adjustment, accepted", [("raw", True), ("split", False), ("all", False)])
def test_only_unadjusted_snapshots_price_paper_fills(monkeypatch, tmp_path, adjustment, accepted):
    from types import SimpleNamespace

    from trading_research.backtesting import alpaca_history

    bar = SimpleNamespace(session_date=date(2027, 3, 3), open=Decimal("10.00"))
    fake = SimpleNamespace(adjustment=adjustment, bars_by_symbol={"AAA": (bar,)})
    monkeypatch.setattr(alpaca_history, "read_snapshot", lambda path: fake)
    if accepted:
        assert soak.opens_from_snapshot(tmp_path / "s.json") == {("AAA", date(2027, 3, 3)): Decimal("10.00")}
    else:
        with pytest.raises(ValueError, match="use raw bars"):
            soak.opens_from_snapshot(tmp_path / "s.json")


def test_add_months_clamps_month_ends():
    assert soak._add_months(date(2027, 11, 30), 3) == date(2028, 2, 29)
    assert soak._add_months(date(2027, 1, 4), 3) == date(2027, 4, 4)


def test_report_module_reads_no_broker_runtime_or_model_code():
    import ast
    from pathlib import Path

    names = []
    for node in ast.walk(ast.parse(Path(soak.__file__).read_text())):
        if isinstance(node, ast.ImportFrom):
            names.append(node.module or "")
        elif isinstance(node, ast.Import):
            names.extend(alias.name for alias in node.names)
    assert not [name for name in names if any(word in name for word in (
        "runtime", "llm", "anthropic", "openai", "claude", "lumibot", "alpaca_trade", "external_broker"))]
