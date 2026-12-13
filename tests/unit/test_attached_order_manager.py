"""volatile_swing broker-held stop order manager (docs/volatile-swing-plan.md Step 6B.2).

Driven end to end against the isolated runtime's real dispatcher and its
deterministic gateway (`paper_runtime/src/trading_paper_runtime`), in process,
over the paper-runtime.v3 JSON-lines wire through `AttachedOrderRuntimeClient`.
No network, no credentials, no subprocess.
"""
from __future__ import annotations

import ast
import json
import queue
import sys
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "paper_runtime" / "src"))

# The dispatcher probes `import lumibot` for its health payload. Keep the SDK
# out of the main test process: the probe sees ImportError, as in the child
# without LumiBot installed.
_lumibot_absent = "lumibot" not in sys.modules
if _lumibot_absent:
    sys.modules["lumibot"] = None  # type: ignore[assignment]
from trading_paper_runtime import deterministic_gateway as det_module  # noqa: E402
from trading_paper_runtime import dispatcher as dispatcher_module  # noqa: E402

if _lumibot_absent:
    del sys.modules["lumibot"]
from trading_paper_runtime.configuration import RuntimeConfiguration  # noqa: E402
from trading_paper_runtime.dispatcher import Dispatcher  # noqa: E402
from trading_paper_runtime.errors import RuntimeOperationError as ChildError  # noqa: E402
from trading_paper_runtime.protocol import (  # noqa: E402
    build_error_response, build_success_response, parse_request_line,
)

from trading_research.paper_books import attached_order_manager as manager  # noqa: E402
from trading_research.paper_books import cash_ledger, safety_pause  # noqa: E402
from trading_research.paper_books import external_broker as eb  # noqa: E402
from trading_research.paper_books.config import (  # noqa: E402
    AttachedOrdersSection, ExecutionSection, ExternalBrokerSection, PaperBookDefinition,
    PaperBooksConfiguration, PaperBooksConfigError, RiskSection, ScheduledIntegrationSection,
    ValuationSection, load_paper_books_config,
)
from trading_research.paper_books.models import PaperBookOrderIntent, PaperRiskDecision, RISK_APPROVED  # noqa: E402
from trading_research.paper_books.recurring_scheduler import ActivationState  # noqa: E402
from trading_research.runtime.client.attached_client import AttachedOrderRuntimeClient  # noqa: E402
from trading_research.storage import paper_books_repositories as repo  # noqa: E402
from trading_research.storage.database import connect  # noqa: E402
from trading_research.storage.shadow_alerts_repositories import list_alerts  # noqa: E402
from trading_research.storage.strategy_bridge_repositories import StrategyLink, insert_strategy_link  # noqa: E402
from trading_research.strategies.config import load_strategy_config  # noqa: E402

BOOK = "BASELINE"
SIGNAL_CLOSE = datetime(2027, 3, 2, 21, 0, tzinfo=timezone.utc)   # Tue 16:00 ET
PRE_OPEN = datetime(2027, 3, 3, 12, 0, tzinfo=timezone.utc)       # Wed 07:00 ET
IN_SESSION = datetime(2027, 3, 3, 15, 0, tzinfo=timezone.utc)     # Wed 10:00 ET
AFTER_CLOSE = datetime(2027, 3, 3, 21, 30, tzinfo=timezone.utc)   # Wed 16:30 ET


class Clock:
    def __init__(self, now: datetime) -> None:
        self.now = now

    def __call__(self) -> datetime:
        return self.now


class InProcessTransport:
    """The real paper-runtime dispatcher behind the client's transport seam.
    `lose_next[op]` applies the request but drops its response (a timeout)."""

    def __init__(self, dispatcher: Dispatcher) -> None:
        self.dispatcher = dispatcher
        self.responses: queue.Queue = queue.Queue()
        self.lose_next: set[str] = set()
        self.alive = True

    def write_line(self, line: str) -> None:
        request = parse_request_line(line)
        try:
            payload = self.dispatcher.handle(request)
            response = build_success_response(request, runtime_version="test", payload=payload)
        except ChildError as exc:
            response = build_error_response(request.request_id, request.operation, runtime_version="test",
                                            error=exc, protocol_version=request.protocol_version)
        if request.operation in self.lose_next:
            self.lose_next.discard(request.operation)
            return
        self.responses.put(response.to_json_line())

    def read_line(self, timeout: float):
        return self.responses.get_nowait()

    def read_stderr(self):
        return []

    def is_alive(self) -> bool:
        return self.alive

    def terminate(self, timeout: float) -> None:
        self.alive = False


