"""`volatile-swing-attached` and `run_attached_pass` (docs/volatile-swing-plan.md Step 6B).

The CLI refuses without `--confirm-paper-orders` and checks the manager's gate before it starts the credentialed
runtime child; the passes run against the in-process paper runtime of `test_attached_order_manager.py`.
"""
from __future__ import annotations

from datetime import timedelta

import pytest

from tests.unit.test_attached_order_manager import AFTER_CLOSE, IN_SESSION, Harness, seed_intent
from trading_research import cli
from trading_research.paper_books import attached_order_manager as manager
from trading_research.paper_books import external_broker as eb


def _never_started():
    raise AssertionError("the runtime child must not start")


def test_every_pass_needs_the_paper_order_confirmation(tmp_path):
    for pass_name in manager.ATTACHED_PASSES:
        outcome = cli.volatile_swing_attached_cli(
            tmp_path / "vs.sqlite3", pass_name=pass_name, operator="op", confirm_paper_orders=False,
            strategy_config=None, paper_books_config=None, runtime_factory=_never_started,
        )
        assert outcome["error"]["code"] == "CONFIRMATION_REQUIRED"


def test_the_committed_configuration_keeps_the_gate_closed_and_never_starts_the_runtime(tmp_path):
    outcome = cli.volatile_swing_attached_cli(
        tmp_path / "vs.sqlite3", pass_name="manage", operator="op", confirm_paper_orders=True,
        strategy_config=None, paper_books_config=None, runtime_factory=_never_started,
    )
    assert outcome["error"]["code"] == "ATTACHED_ORDERS_GATE_CLOSED"
    reasons = " | ".join(outcome["error"]["reasons"])
    for needle in ("attached_orders.enabled is false", "not 'paper'", "overnight GTC evidence"):
        assert needle in reasons
    assert "local paper-book ledger" not in reasons, "the ledger fill bridge exists"


def test_the_command_line_refuses_without_confirmation(tmp_path, capsys):
    code = cli.main(["volatile-swing-attached", "submit", "--operator", "op", "--db", str(tmp_path / "vs.sqlite3")])
    assert code == 2
    assert "CONFIRMATION_REQUIRED" in capsys.readouterr().out


def test_the_passes_run_in_the_d17_order(tmp_path, monkeypatch):
    h = Harness(tmp_path, monkeypatch)
    seed_intent(h.conn)

    def run(pass_name):
        return manager.run_attached_pass(h.conn, pass_name=pass_name, runtime=h.client, config=h.config,
                                         strategy_config=h.strategy, repo_root=h.root, operator="op",
                                         clock=h.clock)

    (submitted,) = run("submit")["results"]
    assert submitted["status"] == eb.STATE_SUBMITTED
    h.gateway.fill_attached(h.parent().broker_order_id, quantity=1, price="50.00")
    h.clock.now = IN_SESSION
    assert run("exits")["results"] == []
    (managed,) = run("manage")["results"]
    assert managed["status"] == "OK" and managed["held"] == 1
    assert run("reconcile")["consistent"] is True
    h.clock.now = AFTER_CLOSE + timedelta(hours=1)
    with pytest.raises(eb.ExternalPaperError) as exc:
        run("exits")
    assert exc.value.code == "OUTSIDE_REGULAR_SESSION"
    with pytest.raises(eb.ExternalPaperError) as invalid:
        run("liquidate")
    assert invalid.value.code == "PASS_INVALID"
    h.conn.close()