class Harness:
    def __init__(self, tmp_path: Path, monkeypatch, *, one_share: bool = True, policy: str = "COVER_FILLED"):
        self.clock = Clock(PRE_OPEN)
        clock = self.clock

        class FrozenDatetime(datetime):
            @classmethod
            def now(cls, tz=None):
                return clock.now if tz is None else clock.now.astimezone(tz)

        monkeypatch.setattr(dispatcher_module, "datetime", FrozenDatetime)
        monkeypatch.setattr(det_module, "_ATTACHED_EPOCH", PRE_OPEN)
        monkeypatch.setattr(manager, "current_activation_state", lambda conn: ActivationState("ACTIVE", {}))
        # Pinned so these tests do not depend on the shipped value of the code-level kill.
        monkeypatch.setattr(manager, "LOCAL_LEDGER_FILL_BRIDGE_AVAILABLE", True)
        self.gateway = det_module.DeterministicBrokerGateway(partial_fill_leg_policy=policy)
        runtime_config = RuntimeConfiguration(
            broker_provider="alpaca", alpaca_api_key="k", alpaca_api_secret="s", alpaca_is_paper_flag=True,
        )
        self.transports: list[InProcessTransport] = []
        dispatcher = Dispatcher(self.gateway, runtime_config)

        def factory(command, cwd=None, env=None):
            transport = InProcessTransport(dispatcher)
            self.transports.append(transport)
            return transport

        self.client = AttachedOrderRuntimeClient(
            ["in-process"], transport_factory=factory, startup_timeout_seconds=1.0, request_timeout_seconds=1.0,
        )
        self.client.start()
        self.root = tmp_path
        (tmp_path / "evidence.json").write_text(json.dumps(evidence(self.gateway.account_fingerprint())))
        self.config = paper_config(one_share=one_share)
        self.strategy = strategy_config(tmp_path)
        self.conn = connect(tmp_path / "vs.sqlite3")
        cash_ledger.open_book(self.conn, book_id=BOOK, starting_cash_usd=Decimal("25000"),
                              config_hash=self.config.config_hash, clock=lambda: SIGNAL_CLOSE)
        eb.activate_external_reconciliation_baseline(
            self.conn, book_id=BOOK, operator="op", runtime=self.client, config=self.config, clock=clock,
        )

    def kwargs(self, **extra):
        return dict(book_id=BOOK, runtime=self.client, config=self.config, strategy_config=self.strategy,
                    repo_root=self.root, operator="op", clock=self.clock, **extra)

    def submit(self, intent_id="intent-1", kill_switch=False):
        return manager.submit_attached_entry(self.conn, paper_order_intent_id=intent_id,
                                             **self.kwargs(kill_switch_enabled=kill_switch))

    def manage(self):
        return manager.manage_attached_orders(self.conn, **self.kwargs())

    def exit(self, reason="SIGNAL_EXIT", intent_id="intent-1"):
        return manager.request_attached_exit(self.conn, paper_order_intent_id=intent_id, exit_reason=reason,
                                             **self.kwargs())

    def orders(self, kind=None):
        return [o for o in self.gateway._attached.values() if kind is None or o.order_type == kind]

    def parent(self):
        (parent,) = [o for o in self.gateway._attached.values() if o.order_class == "OTO" and o.leg_ids]
        return parent

    def leg(self):
        return self.gateway._attached[self.parent().leg_ids[-1]]

    def blocked(self):
        return manager.new_entry_block_reasons(self.conn, config=self.config, book_id=BOOK, kill_switch_enabled=False)


def evidence(fingerprint: str) -> dict:
    return {
        "schema": manager.EVIDENCE_SCHEMA, "environment": "alpaca_paper", "result": "SURVIVED",
        "account_fingerprint": fingerprint, "parent_broker_order_id": "p-1", "parent_client_order_id": "c-1",
        "stop_leg_broker_order_id": "l-1", "operator": "op",
        "placed_at": "2027-02-01T15:00:00+00:00", "placed_session": "2027-02-01",
        "observed_at": "2027-02-02T15:00:00+00:00", "observed_session": "2027-02-02",
        "observed_parent_state": "filled", "observed_stop_leg_state": "new",
        "observed_stop_leg_time_in_force": "GTC",
    }


def paper_config(*, one_share: bool = True, enabled: bool = True, evidence_path: str | None = "evidence.json"):
    return PaperBooksConfiguration(
        version=1, enabled=True,
        baseline=PaperBookDefinition(True, BOOK, Decimal("25000")),
        enhanced=PaperBookDefinition(False, "ENHANCED", Decimal("25000")),
        execution=ExecutionSection("local_simulated", False, False),
        risk=RiskSection(Decimal("0.10"), Decimal("2500"), Decimal("10000"), Decimal("0.00"), 6,
                         Decimal("0.10"), 900),
        valuation=ValuationSection("evidence_snapshot", 900, "MARK_UNVALUED"),
        scheduled_integration=ScheduledIntegrationSection(False), config_hash="cfg-vs-attached", raw={},
        external_broker=ExternalBrokerSection(
            True, "alpaca_paper", True, (BOOK,), True, 300, Decimal("1000"), Decimal("3000"),
            ("limit",), ("day",), 1,
            attached_orders=AttachedOrdersSection(enabled=enabled, overnight_gtc_evidence_path=evidence_path,
                                                  one_share_per_entry=one_share),
        ),
    )


def strategy_config(tmp_path: Path, *, mode: str = "paper", stage: str = "STAGE_6_SUPERVISED_ALPACA_PAPER"):
    text = (ROOT / "config" / "strategies.yaml").read_text()
    text = text.replace("activation_stage: STAGE_2_HISTORICAL_BACKTEST", f"activation_stage: {stage}", 1)
    text = text.replace("  volatile_swing:\n    mode: backtest", f"  volatile_swing:\n    mode: {mode}", 1)
    path = tmp_path / f"strategies-{mode}-{stage}.yaml"
    path.write_text(text)
    return load_strategy_config(path)


def seed_intent(conn, intent_id="intent-1", *, symbol="VOLA", quantity=3, limit="50.1234", stop="45.0050"):
    notional = Decimal(quantity) * Decimal(limit)
    risk_id = f"risk-{intent_id}"
    repo.save_risk_decision(conn, risk_id, BOOK, "cycle-1", f"rec-{intent_id}", symbol,
                            PaperRiskDecision(RISK_APPROVED, notional, notional, Decimal(quantity), (), "risk-v1"),
                            "snap-1", SIGNAL_CLOSE)
    repo.save_order_intent(conn, PaperBookOrderIntent(
        paper_order_intent_id=intent_id, book_id=BOOK, experiment_arm="BASELINE", cycle_id="cycle-1",
        recommendation_id=f"rec-{intent_id}", symbol=symbol, side="BUY", order_type="LIMIT",
        quantity=Decimal(quantity), limit_price=Decimal(limit), notional_usd=notional, time_in_force="DAY",
        as_of=SIGNAL_CLOSE, risk_decision_id=risk_id, portfolio_snapshot_id="snap-1",
        config_hash="cfg-vs-attached", created_at=SIGNAL_CLOSE,
    ))
    evaluation_id = f"eval-{intent_id}"
    conn.execute(
        "INSERT INTO strategy_signals VALUES (?, 'content', 'volatile_swing', 'v1', 'cfg', ?, '2027-03-02', ?, "
        "NULL, 'CANDIDATE', 1.0, NULL, ?, NULL, ?, NULL, 5, '[]', '{}', 'OK', 1, '{}', 'NOT_EVALUATED', NULL, "
        "'fixture', 'h', 'h', 'h', 'h', ?)",
        (evaluation_id, symbol, SIGNAL_CLOSE.isoformat(), limit, stop, SIGNAL_CLOSE.isoformat()),
    )
    insert_strategy_link(conn, StrategyLink(
        book_id=BOOK, paper_order_intent_id=intent_id, recommendation_id=f"rec-{intent_id}",
        strategy_id="volatile_swing", strategy_signal_id=f"sig-{intent_id}", strategy_evaluation_id=evaluation_id,
        entry_condition="setup:A", invalidation_condition="stop", strategy_stop=stop, strategy_target=None,
        expected_holding_period=5, allocation_stop=stop,
    ), created_at=SIGNAL_CLOSE.isoformat())
    conn.commit()


@pytest.fixture
def h(tmp_path, monkeypatch):
    harness = Harness(tmp_path, monkeypatch)
    seed_intent(harness.conn)
    yield harness
    harness.conn.close()


# ---- gate -------------------------------------------------------------------------------------------


def test_section_is_disabled_by_default_in_every_committed_config():
    for name in ("paper_books.yaml", "paper_books.volatile_swing.yaml"):
        section = load_paper_books_config(ROOT / "config" / name).external_broker.attached_orders
        assert section.enabled is False and section.one_share_per_entry is True


def test_config_rejects_unknown_keys_and_absolute_evidence_paths(tmp_path):
    text = (ROOT / "config" / "paper_books.volatile_swing.yaml").read_text()
    bad = text.replace("    attached_orders:\n      enabled: false\n", "    attached_orders:\n      enabled: false\n      live: true\n")
    assert bad != text
    (tmp_path / "a.yaml").write_text(bad)
    with pytest.raises(PaperBooksConfigError):
        load_paper_books_config(tmp_path / "a.yaml")
    with pytest.raises(PaperBooksConfigError):
        AttachedOrdersSection(overnight_gtc_evidence_path="/etc/evidence.json")


def test_gate_refuses_with_every_missing_reason(h, monkeypatch, tmp_path):
    monkeypatch.setattr(manager, "current_activation_state", lambda conn: ActivationState("INACTIVE", None))
    cfg = paper_config(enabled=False, evidence_path=None)
    gate = manager.evaluate_attached_order_gate(h.conn, config=cfg, strategy_config=strategy_config(
        tmp_path, mode="backtest"), book_id=BOOK, repo_root=h.root)
    text = " | ".join(gate.reasons)
    assert not gate.allowed
    for needle in ("attached_orders.enabled is false", "recurring-scheduler activation", "mode is 'backtest'",
                   "no overnight GTC evidence"):
        assert needle in text
    with pytest.raises(eb.ExternalPaperError) as exc:
        manager.submit_attached_entry(h.conn, paper_order_intent_id="intent-1", kill_switch_enabled=False,
                                      **{**h.kwargs(), "config": cfg})
    assert exc.value.code == "ATTACHED_ORDERS_GATE_CLOSED"
    assert h.gateway.attached_calls == []


def test_gate_requires_stage_six_and_valid_overnight_evidence(h, tmp_path):
    early = strategy_config(tmp_path, stage="STAGE_5_LOCAL_PAPER_BOOK")
    gate = manager.evaluate_attached_order_gate(h.conn, config=h.config, strategy_config=early, book_id=BOOK,
                                                repo_root=h.root)
    assert any("before STAGE_6" in reason for reason in gate.reasons)
    for change in ({"result": "EXPIRED"}, {"observed_session": "2027-02-01"},
                   {"observed_stop_leg_state": "held"}, {"environment": "alpaca_live"}):
        (h.root / "evidence.json").write_text(json.dumps({**evidence("acct_x"), **change}))
        assert not manager.evaluate_attached_order_gate(h.conn, config=h.config, strategy_config=h.strategy,
                                                        book_id=BOOK, repo_root=h.root).allowed


def test_the_code_level_kill_closes_the_gate_whatever_the_configuration_says(h, monkeypatch):
    # LOCAL_LEDGER_FILL_BRIDGE_AVAILABLE = False refuses every broker action even with every
    # other condition met (it was the hard block until the ledger fill bridge landed).
    assert manager.evaluate_attached_order_gate(h.conn, config=h.config, strategy_config=h.strategy,
                                                book_id=BOOK, repo_root=h.root).allowed
    monkeypatch.setattr(manager, "LOCAL_LEDGER_FILL_BRIDGE_AVAILABLE", False)
    gate = manager.evaluate_attached_order_gate(h.conn, config=h.config, strategy_config=h.strategy,
                                                book_id=BOOK, repo_root=h.root)
    assert not gate.allowed and gate.evidence is None
    assert gate.reasons == (next(r for r in gate.reasons if "local paper-book ledger" in r),)
    for action in (h.submit, h.manage, h.exit,
                   lambda: manager.reconcile_attached_orders(h.conn, **h.kwargs())):
        with pytest.raises(eb.ExternalPaperError) as exc:
            action()
        assert exc.value.code == "ATTACHED_ORDERS_GATE_CLOSED"
    assert h.gateway.attached_calls == [] and h.orders() == []


def test_the_ledger_bridge_flag_is_one_code_constant_and_set_only_alongside_the_bridge():
    # The flag is a literal in code (no configuration can set it), and it is True only because the bridge it
    # stands for exists: broker fills reach the ledger and the lifecycle hands exits to the exit pass.
    source = (ROOT / "src" / "trading_research" / "paper_books" / "attached_order_manager.py").read_text()
    assigned = [node for node in ast.walk(ast.parse(source)) if isinstance(node, ast.Assign)
                and any(getattr(t, "id", None) == "LOCAL_LEDGER_FILL_BRIDGE_AVAILABLE" for t in node.targets)]
    assert len(assigned) == 1 and isinstance(assigned[0].value, ast.Constant) and assigned[0].value.value is True
    assert callable(getattr(manager, "_apply_fill_to_ledger", None))
    assert callable(getattr(manager, "run_attached_exits", None))


@pytest.mark.parametrize("change, needle", [
    # REVIEW_FINDINGS P2: a later declared session observed on the placement evening (17:00 ET).
    ({"observed_at": "2027-02-01T22:00:00+00:00"}, "observed_at does not fall on observed_session"),
    # Just after midnight UTC but still the placement evening in New York (20:30 ET).
    ({"observed_at": "2027-02-02T01:30:00+00:00"}, "observed_at does not fall on observed_session"),
    ({"placed_at": "2027-01-29T15:00:00+00:00"}, "placed_at does not fall on placed_session"),
    ({"observed_at": "2027-02-06T15:00:00+00:00", "observed_session": "2027-02-06"}, "trading sessions"),
])
def test_evidence_session_must_match_its_own_timestamp(h, change, needle):
    path = h.root / "evidence.json"
    path.write_text(json.dumps({**evidence("acct_x"), **change}))
    with pytest.raises(ValueError, match=needle):
        manager.load_overnight_gtc_evidence(path)
    assert not manager.evaluate_attached_order_gate(h.conn, config=h.config, strategy_config=h.strategy,
                                                    book_id=BOOK, repo_root=h.root).allowed


def test_pre_open_observation_on_the_next_session_is_valid_evidence(h):
    path = h.root / "evidence.json"
    path.write_text(json.dumps({**evidence("acct_x"), "observed_at": "2027-02-02T12:00:00+00:00"}))  # 07:00 ET
    assert manager.load_overnight_gtc_evidence(path)["observed_session"] == "2027-02-02"


def test_evidence_from_another_account_refuses_before_any_order(h):
    (h.root / "evidence.json").write_text(json.dumps(evidence("acct_" + "0" * 32)))
    with pytest.raises(eb.ExternalPaperError) as exc:
        h.submit()
    assert exc.value.code == "ACCOUNT_FINGERPRINT_MISMATCH"
    assert h.orders() == []


# ---- entries ----------------------------------------------------------------------------------------


def test_entry_is_one_share_oto_gtc_with_a_stop_never_looser_than_the_signal(h):
    result = h.submit()
    assert result["status"] == eb.STATE_SUBMITTED
    parent, leg = h.parent(), h.leg()
    assert (parent.order_class, parent.time_in_force, parent.quantity, parent.limit_price) == ("OTO", "GTC", 1, "50.12")
    assert (leg.order_type, leg.side, leg.time_in_force, leg.state, leg.stop_price) == ("STOP", "SELL", "GTC", "held", "45.01")
    assert result["client_order_id"].startswith("vsa-baseline-e-")


def test_resubmitting_after_success_never_creates_a_second_order(h):
    h.submit()
    h.submit()
    h.manage()
    assert [call for call in h.gateway.attached_calls if call[0] == "submit_oto"] == [
        ("submit_oto", h.parent().client_order_id)]
    assert len(h.orders("LIMIT")) == 1


@pytest.mark.parametrize("fault", ["timeout_after", "timeout_before"])
def test_ambiguous_submission_is_looked_up_never_resubmitted_and_halts_entries(h, fault):
    h.gateway.inject_fault("submit_oto", fault)
    result = h.submit()
    assert len(h.orders("LIMIT")) == (1 if fault == "timeout_after" else 0)
    assert result["status"] == (eb.STATE_SUBMITTED if fault == "timeout_after" else eb.STATE_UNKNOWN)
    assert any("CRITICAL_RECONCILIATION_ACTIVE" in reason for reason in h.blocked())
    h.submit()  # a restart: resolves by lookup only
    assert len([c for c in h.gateway.attached_calls if c[0] == "submit_oto"]) == 1


def test_lost_response_on_the_wire_restarts_the_child_and_resolves_by_lookup(h):
    h.transports[-1].lose_next.add("SUBMIT_OTO_ORDER")
    result = h.submit()
    assert result["status"] == eb.STATE_SUBMITTED
    assert len(h.transports) == 2  # the timed-out child was replaced before the read-only lookup
    assert len(h.orders("LIMIT")) == 1
    assert h.blocked()


def test_broker_reject_is_terminal_and_halts_entries(h):
    h.gateway.inject_fault("submit_oto", "reject")
    assert h.submit()["status"] == eb.STATE_REJECTED
    assert repo.load_order_intent(h.conn, BOOK, "intent-1")["status"] == eb.STATE_REJECTED
    assert any("CRITICAL_RECONCILIATION_ACTIVE" in reason for reason in h.blocked())
    h.submit()
    assert len([c for c in h.gateway.attached_calls if c[0] == "submit_oto"]) == 1


def test_crash_after_checkpoint_never_resubmits(h, monkeypatch):
    original = h.client.submit_oto_order

    def crash(payload):
        raise KeyboardInterrupt("process killed")

    monkeypatch.setattr(h.client, "submit_oto_order", crash)
    with pytest.raises(KeyboardInterrupt):
        h.submit()
    monkeypatch.setattr(h.client, "submit_oto_order", original)
    result = h.submit()
    assert result["status"] == eb.STATE_UNKNOWN and h.orders() == []
    assert h.blocked()


def test_no_entry_without_a_stop_below_the_limit(h):
    seed_intent(h.conn, "intent-2", symbol="NOSTP", limit="20.00", stop="20.00")
    with pytest.raises(eb.ExternalPaperError) as exc:
        h.submit("intent-2")
    assert exc.value.code == "STOP_INVALID" and h.orders() == []


def test_entries_only_before_the_entry_session_open(h):
    h.clock.now = IN_SESSION
    with pytest.raises(eb.ExternalPaperError) as exc:
        h.submit()
    assert exc.value.code == "OUTSIDE_ENTRY_WINDOW" and h.orders() == []


def test_kill_switch_and_book_pause_block_entries_but_keep_stops(h):
    seed_intent(h.conn, "intent-2", symbol="OTHER")
    h.submit()
    h.gateway.fill_attached(h.parent().broker_order_id, quantity=1, price="50.00")
    with pytest.raises(eb.ExternalPaperError) as exc:
        h.submit("intent-2", kill_switch=True)
    assert exc.value.code == "NEW_ENTRIES_BLOCKED"
    safety_pause.pause_for_risk_state(h.conn, book_id=BOOK, reason_code="DRAWDOWN_LIMIT", risk_state_id="rs-1",
                                      reason="drawdown breaker", at=PRE_OPEN)
    with pytest.raises(eb.ExternalPaperError) as paused:
        h.submit("intent-2")
    assert "paused for new entries" in paused.value.message
    h.manage()
    assert h.leg().state == "new"
    assert not [c for c in h.gateway.attached_calls if c[0] == "cancel"]


def test_the_shadow_kill_switch_blocks_entries_but_never_cancels_a_stop(h):
    """The runbook's kill switch is `shadow-kill` on the book's database. It must stop new entries
    only: the management and reconciliation passes keep the resting stop, and an operator exit still
    works (exits reduce risk)."""
    from trading_research.shadow import pause as pause_mod

    seed_intent(h.conn, "intent-2", symbol="OTHER")
    _filled(h)
    h.clock.now = IN_SESSION
    pause_mod.kill(h.conn, "operator halt", "op", clock=h.clock)
    with pytest.raises(eb.ExternalPaperError) as exc:
        h.submit("intent-2")
    assert exc.value.code == "NEW_ENTRIES_BLOCKED" and "SAFETY_PAUSE_ACTIVE" in exc.value.message
    h.manage()
    manager.reconcile_attached_orders(h.conn, **h.kwargs())
    assert h.leg().state == "new"
    assert not [c for c in h.gateway.attached_calls if c[0] == "cancel"]
    assert h.exit("OPERATOR_EXIT")["exit"] == "WORKING"
    assert h.leg().state == "canceled"  # only the explicit exit cancels the stop


# ---- coverage, validity, GTC age -------------------------------------------------------------------


def test_fill_is_covered_by_its_leg(h):
    h.submit()
    h.gateway.fill_attached(h.parent().broker_order_id, quantity=1, price="50.00")
    (result,) = h.manage()["results"]
    assert (result["status"], result["held"], result["covered"]) == ("OK", 1, 1)
    assert not h.blocked()


def test_uncovered_partial_fill_gets_one_corrective_sell_and_halts_entries(tmp_path, monkeypatch):
    h = Harness(tmp_path, monkeypatch, one_share=False, policy="HELD_UNTIL_COMPLETE")
    seed_intent(h.conn)
    h.submit()
    h.gateway.fill_attached(h.parent().broker_order_id, quantity=2, price="50.00")
    h.clock.now = IN_SESSION
    (result,) = h.manage()["results"]
    assert result["status"] == manager.STATUS_COVERAGE_GAP and result["uncovered"] == 2
    assert h.parent().state == "canceled" and h.leg().state == "canceled"
    correctives = h.orders("MARKET")
    assert len(correctives) == 1 and correctives[0].quantity == 2 and correctives[0].side == "SELL"
    assert any("CRITICAL_RECONCILIATION_ACTIVE" in reason for reason in h.blocked())
    h.manage()
    assert len(h.orders("MARKET")) == 1  # once per incident
    h.gateway.fill_attached(correctives[0].broker_order_id, quantity=2, price="49.00")
    report = manager.reconcile_attached_orders(h.conn, **h.kwargs())
    assert report["scopes"][0]["cleared"] is True
    assert not h.blocked()


def _coverage_gap(tmp_path, monkeypatch, *, filled: int = 2) -> Harness:
    h = Harness(tmp_path, monkeypatch, one_share=False, policy="HELD_UNTIL_COMPLETE")
    seed_intent(h.conn)
    h.submit()
    h.gateway.fill_attached(h.parent().broker_order_id, quantity=filled, price="50.00")
    h.clock.now = IN_SESSION
    return h


def _sells(h):
    return [o for o in h.orders("MARKET") if o.side == "SELL"]


@pytest.mark.parametrize("rejection", ["at_submission", "after_acceptance"])
def test_rejected_corrective_sell_is_not_retried_and_escalates(tmp_path, monkeypatch, rejection):
    # ADR 0010 A5: the automatic corrective exit runs once per incident; a failed one escalates.
    h = _coverage_gap(tmp_path, monkeypatch)
    if rejection == "at_submission":
        h.gateway.inject_fault("submit_exit", "reject")
    (result,) = h.manage()["results"]
    if rejection == "after_acceptance":
        (first,) = _sells(h)
        h.gateway.reject_attached(first.broker_order_id)
    assert result["status"] == manager.STATUS_COVERAGE_GAP
    for _ in range(3):
        (result,) = h.manage()["results"]
    submitted = [cid for op, cid in h.gateway.attached_calls if op == "submit_exit"]
    assert len(submitted) == 1
    assert all(o.state == "rejected" for o in _sells(h))
    assert result["status"] == manager.STATUS_COVERAGE_GAP and result["uncovered"] == 2
    assert result["corrective_attempts_exhausted"] == 1
    assert any("operator action required" in action for action in result["actions"])
    assert any("CRITICAL_RECONCILIATION_ACTIVE" in reason for reason in h.blocked())


def test_partly_filled_corrective_that_expires_is_not_followed_by_another(tmp_path, monkeypatch):
    h = _coverage_gap(tmp_path, monkeypatch)
    h.manage()
    (first,) = _sells(h)
    h.gateway.fill_attached(first.broker_order_id, quantity=1, price="49.00")
    (result,) = h.manage()["results"]
    assert len(_sells(h)) == 1 and result["uncovered"] == 1  # still working: never a second SELL beside it
    h.gateway.close_session()
    assert first.state == "expired"
    h.clock.now = IN_SESSION + timedelta(days=1)
    (result,) = h.manage()["results"]
    assert len(_sells(h)) == 1  # the residual is left for the operator, not sold automatically
    assert result["status"] == manager.STATUS_COVERAGE_GAP and result["uncovered"] == 1
    assert result["corrective_attempts_exhausted"] == 1
    assert h.gateway._position_quantity("VOLA") == 1
    assert h.blocked()


def test_corrective_attempts_are_once_per_incident(tmp_path, monkeypatch):
    assert manager._MAX_CORRECTIVE_ATTEMPTS == 1  # ADR 0010 A5; raising it needs an ADR amendment
    h = _coverage_gap(tmp_path, monkeypatch)
    for _ in range(4):
        h.gateway.inject_fault("submit_exit", "reject")
        (result,) = h.manage()["results"]
    submitted = [cid for op, cid in h.gateway.attached_calls if op == "submit_exit"]
    assert len(submitted) == 1
    assert result["status"] == manager.STATUS_COVERAGE_GAP
    assert result["corrective_attempts_exhausted"] == 1
    assert h.blocked()


def test_corrective_with_an_unknown_outcome_is_looked_up_never_replaced(tmp_path, monkeypatch):
    h = _coverage_gap(tmp_path, monkeypatch)
    h.gateway.inject_fault("submit_exit", "timeout_before")
    h.manage()
    h.manage()
    h.manage()
    submitted = [cid for op, cid in h.gateway.attached_calls if op == "submit_exit"]
    assert len(set(submitted)) == 1


def test_coverage_gap_outside_the_session_defers_the_corrective_sell(tmp_path, monkeypatch):
    h = Harness(tmp_path, monkeypatch, one_share=False, policy="HELD_UNTIL_COMPLETE")
    seed_intent(h.conn)
    h.submit()
    h.gateway.fill_attached(h.parent().broker_order_id, quantity=1, price="50.00")
    h.manage()
    assert h.orders("MARKET") == [] and h.blocked()


def test_unfilled_entry_is_cancelled_after_its_validity_window(h):
    h.submit()
    h.clock.now = IN_SESSION
    h.manage()
    assert h.parent().state == "new"
    h.clock.now = AFTER_CLOSE
    h.manage()
    assert h.parent().state == "canceled" and h.leg().state == "canceled"
    assert repo.load_order_intent(h.conn, BOOK, "intent-1")["status"] == eb.STATE_CANCELLED


def _fill_during_validity_cancel(h, monkeypatch, *, quantity: int) -> None:
    """The parent fills at the broker between the manager's pre-cancel read
    and its validity-window CANCEL request (the race REVIEW_FINDINGS P1 named)."""
    original = h.client.cancel_attached_order
    parent_id = h.parent().broker_order_id

    def racing_cancel(book_id, broker_order_id, account_fingerprint):
        if broker_order_id == parent_id:
            h.gateway.fill_attached(parent_id, quantity=quantity, price="50.00")
        return original(book_id, broker_order_id, account_fingerprint)

    monkeypatch.setattr(h.client, "cancel_attached_order", racing_cancel)


def test_full_fill_racing_the_validity_cancel_is_covered_from_the_refreshed_view(h, monkeypatch):
    h.submit()
    h.clock.now = AFTER_CLOSE
    _fill_during_validity_cancel(h, monkeypatch, quantity=1)
    (result,) = h.manage()["results"]
    # Coverage reads the post-cancel broker tree, not the pre-cancel snapshot (held 0).
    assert (result["status"], result["held"], result["covered"]) == ("OK", 1, 1)
    assert h.parent().state == "filled" and h.leg().state == "new"
    assert not h.blocked()


def test_partial_fill_racing_the_validity_cancel_is_flagged_as_a_coverage_gap(tmp_path, monkeypatch):
    h = Harness(tmp_path, monkeypatch, one_share=False, policy="HELD_UNTIL_COMPLETE")
    seed_intent(h.conn)
    h.submit()
    h.clock.now = AFTER_CLOSE
    _fill_during_validity_cancel(h, monkeypatch, quantity=2)
    (result,) = h.manage()["results"]
    # The cancel took the held leg with it; the two racing shares must not be ignored.
    assert result["status"] == manager.STATUS_COVERAGE_GAP
    assert (result["filled"], result["held"], result["covered"], result["uncovered"]) == (2, 2, 0, 2)
    assert h.parent().state == "canceled" and h.leg().state == "canceled"
    assert any("CRITICAL_RECONCILIATION_ACTIVE" in reason for reason in h.blocked())
    assert "coverage gap outside the regular session: corrective SELL deferred" in result["actions"]


def test_stop_is_refreshed_at_the_same_level_before_the_gtc_age_limit(h):
    h.submit()
    h.gateway.fill_attached(h.parent().broker_order_id, quantity=1, price="50.00")
    old = h.leg()
    h.clock.now = PRE_OPEN + timedelta(days=76)
    (result,) = h.manage()["results"]
    assert old.state == "replaced" and h.leg().stop_price == old.stop_price and h.leg().state == "new"
    assert result["status"] == "OK"
    (again,) = h.manage()["results"]
    assert again["covered"] == 1


def test_gtc_replacement_not_nested_under_the_parent_stays_tracked(h, monkeypatch):
    """A broker need not list a leg's replacement under the parent's legs; the
    manager must reach it through `replaced_by` for coverage, fills and
    reconciliation."""
    h.submit()
    h.gateway.fill_attached(h.parent().broker_order_id, quantity=1, price="50.00")
    parent, old = h.parent(), h.leg()
    original_replace = h.gateway.replace_stop_order

    def unnested_replace(request):
        result = original_replace(request)
        if result.replacement.broker_order_id in parent.leg_ids:
            parent.leg_ids.remove(result.replacement.broker_order_id)
        return result

    monkeypatch.setattr(h.gateway, "replace_stop_order", unnested_replace)
    h.clock.now = PRE_OPEN + timedelta(days=76)
    (result,) = h.manage()["results"]
    assert result["status"] == "OK" and old.state == "replaced"
    replacement = h.gateway._attached[old.replaced_by]
    assert replacement.client_order_id.startswith(f"vsa-{BOOK.lower()}-s-")
    assert parent.leg_ids == [old.broker_order_id]
    # The deterministic gateway stamps orders from its own epoch, so each pass
    # refreshes again: the chain grows by one unnested hop per pass.
    (again,) = h.manage()["results"]
    assert (again["status"], again["held"], again["covered"]) == ("OK", 1, 1)
    assert not h.blocked()
    report = manager.reconcile_attached_orders(h.conn, **h.kwargs())
    assert report["consistent"] is True and report["scopes"][0]["covered"] == 1
    live = replacement
    while live.replaced_by:
        live = h.gateway._attached[live.replaced_by]
    assert live is not replacement and live.state == "new" and parent.leg_ids == [old.broker_order_id]
    # The replacement's fill is recorded and closes the position.
    h.gateway.trigger_stop(live.broker_order_id, price="45.00")
    (after,) = h.manage()["results"]
    assert (after["status"], after["held"], after["covered"]) == ("OK", 0, 0)
    fills = repo.list_external_broker_fills(h.conn, BOOK, live.client_order_id)
    assert [(f["broker_order_id"], f["side"], int(f["quantity"])) for f in fills] == [(live.broker_order_id, "SELL", 1)]
    assert manager.reconcile_attached_orders(h.conn, **h.kwargs())["consistent"] is True


def test_nested_gtc_replacement_is_counted_once(h):
    h.submit()
    h.gateway.fill_attached(h.parent().broker_order_id, quantity=1, price="50.00")
    h.clock.now = PRE_OPEN + timedelta(days=76)
    h.manage()
    assert [h.gateway._attached[i].state for i in h.parent().leg_ids] == ["replaced", "new"]
    (again,) = h.manage()["results"]
    assert (again["status"], again["held"], again["covered"]) == ("OK", 1, 1)
    assert manager.reconcile_attached_orders(h.conn, **h.kwargs())["consistent"] is True


# ---- exits ------------------------------------------------------------------------------------------


def _filled(h):
    h.submit()
    h.gateway.fill_attached(h.parent().broker_order_id, quantity=1, price="50.00")
    h.clock.now = IN_SESSION


def test_exit_cancels_the_stop_then_sells_what_is_held(h):
    _filled(h)
    result = h.exit()
    assert result["exit"] == "WORKING"
    assert h.leg().state == "canceled"
    (sell,) = h.orders("MARKET")
    assert sell.quantity == 1 and sell.time_in_force == "DAY"
    h.gateway.fill_attached(sell.broker_order_id, quantity=1, price="51.00")
    assert h.exit()["exit"] == "FILLED"
    (managed,) = h.manage()["results"]
    assert managed["status"] == "OK" and managed["held"] == 0


def test_rejected_exit_re_places_the_stop_and_raises_a_critical_alert(h):
    _filled(h)
    h.gateway.inject_fault("submit_exit", "reject")
    result = h.exit("TIME_STOP")
    assert result["exit"] == "FAILED_STOP_REPLACED"
    (restop,) = h.orders("STOP")[1:]
    assert (restop.state, restop.stop_price, restop.quantity, restop.time_in_force) == ("new", "45.01", 1, "GTC")
    assert list_alerts(h.conn, severity="CRITICAL", unresolved_only=True, limit=5)
    assert h.blocked()


def test_unfilled_exit_after_the_window_is_cancelled_and_the_stop_re_placed(h):
    _filled(h)
    h.exit("OPERATOR_EXIT")
    (sell,) = h.orders("MARKET")
    h.clock.now = IN_SESSION + timedelta(minutes=10)
    result = h.manage()["results"][0]
    assert result["exit"] == "FAILED_STOP_REPLACED"
    assert sell.state == "canceled"
    assert [o.state for o in h.orders("STOP")] == ["canceled", "new"]


def test_exit_never_sells_more_than_the_broker_holds(h):
    _filled(h)
    h.gateway.trigger_stop(h.leg().broker_order_id, price="45.00")  # stop filled before the exit
    assert h.exit()["exit"] == "NOTHING_HELD"
    assert h.orders("MARKET") == []


def test_exit_reason_is_an_enum_not_free_text(h):
    _filled(h)
    with pytest.raises(eb.ExternalPaperError):
        h.exit("sell everything now")


def test_manager_faults_are_recorded_and_halt_entries(h):
    h.submit()
    h.gateway.inject_fault("get_order_tree", "timeout")
    (result,) = h.manage()["results"]
    assert result["status"] == manager.STATUS_MANAGER_FAULT
    assert h.blocked()


def test_batch_submits_pending_intents_once_and_stops_at_the_first_refusal(h):
    seed_intent(h.conn, "intent-2", symbol="OTHER")
    first = manager.submit_attached_entries(h.conn, **h.kwargs(kill_switch_enabled=False))
    assert [r["status"] for r in first["results"]] == [eb.STATE_SUBMITTED, eb.STATE_SUBMITTED]
    assert manager.submit_attached_entries(h.conn, **h.kwargs(kill_switch_enabled=False))["results"] == []
    seed_intent(h.conn, "intent-3", symbol="THIRD")
    refused = manager.submit_attached_entries(h.conn, **h.kwargs(kill_switch_enabled=True))
    assert refused["results"][0]["error_code"] == "NEW_ENTRIES_BLOCKED"
    assert len(h.orders("LIMIT")) == 2


def test_client_fails_closed_on_an_unknown_broker_state():
    from trading_research.runtime.client.attached_client import parse_attached_order
    from trading_research.runtime.client.errors import ProtocolViolationError

    order = {
        "broker_order_id": "b", "client_order_id": "c", "parent_broker_order_id": None, "order_class": "OTO",
        "order_type": "LIMIT", "symbol": "VOLA", "side": "BUY", "quantity": 1, "filled_quantity": 0,
        "average_fill_price": None, "limit_price": "50.12", "stop_price": None, "time_in_force": "GTC",
        "status": "SUBMITTED", "broker_state": "new", "submitted_at": "t", "updated_at": "t", "replaces": None,
        "replaced_by": None, "filled_at": None, "legs": [],
    }
    assert parse_attached_order(order)["broker_state"] == "new"
    with pytest.raises(ProtocolViolationError):
        parse_attached_order({**order, "broker_state": "mystery"})
    with pytest.raises(ProtocolViolationError):
        parse_attached_order({**order, "legs": [{**order, "parent_broker_order_id": "b", "order_type": "LIMIT"}]})


# ---- import boundary --------------------------------------------------------------------------------


@pytest.mark.parametrize("relative", [
    "src/trading_research/paper_books/attached_order_manager.py",
    "src/trading_research/runtime/client/attached_client.py",
])
def test_order_manager_imports_no_model_broker_sdk_or_runtime_code(relative):
    banned = ("anthropic", "claude", "openai", "research", "lumibot", "alpaca", "trading_paper_runtime", "llm")
    tree = ast.parse((ROOT / relative).read_text())
    for node in ast.walk(tree):
        names = []
        if isinstance(node, ast.ImportFrom):
            names = [node.module or ""] + [alias.name for alias in node.names]
        elif isinstance(node, ast.Import):
            names = [alias.name for alias in node.names]
        for name in names:
            assert not any(word in name.lower() for word in banned), name
