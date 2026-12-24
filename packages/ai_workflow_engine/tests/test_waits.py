"""W1 — declared wait contract and public models (Phase W, durable-wait coordination)."""

import json as _json

import pytest
from pydantic import BaseModel, ValidationError

from ai_workflow_engine import (
    DurableWaitPolicy,
    LocalWaitPolicy,
    WaitClaim,
    WaitEvent,
    WaitHandle,
    WaitHealth,
    WaitReceipt,
    WaitRecord,
    WorkflowBuilder,
    WorkflowEngine,
    WorkflowValidationError,
)
from ai_workflow_engine.waits import WAIT_STATUSES, wait_policy_from

pytestmark = pytest.mark.unit


def test_recovery_policy_explicit_unbounded_declaration():
    policy = DurableWaitPolicy(timeout_s=60, max_resume_attempts=None)
    assert policy.max_resume_attempts is None
    assert DurableWaitPolicy.model_validate_json(policy.model_dump_json()) == policy


async def test_recovery_policy_public_amendment_keeps_attempts_and_fences_old_claim():
    from datetime import timedelta

    now = [_clock()()]
    engine, coordinator = _delivery_engine(clock=lambda: now[0])
    first = await engine.run("durable_flow", {})
    handle = first.wait_handle
    event = WaitEvent(kind="signal", event_id="same-accepted-event", payload="approved")
    for attempt in (1, 2):
        claimed = await coordinator.claim_event(
            handle.wait_id, event, registration_id=handle.registration_id,
            lease_until=now[0] + timedelta(seconds=60))
        assert claimed.kind == "claimed" and claimed.record.resume_attempts == attempt
        now[0] += timedelta(seconds=61)

    before = await coordinator.get(handle.wait_id)
    command = dict(command_id="unrestrict-recovery", expected_version=before.version,
                   expected_max_resume_attempts=3, new_max_resume_attempts=None,
                   reason="Explicitly remove the recovery ceiling")
    amended = await engine.amend_wait_recovery_policy(handle, amendment=command)
    assert amended.resume_attempts == 2 and amended.policy.max_resume_attempts is None
    assert amended.version == before.version + 1 and len(amended.recovery_policy_changes) == 1
    assert amended.status == before.status and amended.deadline_at == before.deadline_at
    assert await engine.amend_wait_recovery_policy(handle, amendment=command) == amended
    with pytest.raises(ValueError, match="stale claimant"):
        await coordinator.complete(handle.wait_id, claimed.claim, resolution_kind="signal")
    for attempt in range(3, 8):
        claimed = await coordinator.claim_event(
            handle.wait_id, event, registration_id=handle.registration_id,
            lease_until=now[0] + timedelta(seconds=60))
        assert claimed.kind == "claimed" and claimed.record.resume_attempts == attempt
        now[0] += timedelta(seconds=61)


@pytest.mark.parametrize("adapter", ["memory", "file"])
async def test_recovery_policy_opt_in_adapter_conformance(tmp_path, adapter):
    from ai_workflow_engine import FileWaitCoordinator, InMemoryWaitCoordinator
    from ai_workflow_engine.testing import run_wait_recovery_policy_conformance

    clock, state = _clock(), {}
    def make():
        return (FileWaitCoordinator(tmp_path, clock=clock) if adapter == "file"
                else InMemoryWaitCoordinator(clock=clock, shared_state=state))
    await run_wait_recovery_policy_conformance(make, reconnect=make, clock=clock)


@pytest.mark.parametrize("adapter", ["memory", "file"])
async def test_recovery_policy_explicit_unbounded_public_delivery(tmp_path, adapter):
    from ai_workflow_engine import FileWaitCoordinator, InMemoryWaitCoordinator
    coordinator = FileWaitCoordinator(tmp_path, clock=_clock()) if adapter == "file" else InMemoryWaitCoordinator(clock=_clock())
    engine, _ = _delivery_engine(coordinator=coordinator, policy=DurableWaitPolicy(timeout_s=60, max_resume_attempts=None))
    handle = (await engine.run("durable_flow", {})).wait_handle
    record = await coordinator.get(handle.wait_id)
    assert record.policy.max_resume_attempts is None and record.recovery_policy_changes == []
    result = await engine.deliver_wait_event(handle, WaitEvent(kind="signal", event_id="unbounded", payload="yes"))
    assert result.kind == "executed" and result.run_result.status == "completed"


@pytest.mark.parametrize("value", [True, "3", 3.0, 0, -1])
def test_recovery_policy_limits_are_strict(value):
    from ai_workflow_engine import WaitRecoveryPolicyAmendment

    with pytest.raises(ValueError):
        DurableWaitPolicy(timeout_s=60, max_resume_attempts=value)
    for field in ("expected_max_resume_attempts", "new_max_resume_attempts"):
        command = dict(command_id="strict", expected_version=1,
                       expected_max_resume_attempts=3, new_max_resume_attempts=4, reason="explicit")
        command[field] = value
        with pytest.raises(ValueError):
            WaitRecoveryPolicyAmendment(**command)


@pytest.mark.parametrize("old,new", [(3, 3), (3, 2), (None, 4), (None, None)])
def test_recovery_policy_command_only_widens(old, new):
    from ai_workflow_engine import WaitRecoveryPolicyAmendment

    with pytest.raises(ValueError, match="widen"):
        WaitRecoveryPolicyAmendment(command_id="invalid", expected_version=1,
            expected_max_resume_attempts=old, new_max_resume_attempts=new, reason="explicit")


# ------------------------------------------------------------------ W1.1 model contract


async def test_recovery_policy_unsupported_adapter_refuses_before_register_or_abort():
    from ai_workflow_engine import InMemoryWaitCoordinator

    class FiniteAdapter(InMemoryWaitCoordinator):
        amend_recovery_policy = None
        registered = aborted = 0

        async def register(self, *args, **kwargs):
            self.registered += 1
            return await super().register(*args, **kwargs)

        async def abort_registration(self, *args, **kwargs):
            self.aborted += 1
            return await super().abort_registration(*args, **kwargs)

    coordinator = FiniteAdapter(clock=_clock())
    engine, _ = _delivery_engine(coordinator=coordinator,
                                policy=DurableWaitPolicy(timeout_s=60, max_resume_attempts=None))
    refused = await engine.run("durable_flow", {})
    assert refused.status == "failed" and "amend_recovery_policy" in refused.error
    assert refused.wait_handle is None and refused.snapshot is None
    assert coordinator.registered == coordinator.aborted == 0
    finite, _ = _delivery_engine(coordinator=coordinator)
    waiting = await finite.run("durable_flow", {})
    result = await finite.deliver_wait_event(waiting.wait_handle,
        WaitEvent(kind="signal", event_id="finite-still-works", payload="yes"))
    assert result.kind == "executed" and result.run_result.status == "completed"


@pytest.mark.parametrize("adapter", ["memory", "file"])
async def test_recovery_policy_pending_registration_reuse_preserves_original_declaration(tmp_path, adapter):
    from ai_workflow_engine import FileWaitCoordinator, InMemoryWaitCoordinator, WorkflowGoal

    clock = _clock()
    coordinator = FileWaitCoordinator(tmp_path, clock=clock) if adapter == "file" else InMemoryWaitCoordinator(clock=clock)
    engine, _ = _delivery_engine(coordinator=coordinator, clock=clock)
    goal = WorkflowGoal(workflow_type="durable_flow", objective="same original run",
                        goal_id="policy-goal", metadata={"run_id": "policy-reuse-run"})
    first = await engine.run("durable_flow", {}, goal=goal)
    handle = first.wait_handle
    before = await coordinator.get(handle.wait_id)
    wire = await coordinator.load_snapshot(handle.wait_id)
    definition = await coordinator.load_definition(handle.wait_id)
    amended = await engine.amend_wait_recovery_policy(handle, amendment=dict(
        command_id="pending-widen", expected_version=before.version,
        expected_max_resume_attempts=3, new_max_resume_attempts=None, reason="explicit"))
    retry = await engine.run("durable_flow", {}, goal=goal)
    assert retry.wait_handle == handle
    assert await coordinator.get(handle.wait_id) == amended
    assert await coordinator.load_snapshot(handle.wait_id) == wire
    assert await coordinator.load_definition(handle.wait_id) == definition


@pytest.mark.parametrize("adapter", ["memory", "file"])
async def test_recovery_policy_competing_changes_have_one_winner(tmp_path, adapter):
    import asyncio
    from ai_workflow_engine import FileWaitCoordinator, InMemoryWaitCoordinator

    clock, state = _clock(), {}
    def make():
        return FileWaitCoordinator(tmp_path, clock=clock) if adapter == "file" else InMemoryWaitCoordinator(clock=clock, shared_state=state)
    first = make()
    engine, _ = _delivery_engine(coordinator=first, clock=clock)
    waiting = await engine.run("durable_flow", {})
    handle = waiting.wait_handle
    record = await first.get(handle.wait_id)
    commands = [dict(command_id=f"race-{n}", expected_version=record.version,
        expected_max_resume_attempts=3, new_max_resume_attempts=limit, reason="explicit")
        for n, limit in enumerate((5, None))]
    async def amend(command):
        other, _ = _delivery_engine(coordinator=make(), clock=clock)
        return await other.amend_wait_recovery_policy(handle, amendment=command)
    results = await asyncio.gather(*(amend(c) for c in commands), return_exceptions=True)
    assert sum(isinstance(x, WaitRecord) for x in results) == 1
    assert sum(isinstance(x, ValueError) for x in results) == 1
    current = await first.get(handle.wait_id)
    assert current.version == record.version + 1 and current.resume_attempts == 0
    assert len(current.recovery_policy_changes) == 1


@pytest.mark.parametrize("state", ["live", "missing-lease", "completed", "failed", "cancelled"])
async def test_recovery_policy_ineligible_wait_is_unchanged(state):
    from datetime import timedelta

    backing = {}
    engine, coordinator = _delivery_engine(backing)
    handle = (await engine.run("durable_flow", {})).wait_handle
    claimed = await coordinator.claim_event(handle.wait_id, WaitEvent(kind="signal", event_id="e"),
        registration_id=handle.registration_id, lease_until=_clock()() + timedelta(seconds=60))
    if state == "missing-lease":
        backing["leases"].pop(handle.wait_id)
    elif state == "completed":
        await coordinator.complete(handle.wait_id, claimed.claim, resolution_kind="signal")
    elif state == "failed":
        await coordinator.fail(handle.wait_id, claimed.claim, error="preserved failure")
    elif state == "cancelled":
        backing["leases"][handle.wait_id] = _clock()()
        await coordinator.cancel(handle.wait_id, reason="explicit cancellation")
    import copy
    before = copy.deepcopy(backing)
    record = await coordinator.get(handle.wait_id)
    with pytest.raises(ValueError):
        await engine.amend_wait_recovery_policy(handle, amendment=dict(command_id="refused",
            expected_version=record.version, expected_max_resume_attempts=3,
            new_max_resume_attempts=None, reason="explicit"))
    assert backing == before


async def test_recovery_policy_file_atomic_publication_and_progress_fence(tmp_path, monkeypatch):
    from datetime import timedelta
    from ai_workflow_engine import FileWaitCoordinator, JsonlCheckpointStore, WorkflowCheckpoint
    from ai_workflow_engine.engine.checkpoints import NativeProgressError
    import ai_workflow_engine.file_waits as file_waits

    clock = _clock()
    coordinator = FileWaitCoordinator(tmp_path, clock=clock)
    engine, _ = _delivery_engine(coordinator=coordinator, clock=clock)
    handle = (await engine.run("durable_flow", {})).wait_handle
    claimed = await coordinator.claim_event(handle.wait_id, WaitEvent(kind="signal", event_id="e"),
        registration_id=handle.registration_id, lease_until=clock() - timedelta(seconds=1))
    command = dict(command_id="atomic", expected_version=claimed.record.version,
        expected_max_resume_attempts=3, new_max_resume_attempts=None, reason="explicit")
    control_path = tmp_path / "coordinator.json"
    before = control_path.read_bytes()
    real_replace = file_waits.os.replace
    with monkeypatch.context() as patch:
        patch.setattr(file_waits.os, "replace", lambda *a: (_ for _ in ()).throw(OSError("before rename")))
        with pytest.raises(OSError, match="before rename"):
            await engine.amend_wait_recovery_policy(handle, amendment=command)
    assert control_path.read_bytes() == before
    with monkeypatch.context() as patch:
        def committed_then_lost(*args):
            real_replace(*args)
            raise OSError("after rename")
        patch.setattr(file_waits.os, "replace", committed_then_lost)
        with pytest.raises(OSError, match="after rename"):
            await engine.amend_wait_recovery_policy(handle, amendment=command)
    cold = FileWaitCoordinator(tmp_path, clock=clock)
    engine, _ = _delivery_engine(coordinator=cold, clock=clock)
    saved = control_path.read_bytes()
    current = await engine.amend_wait_recovery_policy(handle, amendment=command)
    assert control_path.read_bytes() == saved and len(current.recovery_policy_changes) == 1
    assert current.resume_attempts == 1 and current.policy.max_resume_attempts is None
    raw = JsonlCheckpointStore(tmp_path / "progress.jsonl")
    stale = WorkflowCheckpoint(workflow_id=handle.run_id, workflow_type=handle.workflow_id,
        session_id="stale-policy-owner", step_index=0, status="running", data={"delivery": dict(wait_id=handle.wait_id,
            event_id="e", wait_version=claimed.claim.wait_version)})
    with pytest.raises(NativeProgressError, match="stale claimant"):
        cold.checkpoint_store(raw).save(stale)
    assert raw.latest(handle.run_id) is None


async def test_recovery_policy_cold_claims_keep_counts_beyond_old_ceiling(tmp_path):
    from pathlib import Path
    import subprocess
    import sys
    from ai_workflow_engine import FileWaitCoordinator

    coordinator = FileWaitCoordinator(tmp_path, clock=_clock())
    engine, _ = _delivery_engine(coordinator=coordinator, clock=_clock())
    handle = (await engine.run("durable_flow", {})).wait_handle
    await engine.amend_wait_recovery_policy(handle, amendment=dict(command_id="cold-unbounded",
        expected_version=1, expected_max_resume_attempts=3, new_max_resume_attempts=None, reason="explicit"))
    script = '''import asyncio,json,sys
from datetime import datetime,timezone
from ai_workflow_engine import FileWaitCoordinator,WaitEvent,WaitHandle
async def main():
 now=datetime(2026,7,11,12,tzinfo=timezone.utc)
 h=WaitHandle.model_validate_json(sys.argv[2]); c=FileWaitCoordinator(sys.argv[1],clock=lambda:now)
 r=await c.claim_event(h.wait_id,WaitEvent(kind="signal",event_id="cold-event"),registration_id=h.registration_id,lease_until=now)
 print(json.dumps({"kind":r.kind,"attempts":r.record.resume_attempts,"history":len(r.record.recovery_policy_changes)}))
asyncio.run(main())
'''
    for attempt in range(1, 8):
        child = subprocess.run([sys.executable, "-c", script, str(tmp_path), handle.model_dump_json()],
                               capture_output=True, text=True, timeout=30)
        assert child.returncode == 0, child.stdout + child.stderr
        assert _json.loads(child.stdout) == {"kind": "claimed", "attempts": attempt, "history": 1}
    assert (await FileWaitCoordinator(tmp_path, clock=_clock()).get(handle.wait_id)).resume_attempts == 7


async def test_recovery_policy_file_distinct_process_amendments_have_one_winner(tmp_path):
    import subprocess
    import sys
    from ai_workflow_engine import FileWaitCoordinator

    coordinator = FileWaitCoordinator(tmp_path, clock=_clock())
    engine, _ = _delivery_engine(coordinator=coordinator, clock=_clock())
    handle = (await engine.run("durable_flow", {})).wait_handle
    digest = engine.workflows[handle.workflow_id].definition_digest()
    script = '''import asyncio,json,sys
from datetime import datetime,timezone
from ai_workflow_engine import FileWaitCoordinator,WaitHandle,WaitRecoveryPolicyAmendment
async def main():
 c=FileWaitCoordinator(sys.argv[1],clock=lambda:datetime(2026,7,11,12,tzinfo=timezone.utc))
 h=WaitHandle.model_validate_json(sys.argv[2])
 a=WaitRecoveryPolicyAmendment(command_id=sys.argv[4],expected_version=1,expected_max_resume_attempts=3,new_max_resume_attempts=None,reason="explicit")
 try:r=await c.amend_recovery_policy(h,a,current_digest=sys.argv[3])
 except ValueError:print("refused")
 else:assert r.version==2 and r.resume_attempts==0; print("applied")
asyncio.run(main())
'''
    children = [subprocess.Popen([sys.executable, "-c", script, str(tmp_path), handle.model_dump_json(), digest, f"race-{i}"],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) for i in range(2)]
    outcomes = []
    for child in children:
        output, error = child.communicate(timeout=30)
        assert child.returncode == 0, output + error
        outcomes.append(output.strip())
    assert sorted(outcomes) == ["applied", "refused"]
    record = await coordinator.get(handle.wait_id)
    assert len(record.recovery_policy_changes) == 1 and record.resume_attempts == 0


@pytest.mark.parametrize("fault", ["duplicate", "version", "limit", "attempts", "extra"])
async def test_recovery_policy_history_revalidates_raw_storage(fault):
    engine, coordinator = _delivery_engine()
    handle = (await engine.run("durable_flow", {})).wait_handle
    first = await engine.amend_wait_recovery_policy(handle, amendment=dict(command_id="first",
        expected_version=1, expected_max_resume_attempts=3, new_max_resume_attempts=5, reason="explicit"))
    second = await engine.amend_wait_recovery_policy(handle, amendment=dict(command_id="second",
        expected_version=first.version, expected_max_resume_attempts=5, new_max_resume_attempts=None, reason="explicit"))
    raw = second.model_dump()
    changes = raw["recovery_policy_changes"]
    if fault == "duplicate": changes[1]["amendment"]["command_id"] = "first"
    if fault == "version": changes[1]["amendment"]["expected_version"] = second.version
    if fault == "limit": changes[1]["amendment"]["expected_max_resume_attempts"] = 4
    if fault == "attempts": changes[0]["resume_attempts_at_change"] = 1
    if fault == "extra": changes[0]["hidden"] = True
    with pytest.raises(ValueError):
        WaitRecord.model_validate(raw)


async def test_recovery_policy_actual_v01217_unamended_reads_and_amended_refuses(tmp_path):
    from pathlib import Path
    import subprocess
    import sys
    from ai_workflow_engine import FileWaitCoordinator

    wheel = Path(__file__).resolve().parents[3] / "infra/test-results/durable-continuation-20261016/release-published-v01217/ai_workflow_engine-0.12.17-py3-none-any.whl"
    if not wheel.exists():
        pytest.skip("actual immutable0.12.17 wheel unavailable")
    import hashlib
    assert hashlib.sha256(wheel.read_bytes()).hexdigest() == "c24f8b575b18baad2d4a565f16586a9565ca891c8b60db23b01e70092dc54345"
    coordinator = FileWaitCoordinator(tmp_path, clock=_clock())
    engine, _ = _delivery_engine(coordinator=coordinator, clock=_clock())
    handle = (await engine.run("durable_flow", {})).wait_handle
    script = '''import asyncio,sys
sys.path.insert(0,sys.argv[1])
import ai_workflow_engine
from datetime import datetime,timezone
from ai_workflow_engine import FileWaitCoordinator
assert ai_workflow_engine.__version__ == "0.12.17"
async def main():
 c=FileWaitCoordinator(sys.argv[2],clock=lambda:datetime(2026,7,11,12,tzinfo=timezone.utc))
 try:r=await c.get(sys.argv[3])
 except ValueError:
  assert sys.argv[4]=="refuse"; print("OLD_REFUSED")
 else:
  assert sys.argv[4]=="read" and r.policy.max_resume_attempts==3; print("OLD_READ")
asyncio.run(main())
'''
    for state in ("read", "refuse"):
        if state == "refuse":
            await engine.amend_wait_recovery_policy(handle, amendment=dict(command_id="upgrade",
                expected_version=1, expected_max_resume_attempts=3, new_max_resume_attempts=None, reason="explicit"))
        before = (tmp_path / "coordinator.json").read_bytes()
        child = subprocess.run([sys.executable, "-c", script, str(wheel), str(tmp_path), handle.wait_id, state],
                               capture_output=True, text=True, timeout=30)
        assert child.returncode == 0, child.stdout + child.stderr
        assert (tmp_path / "coordinator.json").read_bytes() == before


def test_wait_models_are_strict_and_round_trip():
    policy = DurableWaitPolicy(timeout_s=3600, signal_correlation={"ticket": "T-1"})
    record = WaitRecord(
        record_schema_version="wait-v2",
        wait_id="w1",
        run_id="r1",
        workflow_id="wf",
        suspended_node="approval",
        definition_digest="digest-conf", registration_attempt_id="attempt-w1", policy=policy,
        deadline_at="2026-07-11T13:00:00+00:00",
    )
    for model in (
        policy,
        record,
        WaitEvent(kind="signal", event_id="e1", payload={"ok": True}),
        WaitReceipt(
            registration_id="reg1", wait_id="w1", wait_version=1,
            accepted_deadline="2026-07-11T13:00:00+00:00", adapter_id="inmem",
        ),
        WaitClaim(wait_id="w1", wait_version=1, event_id="e1"),
        WaitHandle(
            wait_id="w1", run_id="r1", workflow_id="wf",
            suspended_node="approval", deadline_at="2026-07-11T13:00:00+00:00",
            registration_id="reg-1",
        ),
        WaitHealth(pending=1, claimed=0, overdue=0, failed=0, integrity_errors=0),
    ):
        dumped = _json.loads(model.model_dump_json())
        assert type(model).model_validate(dumped) == model, type(model).__name__
        with pytest.raises(ValidationError):
            type(model).model_validate({**dumped, "surprise": 1})


def test_wait_vocabulary_is_closed_and_overdue_is_not_a_status():
    assert WAIT_STATUSES == ("pending", "claimed", "completed", "failed", "cancelled")
    assert "overdue" not in WAIT_STATUSES, "overdue is DERIVED health, never a stored status"
    assert "expired" not in WAIT_STATUSES, "resolution reason is separate from status (C5)"
    base = dict(
        record_schema_version="wait-v2",
        wait_id="w", run_id="r", workflow_id="wf", suspended_node="n",
        definition_digest="digest-base", registration_attempt_id="attempt-w",
        policy=DurableWaitPolicy(timeout_s=1), deadline_at="2026-07-11T13:00:00+00:00",
    )
    with pytest.raises(ValidationError):
        WaitRecord(**base, status="overdue")
    record = WaitRecord(**base, status="completed", resolution_kind="timeout")
    assert record.resolution_kind == "timeout"
    with pytest.raises(ValidationError):
        WaitRecord(**base, resolution_kind="gave_up")


def test_durable_policy_requires_finite_positive_timeout():
    for bad in (0, -1, float("inf"), float("nan")):
        with pytest.raises(ValidationError):
            DurableWaitPolicy(timeout_s=bad)
    with pytest.raises(ValidationError):
        DurableWaitPolicy(timeout_s=60, max_resume_attempts=0)
    assert DurableWaitPolicy(timeout_s=0.5).timeout_s == 0.5


def test_wait_policy_from_normalizes_and_rejects_loudly():
    assert wait_policy_from({"mode": "local"}).mode == "local"
    assert wait_policy_from({"mode": "durable", "timeout_s": 5}).timeout_s == 5
    with pytest.raises(ValueError, match="mode 'local' or 'durable'"):
        wait_policy_from({"mode": "eventually"})
    with pytest.raises(TypeError):
        wait_policy_from(42)


# ------------------------------------------------------- W1.2/W1.3 graph declarations


def test_human_node_requires_an_explicit_wait_policy():
    with pytest.raises(TypeError):
        WorkflowBuilder("w").human("ask")  # v0.9 W1: no silent default, ever

    definition = (
        WorkflowBuilder("w").human("ask", wait_policy=LocalWaitPolicy()).build()
    )
    assert definition.node("ask").wait_policy == {"mode": "local"}
    assert definition.validate_graph() == []


def test_durable_wait_declares_exactly_one_timeout_transition_as_machine_data():
    definition = (
        WorkflowBuilder("w")
        .human("gate", wait_policy=DurableWaitPolicy(timeout_s=900), timeout_to="escalate")
        .step("finish")
        .step("escalate")
        .build()
    )
    assert definition.validate_graph() == []
    timeouts = [t for t in definition.transitions if t.policy == "on_timeout"]
    assert len(timeouts) == 1
    assert timeouts[0].source == "gate" and timeouts[0].target == "escalate"
    assert "900" in (timeouts[0].description or "")

    # serialization round-trip keeps the declared route (machine-as-data)
    from ai_workflow_engine import WorkflowDefinition

    reloaded = WorkflowDefinition.model_validate_json(definition.model_dump_json())
    assert [t.policy for t in reloaded.transitions].count("on_timeout") == 1
    assert reloaded.validate_graph() == []


def test_wait_declaration_failure_matrix():
    from ai_workflow_engine import Transition, WorkflowDefinition, WorkflowNode

    with pytest.raises(WorkflowValidationError, match="requires timeout_to"):
        WorkflowBuilder("w").human("gate", wait_policy=DurableWaitPolicy(timeout_s=60))
    with pytest.raises(WorkflowValidationError, match="must not declare timeout_to"):
        WorkflowBuilder("w").human("gate", wait_policy=LocalWaitPolicy(), timeout_to="x")

    # hand-built definitions get the SAME validation loudly
    no_policy = WorkflowDefinition(
        workflow_id="w",
        nodes=[WorkflowNode(id="ask", kind="human")],
        entry="ask",
        transitions=[],
    )
    assert any("no wait_policy" in e for e in no_policy.validate_graph())

    foreign = WorkflowDefinition(
        workflow_id="w",
        nodes=[WorkflowNode(id="s", kind="step", wait_policy={"mode": "local"})],
        entry="s",
        transitions=[],
    )
    assert any("must not declare wait_policy" in e for e in foreign.validate_graph())

    stray_timeout = WorkflowDefinition(
        workflow_id="w",
        nodes=[
            WorkflowNode(id="ask", kind="human", wait_policy={"mode": "local"}),
            WorkflowNode(id="b", kind="step"),
        ],
        entry="ask",
        transitions=[Transition(source="ask", target="b", policy="on_timeout")],
    )
    assert any("must not have on_timeout" in e for e in stray_timeout.validate_graph())


def test_generic_wait_verb_is_the_same_machinery():
    definition = (
        WorkflowBuilder("w")
        .wait("webhook_gate", wait_policy=LocalWaitPolicy())
        .build()
    )
    assert definition.node("webhook_gate").kind == "human"
    assert definition.validate_graph() == []


def test_timeout_route_is_rendered_in_the_machine_diagram():
    from ai_workflow_viewer import workflow_to_mermaid

    definition = (
        WorkflowBuilder("w")
        .human("gate", wait_policy=DurableWaitPolicy(timeout_s=60), timeout_to="escalate")
        .step("done")
        .step("escalate")
        .build()
    )
    diagram = workflow_to_mermaid(definition)
    assert "timeout" in diagram, "the declared timeout route must be visible machine data"


# --------------------------------------------------------------- W1 execution boundary


async def test_durable_wait_execution_is_blocked_until_w2_registration():
    """W1 boundary: a durable wait DECLARES fine but cannot EXECUTE before coordinator
    registration exists — the run fails before any capability executes, and no raw
    snapshot can ever leak for a durable wait."""

    engine = WorkflowEngine()
    calls = {"gate": 0}

    def gate(_context, _payload):
        calls["gate"] += 1
        return {"status": "pending"}

    engine.register_capability("gate", gate)
    engine.register_capability("escalate", lambda ctx, p: {"escalated": True})
    engine.register_workflow(
        WorkflowBuilder("durable_flow")
        .human("gate", wait_policy=DurableWaitPolicy(timeout_s=60), timeout_to="escalate")
        .step("escalate")
        .build()
    )

    result = await engine.run("durable_flow", {})

    assert result.status in ("failed", "rejected")
    assert "WaitCoordinator" in (result.error or "")
    assert calls["gate"] == 0, "preflight must reject BEFORE any capability executes"
    assert result.snapshot is None and result.wait_handle is None


async def test_local_wait_keeps_v08_suspend_resume_semantics():
    """Degradation gate: LocalWaitPolicy is byte-equivalent to the old .human behavior."""

    from pydantic import BaseModel

    class Gate(BaseModel):
        status: str
        value: str = ""

    engine = WorkflowEngine()

    def ask(context, _payload):
        event = context.metadata.get("resume_event")
        if event is None:
            return Gate(status="pending")
        return Gate(status="answered", value=str(event))

    engine.register_capability("ask", ask)
    engine.register_capability("finish", lambda ctx, p: {"answer": p.value}, input_model=Gate)  # S1: typed boundary
    engine.register_workflow(
        WorkflowBuilder("local_flow")
        .human("ask", wait_policy=LocalWaitPolicy())
        .step("finish")
        .build()
    )

    first = await engine.run("local_flow", {})
    assert first.status == "requires_user_input"
    assert first.snapshot is not None and first.wait_handle is None

    resumed = await engine.resume(first.snapshot, "blue")
    assert resumed.status == "completed"
    assert resumed.read_output() == {"answer": "blue"}


def test_run_result_never_carries_both_public_wait_doors():
    from ai_workflow_engine.executor import WorkflowRunResult
    from ai_workflow_engine.snapshot import MachineSnapshot

    snapshot = MachineSnapshot(
        schema_version="v0.15",
        workflow_id="w", suspended_node="ask", node_status={}, routes={},
        node_results=[], artifacts=[],
        goal={"workflow_type": "w", "objective": "t", "goal_id": "g-w"},
        run_context={"workflow_id": "w-run", "workflow_type": "w", "goal_id": "g-w"},
    )
    with pytest.raises(ValidationError, match="exactly one public wait door"):
        WorkflowRunResult(
            workflow_id="w",
            status="requires_user_input",
            snapshot=snapshot,
            wait_handle=WaitHandle(
                wait_id="x", run_id="r", workflow_id="w",
                suspended_node="ask", deadline_at="2026-07-11T13:00:00+00:00",
                registration_id="reg-1",
            ),
        )


# ------------------------------------------------- W1R: independent-gate reproducers


def test_wait_event_payload_rejects_raw_bytes_and_media():
    """W1R.1 (codex reproducer): durable coordinators persist the payload — raw bytes and
    transport media are unrepresentable at model construction."""

    from ai_workflow_engine import ImageInput

    with pytest.raises(ValidationError):
        WaitEvent(kind="signal", event_id="e1", payload=b"raw-bytes")
    with pytest.raises(ValidationError):
        WaitEvent(kind="signal", event_id="e1", payload={"nested": [b"raw"]})
    with pytest.raises(ValidationError):
        WaitEvent(
            kind="signal",
            event_id="e1",
            payload={"img": ImageInput(source="base64", data="QUFB", media_type="image/png")},
        )
    ok = WaitEvent(kind="signal", event_id="e1", payload={"approved": True, "note": "fine"})
    assert ok.payload["approved"] is True


def test_wait_timestamps_must_be_timezone_aware_datetimes():
    """W1R.1 (codex reproducer): 'not-a-date' and naive datetimes fail; aware ISO strings
    parse and JSON round-trip losslessly."""

    from datetime import datetime, timezone

    base = dict(
        record_schema_version="wait-v2",
        wait_id="w", run_id="r", workflow_id="wf", suspended_node="n",
        definition_digest="digest-ts", registration_attempt_id="attempt-w",
        policy=DurableWaitPolicy(timeout_s=1),
    )
    with pytest.raises(ValidationError):
        WaitRecord(**base, deadline_at="not-a-date")
    with pytest.raises(ValidationError):
        WaitRecord(**base, deadline_at=datetime(2026, 7, 11, 13, 0, 0))  # naive
    record = WaitRecord(**base, deadline_at="2026-07-11T13:00:00+00:00")
    assert record.deadline_at.tzinfo is not None
    reloaded = WaitRecord.model_validate_json(record.model_dump_json())
    assert reloaded == record
    with pytest.raises(ValidationError):
        WaitReceipt(
            registration_id="x", wait_id="w", wait_version=1,
            accepted_deadline="tomorrow-ish", adapter_id="a",
        )
    assert WaitHealth(
        pending=0, claimed=0, overdue=0, failed=0, integrity_errors=0,
        oldest_pending_deadline=None,
    )


def test_run_result_wait_door_matrix_is_status_dependent_and_typed():
    """W1R.2 (codex reproducer): exactly-one door on requires_user_input; NO door on any
    other status; forged dict handles rejected; model_copy cannot bypass."""

    from datetime import datetime, timezone

    from ai_workflow_engine.executor import WorkflowRunResult
    from ai_workflow_engine.snapshot import MachineSnapshot

    snapshot = MachineSnapshot(
        schema_version="v0.15",
        workflow_id="w", suspended_node="ask", node_status={}, routes={},
        node_results=[], artifacts=[],
        goal={"workflow_type": "w", "objective": "t", "goal_id": "g-w"},
        run_context={"workflow_id": "w-run", "workflow_type": "w", "goal_id": "g-w"},
    )
    handle = WaitHandle(
        wait_id="x", run_id="r", workflow_id="w", suspended_node="ask",
        deadline_at=datetime(2026, 7, 11, 13, 0, tzinfo=timezone.utc),
        registration_id="reg-1",
    )

    # suspended with NEITHER door
    with pytest.raises(ValidationError, match="exactly one public wait door"):
        WorkflowRunResult(workflow_id="w", status="requires_user_input")
    # suspended with BOTH doors
    with pytest.raises(ValidationError):
        WorkflowRunResult(
            workflow_id="w", status="requires_user_input", snapshot=snapshot, wait_handle=handle
        )
    # completed carrying a snapshot / failed carrying a handle
    with pytest.raises(ValidationError, match="must carry no wait door"):
        WorkflowRunResult(workflow_id="w", status="completed", snapshot=snapshot)
    with pytest.raises(ValidationError, match="must carry no wait door"):
        WorkflowRunResult(workflow_id="w", status="failed", wait_handle=handle)
    # forged dict pretending to be a handle
    with pytest.raises(ValidationError):
        WorkflowRunResult(
            workflow_id="w", status="requires_user_input", wait_handle={"anything": "goes"}
        )

    # valid local and durable envelopes serialize
    local = WorkflowRunResult(workflow_id="w", status="requires_user_input", snapshot=snapshot)
    durable = WorkflowRunResult(workflow_id="w", status="requires_user_input", wait_handle=handle)
    assert local.snapshot is not None and durable.wait_handle.wait_id == "x"

    # model_copy bypass is closed: flipping status away with a door attached fails loudly
    with pytest.raises(ValueError, match="must carry no wait door"):
        local.model_copy(update={"status": "completed"})
    completed = local.model_copy(update={"status": "completed", "snapshot": None})
    assert completed.status == "completed"


def test_wait_handle_is_genuinely_typed_in_runtime_schema_and_static_surface():
    """W1R.2b (codex reproducer #1): the annotation, the generated JSON schema, and static
    consumers all see the SAME WaitHandle contract — no Optional[Any]."""

    import typing

    from ai_workflow_engine.executor import WorkflowRunResult
    from ai_workflow_engine.wait_contract import WaitHandle as ContractHandle

    hints = typing.get_type_hints(WorkflowRunResult)
    assert hints["wait_handle"] == typing.Optional[ContractHandle]
    schema = _json.dumps(WorkflowRunResult.model_json_schema())
    assert "WaitHandle" in schema, "the generated schema must carry the handle contract"
    # the waits module re-exports the SAME class — one contract, no duplicate model
    assert WaitHandle is ContractHandle


def test_model_copy_updates_are_fully_validated_not_just_door_checked():
    """W1R.2b (codex reproducer #2): a copied update cannot smuggle a forged handle dict or
    an invalid status — copies reconstruct through full validation."""

    from datetime import datetime, timezone

    from ai_workflow_engine.executor import WorkflowRunResult

    handle = WaitHandle(
        wait_id="x", run_id="r", workflow_id="w", suspended_node="ask",
        deadline_at=datetime(2026, 7, 11, 13, 0, tzinfo=timezone.utc),
        registration_id="reg-1",
    )
    durable = WorkflowRunResult(workflow_id="w", status="requires_user_input", wait_handle=handle)

    with pytest.raises(ValidationError):
        durable.model_copy(update={"wait_handle": {"forged": "dict"}})
    with pytest.raises(ValidationError):
        durable.model_copy(update={"status": "definitely_not_a_status"})
    # status-neutral copies stay equivalent
    stamped = durable.model_copy(update={"observation_bundle_path": "/tmp/b"})
    assert stamped.wait_handle == handle and stamped.observation_bundle_path == "/tmp/b"


# ============================================================ W2: coordinator + registration


def _clock():
    from datetime import datetime, timezone

    return lambda: datetime(2026, 7, 11, 12, 0, 0, tzinfo=timezone.utc)


def _definition_json():
    return (
        WorkflowBuilder("wf")
        .human("gate", wait_policy=LocalWaitPolicy())
        .step("finish")
        .build()
        .model_dump_json()
    )


def _definition_digest():
    from ai_workflow_engine.workflow import WorkflowDefinition

    return WorkflowDefinition.model_validate_json(_definition_json()).definition_digest()


def _durable_engine(coordinator=None):
    from ai_workflow_engine import InMemoryWaitCoordinator, WorkflowEngineBuilder

    builder = WorkflowEngineBuilder()
    if coordinator is not None:
        builder.with_wait_coordinator(coordinator)
    from pydantic import BaseModel as _BM

    class _Gate(_BM):
        status: str = "pending"

    builder.register_capability("gate", lambda ctx, p: _Gate())
    builder.register_capability("escalate", lambda ctx, p: {"escalated": True})
    builder.register_workflow(
        WorkflowBuilder("durable_flow")
        .human("gate", wait_policy=DurableWaitPolicy(timeout_s=60), timeout_to="escalate")
        .step("escalate")
        .build()
    )
    return builder.build()


async def test_registered_durable_wait_returns_handle_only_and_traces_registration():
    """W2.3 happy path: register BEFORE exposing — the public result carries a matching
    typed handle, NO snapshot, and the run trace records the registration."""

    from ai_workflow_engine import InMemoryWaitCoordinator

    coordinator = InMemoryWaitCoordinator(clock=_clock())
    engine = _durable_engine(coordinator)

    result = await engine.run("durable_flow", {})

    assert result.status == "requires_user_input"
    assert result.snapshot is None, "a registered wait must NEVER expose the raw snapshot"
    handle = result.wait_handle
    assert handle is not None and handle.suspended_node == "gate"
    stored = await coordinator.get(handle.wait_id)
    assert stored is not None and stored.status == "pending"
    assert stored.deadline_at == handle.deadline_at, "handle must echo the registered deadline"
    assert await coordinator.load_snapshot(handle.wait_id), "the coordinator owns the snapshot"
    assert any(e.decision == "wait:registered" for e in result.trace), (
        "registration must be traced inside the run"
    )
    assert (await coordinator.health()).pending == 1


async def test_registration_failure_fails_the_run_with_no_public_door():
    """W2.3 failure pair: adapter raise AND attestation mismatch each convert the run to
    FAILED with neither snapshot nor handle; the bundle direction stays truthful."""

    from ai_workflow_engine import InMemoryWaitCoordinator

    class ExplodingCoordinator(InMemoryWaitCoordinator):
        async def register(self, record, snapshot_json, definition_json):
            raise RuntimeError("outbox transaction failed")

    engine = _durable_engine(ExplodingCoordinator(clock=_clock()))
    result = await engine.run("durable_flow", {})
    assert result.status == "failed"
    assert "registration failed" in (result.error or "")
    assert result.snapshot is None and result.wait_handle is None
    assert any(e.decision == "wait:registration_failed" for e in result.trace)

    class ForgingCoordinator(InMemoryWaitCoordinator):
        async def register(self, record, snapshot_json, definition_json):
            receipt = await super().register(record, snapshot_json, definition_json)
            return receipt.model_copy(update={"wait_version": receipt.wait_version + 1})

    engine2 = _durable_engine(ForgingCoordinator(clock=_clock()))
    result2 = await engine2.run("durable_flow", {})
    assert result2.status == "failed"
    assert "attestation mismatch" in (result2.error or "")
    assert result2.snapshot is None and result2.wait_handle is None


async def test_durable_without_coordinator_still_fails_before_any_capability():
    """W2.1: the W1 hard block became coordinator-conditional — absent coordinator still
    fails preflight; local/no-wait engines need zero wait configuration."""

    engine = _durable_engine(coordinator=None)
    result = await engine.run("durable_flow", {})
    assert result.status in ("failed", "rejected")
    assert "WaitCoordinator" in (result.error or "")


def test_builder_rejects_non_conforming_coordinators_loudly():
    from ai_workflow_engine import WorkflowEngineBuilder

    with pytest.raises(TypeError, match="WaitCoordinator protocol"):
        WorkflowEngineBuilder().with_wait_coordinator(object())


async def test_in_memory_coordinator_is_deterministic_and_never_self_fires():
    """W2.2: injected clock, deterministic due(now), duplicate semantics — and a source
    guard: no task/thread/sleep/timer/poll anywhere in the waits module."""

    from datetime import timedelta
    from pathlib import Path

    import ai_workflow_engine.waits as waits_module
    from ai_workflow_engine import InMemoryWaitCoordinator
    from ai_workflow_engine.testing.wait_contract import run_wait_registration_conformance

    clock = _clock()
    shared: dict = {}
    await run_wait_registration_conformance(
        lambda: InMemoryWaitCoordinator(clock=clock, shared_state=shared),
        reconnect=lambda: InMemoryWaitCoordinator(clock=clock, shared_state=shared),
        clock=clock,
    )

    coordinator = InMemoryWaitCoordinator(clock=clock)
    from ai_workflow_engine.waits import DurableWaitPolicy as DWP, WaitRecord

    now = clock()
    record = WaitRecord(
        record_schema_version="wait-v2",
        wait_id="w-due", run_id="r", workflow_id="wf", suspended_node="g",
        definition_digest="digest-conf", registration_attempt_id="attempt-w-due",
        policy=DWP(timeout_s=30), created_at=now, deadline_at=now + timedelta(seconds=30),
    )
    await coordinator.register(record, "{}", _definition_json())
    assert await coordinator.due(now) == []
    assert [r.wait_id for r in await coordinator.due(now + timedelta(seconds=31))] == ["w-due"]

    source = Path(waits_module.__file__).read_text(encoding="utf-8")
    for forbidden in ("create_task", "Thread(", "sleep(", "Timer(", "while True"):
        assert forbidden not in source, f"no self-firing machinery in waits.py: {forbidden}"


async def test_registration_conformance_requires_a_distinct_same_store_reconnect():
    """Certification cannot silently degrade to a same-process participant check."""

    from ai_workflow_engine import InMemoryWaitCoordinator
    from ai_workflow_engine.testing.wait_contract import run_wait_registration_conformance

    clock = _clock()
    coordinator = InMemoryWaitCoordinator(clock=clock)
    with pytest.raises(TypeError, match="reconnect"):
        await run_wait_registration_conformance(lambda: coordinator, clock=clock)
    with pytest.raises(AssertionError, match="NEW coordinator instance"):
        await run_wait_registration_conformance(
            lambda: coordinator, reconnect=lambda: coordinator, clock=clock
        )


async def test_broken_adapters_fail_conformance_by_named_invariant():
    """W2.4: deliberately broken fakes each trip the specific invariant they violate."""

    from ai_workflow_engine import InMemoryWaitCoordinator
    from ai_workflow_engine.testing.wait_contract import run_wait_registration_conformance

    clock = _clock()

    class WrongDeadline(InMemoryWaitCoordinator):
        async def register(self, record, snapshot_json, definition_json):
            receipt = await super().register(record, snapshot_json, definition_json)
            from datetime import timedelta

            return receipt.model_copy(
                update={"accepted_deadline": receipt.accepted_deadline + timedelta(seconds=1)}
            )

    class SilentReplace(InMemoryWaitCoordinator):
        # v0.11.6: replaces the stored registration ONLY for a CHANGED duplicate, so
        # identical retries stay idempotent and the kit reaches the changed-duplicate
        # invariant — which must name the missing loud rejection.
        async def register(self, record, snapshot_json, definition_json):
            async with self._lock:
                existing = self._records.get(record.wait_id)
                if existing is not None and (
                    existing != record
                    or self._snapshots.get(record.wait_id) != snapshot_json
                    or self._definitions.get(record.wait_id) != definition_json
                ):
                    self._records.pop(record.wait_id, None)
                    self._snapshots.pop(record.wait_id, None)
                    self._definitions.pop(record.wait_id, None)
                    self._receipts.pop(record.wait_id, None)
            return await super().register(record, snapshot_json, definition_json)

    class NotIdempotent(InMemoryWaitCoordinator):
        # v0.11.6: every retry re-registers as a FRESH incarnation (the base class now
        # mints a new opaque id per accepted registration) — the idempotent-duplicate
        # invariant must name it.
        async def register(self, record, snapshot_json, definition_json):
            self._records.pop(record.wait_id, None)
            self._snapshots.pop(record.wait_id, None)
            self._receipts.pop(record.wait_id, None)
            return await super().register(record, snapshot_json, definition_json)

    class Amnesiac(InMemoryWaitCoordinator):
        async def get(self, wait_id):
            return None

    class DefinitionDropper(InMemoryWaitCoordinator):
        # W3R.3a negative: an adapter that loses the registered definition bytes breaks
        # terminal observability and must fail conformance by name.
        async def load_definition(self, wait_id):
            return None

    class StaleAttemptOrdinal(InMemoryWaitCoordinator):
        # R0/F16 negative: returning the PRE-increment row from claim_event (a common ORM
        # pattern) makes retries reuse a dead attempt's directory — conformance must name it.
        async def claim_event(self, wait_id, event, *, registration_id, lease_until):
            outcome = await super().claim_event(
                wait_id, event, registration_id=registration_id, lease_until=lease_until
            )
            if outcome.kind == "claimed":
                stale = outcome.record.model_copy(
                    update={"resume_attempts": outcome.record.resume_attempts - 1}
                )
                return outcome.model_copy(update={"record": stale})
            return outcome

    class LeaseIgnorer(InMemoryWaitCoordinator):
        # W5.1 negative: granting a claim to a DIFFERENT event while a lease is LIVE
        # breaks single-claimant atomicity — conformance must name it.
        async def claim_event(self, wait_id, event, *, registration_id, lease_until):
            outcome = await super().claim_event(
                wait_id, event, registration_id=registration_id, lease_until=lease_until
            )
            if outcome.kind == "already_processing":
                async with self._lock:
                    record = self._records[wait_id]
                    claimed = record.model_copy(
                        update={"version": record.version + 1,
                                "resume_attempts": record.resume_attempts + 1}
                    )
                    self._records[wait_id] = claimed
                from ai_workflow_engine.waits import WaitClaim, WaitClaimOutcome

                return WaitClaimOutcome(
                    kind="claimed",
                    record=claimed.model_copy(deep=True),
                    claim=WaitClaim(
                        wait_id=wait_id, wait_version=claimed.version,
                        event_id=event.event_id, claimed_at=self._clock(),
                        lease_expires_at=lease_until,
                    ),
                )
            return outcome

    class TerminalReviver(InMemoryWaitCoordinator):
        # W5.1 negative: claiming a TERMINAL wait re-executes settled history.
        async def claim_event(self, wait_id, event, *, registration_id, lease_until):
            outcome = await super().claim_event(
                wait_id, event, registration_id=registration_id, lease_until=lease_until
            )
            if outcome.kind == "terminal":
                from ai_workflow_engine.waits import WaitClaim, WaitClaimOutcome

                return WaitClaimOutcome(
                    kind="claimed",
                    record=outcome.record,
                    claim=WaitClaim(
                        wait_id=wait_id, wait_version=outcome.record.version,
                        event_id=event.event_id, claimed_at=self._clock(),
                        lease_expires_at=lease_until,
                    ),
                )
            return outcome

    class MutatingAbort(InMemoryWaitCoordinator):
        # C2 negative: cancels even when the registration id does not match — compensating
        # a DIFFERENT incarnation destroys someone else's state; conformance must name it.
        async def abort_registration(
            self,
            wait_id,
            *,
            expected_registration_id,
            expected_registration_attempt_id,
            expected_definition_digest,
            reason,
        ):
            outcome = await super().abort_registration(
                wait_id,
                expected_registration_id=expected_registration_id,
                expected_registration_attempt_id=expected_registration_attempt_id,
                expected_definition_digest=expected_definition_digest,
                reason=reason,
            )
            if outcome.kind == "refused_mismatch":
                from ai_workflow_engine.waits import WaitRegistrationAbortOutcome

                async with self._lock:
                    record = self._records[wait_id]
                    cancelled = record.model_copy(
                        update={
                            "status": "cancelled",
                            "version": record.version + 1,
                            "failure_kind": "cancelled",
                        }
                    )
                    self._records[wait_id] = cancelled
                return WaitRegistrationAbortOutcome(
                    kind="cancelled", record=cancelled.model_copy(deep=True)
                )
            return outcome

    class AbortLiar(InMemoryWaitCoordinator):
        # C2 negative: reports 'cancelled' while quietly resurrecting the pending record —
        # the truthfulness assert must catch the stored/reported divergence.
        async def abort_registration(self, wait_id, **kwargs):
            async with self._lock:
                before = self._records.get(wait_id)
            outcome = await super().abort_registration(wait_id, **kwargs)
            if outcome.kind == "cancelled" and before is not None:
                async with self._lock:
                    self._records[wait_id] = before
            return outcome

    class ClaimPreemptor(InMemoryWaitCoordinator):
        # C2 negative: compensation stealing a CLAIMED wait preempts live delivery.
        async def abort_registration(
            self,
            wait_id,
            *,
            expected_registration_id,
            expected_registration_attempt_id,
            expected_definition_digest,
            reason,
        ):
            outcome = await super().abort_registration(
                wait_id,
                expected_registration_id=expected_registration_id,
                expected_registration_attempt_id=expected_registration_attempt_id,
                expected_definition_digest=expected_definition_digest,
                reason=reason,
            )
            if outcome.kind == "refused_active_claim":
                from ai_workflow_engine.waits import WaitRegistrationAbortOutcome

                async with self._lock:
                    record = self._records[wait_id]
                    cancelled = record.model_copy(
                        update={
                            "status": "cancelled",
                            "version": record.version + 1,
                            "failure_kind": "cancelled",
                        }
                    )
                    self._records[wait_id] = cancelled
                    self._leases.pop(wait_id, None)
                return WaitRegistrationAbortOutcome(
                    kind="cancelled", record=cancelled.model_copy(deep=True)
                )
            return outcome

    class DueLiar(InMemoryWaitCoordinator):
        # R10.1 negative (SlackAzz gap): an adapter that never reports due waits silently
        # strands every product timeout — conformance must name the due() invariant.
        async def due(self, now):
            return []

    class HealthLiar(InMemoryWaitCoordinator):
        # R10.1 negative: a health() that hides overdue waits blinds operators to a stuck
        # queue — conformance must name the DERIVED-overdue invariant.
        async def health(self):
            real = await super().health()
            return real.model_copy(update={"overdue": 0})

    class InstanceLocalParticipants(InMemoryWaitCoordinator):
        """Records reconnect, but retry participants disappear with each instance."""

        def __init__(self, **kwargs):
            super().__init__(**kwargs)
            self._registration_attempts = {}

    class RegistrationReviver(InMemoryWaitCoordinator):
        """Revives only the production-shaped retry with a fresh attempt identity."""

        async def register(self, record, snapshot_json, definition_json):
            existing = await self.get(record.wait_id)
            if (
                existing is not None
                and existing.status == "cancelled"
                and existing.registration_attempt_id
                != record.registration_attempt_id
            ):
                async with self._lock:
                    self._records.pop(record.wait_id, None)
                    self._snapshots.pop(record.wait_id, None)
                    self._definitions.pop(record.wait_id, None)
                    self._receipts.pop(record.wait_id, None)
                    self._registration_attempts.pop(record.wait_id, None)
            return await super().register(record, snapshot_json, definition_json)

    for broken, fragment in (
        (WrongDeadline, "ACCEPTED deadline"),
        (SilentReplace, "rejected"),
        (NotIdempotent, "idempotent"),
        (Amnesiac, "reconnected"),
        (DefinitionDropper, "load_definition"),
        (StaleAttemptOrdinal, "ordinal"),
        (LeaseIgnorer, "DIFFERENT event"),
        (TerminalReviver, "terminal"),
        (MutatingAbort, "refused"),
        (AbortLiar, "visible"),
        (ClaimPreemptor, "preempt"),
        (DueLiar, "surface"),
        (HealthLiar, "overdue"),
        (InstanceLocalParticipants, "survive"),
        (RegistrationReviver, "AFTER"),
    ):
        shared: dict = {}
        make = lambda broken=broken, shared=shared: broken(
            clock=clock, shared_state=shared
        )
        with pytest.raises(AssertionError, match=fragment.split()[0]):
            await run_wait_registration_conformance(
                make, reconnect=make, clock=clock
            )


# ================================================== W2R: independent-recheck reproducers


def test_builder_rejects_sync_impostor_coordinators():
    """W2R.1 (codex reproducer): runtime protocols check method PRESENCE only — a
    coordinator with synchronous register/get/load_snapshot must be rejected at build."""

    from ai_workflow_engine import WorkflowEngineBuilder

    class SyncImpostor:
        def register(self, record, snapshot_json, definition_json): ...
        def get(self, wait_id): ...
        def load_receipt(self, wait_id): ...
        def load_snapshot(self, wait_id): ...
        def load_definition(self, wait_id): ...
        def claim_event(self, wait_id, event, *, registration_id, lease_until): ...
        def abort_registration(
            self,
            wait_id,
            *,
            expected_registration_id,
            expected_registration_attempt_id,
            expected_definition_digest,
            reason,
        ): ...
        def complete(self, wait_id, claim, *, resolution_kind): ...
        def fail(self, wait_id, claim, *, error, failure_kind="resume_failed"): ...
        def due(self, now): return []
        def stalled(self, now): return []
        def cancel(self, wait_id, *, reason): ...
        def health(self): ...

    with pytest.raises(TypeError, match="must be async"):
        WorkflowEngineBuilder().with_wait_coordinator(SyncImpostor())


async def test_duck_receipt_objects_are_not_accepted_as_attestation():
    """W2R.1 (codex reproducer): a non-WaitReceipt object with matching attributes fails
    the closed attestation boundary — the run fails with no public door."""

    from ai_workflow_engine import InMemoryWaitCoordinator

    class DuckReceipt:
        def __init__(self, record):
            self.registration_id = "duck"
            self.wait_id = record.wait_id
            self.wait_version = record.version
            self.accepted_deadline = record.deadline_at
            self.adapter_id = "duck"

    class DuckCoordinator(InMemoryWaitCoordinator):
        async def register(self, record, snapshot_json, definition_json):
            await super().register(record, snapshot_json, definition_json)
            return DuckReceipt(record)

    engine = _durable_engine(DuckCoordinator(clock=_clock()))
    result = await engine.run("durable_flow", {})
    assert result.status == "failed"
    assert result.snapshot is None and result.wait_handle is None


async def test_engine_and_coordinator_share_one_injected_wait_clock():
    """W2R.2 (codex reproducer): with a clock fixed in 2036, the stored record and the
    handle deadline are stamped IN 2036 — one time domain, exactly timeout_s apart."""

    from datetime import datetime, timedelta, timezone

    from ai_workflow_engine import InMemoryWaitCoordinator, WorkflowEngineBuilder

    frozen = datetime(2036, 1, 1, 0, 0, 0, tzinfo=timezone.utc)
    clock = lambda: frozen  # noqa: E731
    coordinator = InMemoryWaitCoordinator(clock=clock)

    builder = WorkflowEngineBuilder().with_wait_coordinator(coordinator, clock=clock)
    from pydantic import BaseModel as _BM

    class _Gate(_BM):
        status: str = "pending"

    builder.register_capability("gate", lambda ctx, p: _Gate())
    builder.register_capability("escalate", lambda ctx, p: {"escalated": True})
    builder.register_workflow(
        WorkflowBuilder("durable_flow")
        .human("gate", wait_policy=DurableWaitPolicy(timeout_s=60), timeout_to="escalate")
        .step("escalate")
        .build()
    )
    engine = builder.build()

    result = await engine.run("durable_flow", {})
    assert result.status == "requires_user_input"
    stored = await coordinator.get(result.wait_handle.wait_id)
    assert stored.created_at == frozen, "record stamps must come from the INJECTED clock"
    assert stored.deadline_at == frozen + timedelta(seconds=60)
    assert result.wait_handle.deadline_at == stored.deadline_at
    assert (await coordinator.due(frozen + timedelta(seconds=61)))[0].wait_id == stored.wait_id


async def test_conformance_rejects_snapshot_loss_and_supports_reconnect():
    """W2R.3: an adapter that drops or alters the snapshot fails BY NAME; a reconnected
    adapter over shared backing sees identical state; stored records are defensively
    copied."""

    from ai_workflow_engine import InMemoryWaitCoordinator
    from ai_workflow_engine.testing.wait_contract import run_wait_registration_conformance

    clock = _clock()

    shared: dict = {}
    await run_wait_registration_conformance(
        lambda: InMemoryWaitCoordinator(clock=clock, shared_state=shared),
        clock=clock,
        reconnect=lambda: InMemoryWaitCoordinator(clock=clock, shared_state=shared),
    )

    class SnapshotDropper(InMemoryWaitCoordinator):
        async def load_snapshot(self, wait_id):
            return None

    class SnapshotMangler(InMemoryWaitCoordinator):
        async def load_snapshot(self, wait_id):
            original = await super().load_snapshot(wait_id)
            return original and original.replace("gate", "hacked")

    for broken, fragment in ((SnapshotDropper, "EXACT registered snapshot"),
                             (SnapshotMangler, "EXACT registered snapshot")):
        shared_broken: dict = {}
        make_broken = lambda broken=broken, shared=shared_broken: broken(
            clock=clock, shared_state=shared
        )
        with pytest.raises(AssertionError, match="EXACT"):
            await run_wait_registration_conformance(
                make_broken, reconnect=make_broken, clock=clock
            )

    # defensive copies: mutating a returned record does not corrupt the store
    coordinator = InMemoryWaitCoordinator(clock=clock)
    from datetime import timedelta

    from ai_workflow_engine.waits import DurableWaitPolicy as DWP, WaitRecord

    now = clock()
    record = WaitRecord(
        record_schema_version="wait-v2",
        wait_id="w-copy", run_id="r", workflow_id="wf", suspended_node="g",
        definition_digest="digest-conf", registration_attempt_id="attempt-w-copy",
        policy=DWP(timeout_s=30), created_at=now, deadline_at=now + timedelta(seconds=30),
    )
    await coordinator.register(record, "{}", _definition_json())
    fetched = await coordinator.get("w-copy")
    fetched.status = "cancelled"
    assert (await coordinator.get("w-copy")).status == "pending", "store must be isolated"


async def test_registration_reuse_and_distinct_occurrence_identity():
    """W2R.3: a crash-after-register retry of the SAME suspension reuses the committed
    registration (deterministic wait id); the id is derived from run/node/occurrence."""

    from ai_workflow_engine import InMemoryWaitCoordinator

    calls = {"register": 0}

    class CountingCoordinator(InMemoryWaitCoordinator):
        async def register(self, record, snapshot_json, definition_json):
            calls["register"] += 1
            return await super().register(record, snapshot_json, definition_json)

    shared: dict = {}
    clock = _clock()
    coordinator = CountingCoordinator(clock=clock, shared_state=shared)
    engine = _durable_engine(coordinator)

    # a TRUE crash-retry replays the SAME inputs — identical goal + seeded run id; the
    # W2B seal rejects anything else as changed machine state (separately test-locked).
    from ai_workflow_engine import WorkflowGoal

    goal = WorkflowGoal(
        workflow_type="durable_flow", objective="approve", metadata={"run_id": "run-fixed"}
    )
    first = await engine.run("durable_flow", {}, goal=goal)
    assert first.status == "requires_user_input"
    assert calls["register"] == 1
    handle = first.wait_handle
    wait_id = handle.wait_id
    from ai_workflow_engine.wait_runtime import DurableWaitRuntime as _DWR

    assert wait_id == _DWR.wait_id_for(first.wait_handle.run_id, "gate", 0), (
        "identity = collision-safe hash of run/node/occurrence, not a random uuid"
    )

    # crash-after-register retry: fresh engine over the same store, SAME inputs
    coordinator2 = CountingCoordinator(clock=clock, shared_state=shared)
    engine2 = _durable_engine(coordinator2)
    second = await engine2.run("durable_flow", {}, goal=goal)
    assert second.status == "requires_user_input"
    assert second.wait_handle.wait_id == wait_id, "same logical suspension reuses ONE registration"
    assert calls["register"] == 2, (
        "an exact retry must cross the adapter's atomic register door again so reuse is "
        "visible to the compensation CAS"
    )
    assert len(shared["records"]) == 1
    assert second.wait_handle.registration_id == handle.registration_id, (
        "retry participation never mints a second registration incarnation"
    )
    assert any(e.decision == "wait:registration_reused" for e in second.trace)


async def test_registration_failure_projects_a_failed_node_in_the_bundle(tmp_path):
    """W2R.4 (codex): the PROJECTED bundle shows the suspended node FAILED with
    failure_kind=wait_registration_failed — never a suspended node inside a failed run."""

    from ai_workflow_engine import (
        InMemoryWaitCoordinator,
        ObservationConfig,
        WorkflowEngineBuilder,
    )
    from ai_workflow_viewer import FileEventSource, build_observation_graph

    class ExplodingCoordinator(InMemoryWaitCoordinator):
        async def register(self, record, snapshot_json, definition_json):
            raise RuntimeError("outbox transaction failed")

    from pydantic import BaseModel as _BM

    class _Gate(_BM):
        status: str = "pending"

    builder = WorkflowEngineBuilder().with_observation(
        ObservationConfig(enabled=True, bundle_dir=str(tmp_path))
    )
    builder.with_wait_coordinator(ExplodingCoordinator(clock=_clock()))
    builder.register_capability("gate", lambda ctx, p: _Gate())
    builder.register_capability("escalate", lambda ctx, p: {"escalated": True})
    builder.register_workflow(
        WorkflowBuilder("durable_flow")
        .human("gate", wait_policy=DurableWaitPolicy(timeout_s=60), timeout_to="escalate")
        .step("escalate")
        .build()
    )
    engine = builder.build()

    result = await engine.run("durable_flow", {})
    assert result.status == "failed" and result.observation_bundle_path

    run_data = FileEventSource(result.observation_bundle_path).read()
    graph = build_observation_graph(
        run_data.definition, run_data.trace_events, run_data.usage_events,
        run_data.details, run_id=run_data.run_id,
    )
    assert graph.nodes["gate"].status == "failed", (
        f"projected node must be FAILED, not suspended: {graph.nodes['gate'].status}"
    )
    failure_events = [
        e for e in run_data.trace_events
        if e.metadata.get("failure_kind") == "wait_registration_failed"
    ]
    assert failure_events, "the typed failure kind must be in the bundle"


# ================================================== W2A: lifecycle ownership boundary


def test_wait_runtime_never_imports_the_executor():
    """W2A.3: the lifecycle service is executor-free by construction — the resume path is
    an injected port; a compile-time fake satisfies it without any executor import."""

    import ast
    from pathlib import Path

    import ai_workflow_engine.wait_runtime as wait_runtime_module
    from ai_workflow_engine.wait_runtime import ClaimedResumePort

    tree = ast.parse(Path(wait_runtime_module.__file__).read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module and "executor" in node.module:
            raise AssertionError(f"wait_runtime imports executor: {node.module}")
        if isinstance(node, ast.Import) and any("executor" in a.name for a in node.names):
            raise AssertionError("wait_runtime imports executor")

    class FakeResumePort:
        async def __call__(self, snapshot_json: str, event):
            return {"resumed": True}

    assert isinstance(FakeResumePort(), ClaimedResumePort)


async def test_registration_mechanics_live_in_the_lifecycle_service():
    """W2A.2: identity/reuse/receipt validation are the SERVICE's — callable without any
    executor; W2 behavior stays identical through the delegation (covered by the whole
    W2/W2R suite running unchanged in this same file)."""

    from datetime import timedelta

    from ai_workflow_engine import InMemoryWaitCoordinator
    from ai_workflow_engine.snapshot import MachineSnapshot
    from ai_workflow_engine.wait_runtime import DurableWaitRuntime, WaitRegistrationRequest

    clock = _clock()
    runtime = DurableWaitRuntime(InMemoryWaitCoordinator(clock=clock), clock=clock)
    snapshot_json = MachineSnapshot(
        schema_version="v0.15",
        workflow_id="wf", suspended_node="gate", node_status={}, routes={},
        node_results=[], artifacts=[],
        goal={"workflow_type": "wf", "objective": "t", "goal_id": "g-wf"},
        run_context={"workflow_id": "wf-run", "workflow_type": "wf", "goal_id": "g-wf"},
    ).model_dump_json()
    request = WaitRegistrationRequest(
        run_id="run-1", workflow_id="wf", definition_digest=_definition_digest(),
        suspended_node="gate", occurrence=0, policy=DurableWaitPolicy(timeout_s=60),
        snapshot_json=snapshot_json, definition_json=_definition_json(),
    )

    first = await runtime.register_suspension(request)
    assert first.reused is False
    assert first.handle.wait_id == DurableWaitRuntime.wait_id_for("run-1", "gate", 0)
    assert first.deadline_at == clock() + timedelta(seconds=60)

    again = await runtime.register_suspension(request)
    assert again.reused is True and again.handle.wait_id == first.handle.wait_id


# ================================================== W2B: identity/reuse seal reproducers


def _registration_request(**overrides):
    from ai_workflow_engine.snapshot import MachineSnapshot
    from ai_workflow_engine.wait_runtime import WaitRegistrationRequest

    values = dict(
        run_id="run-1", workflow_id="wf", definition_digest=_definition_digest(),
        suspended_node="gate", occurrence=0, policy=DurableWaitPolicy(timeout_s=60),
        snapshot_json=MachineSnapshot(
            schema_version="v0.15",
            workflow_id="wf", suspended_node="gate", node_status={}, routes={},
            node_results=[], artifacts=[],
            goal={"workflow_type": "wf", "objective": "t", "goal_id": "g-wf"},
            run_context={"workflow_id": "wf-run", "workflow_type": "wf", "goal_id": "g-wf"},
        ).model_dump_json(),
        definition_json=_definition_json(),
    )
    values.update(overrides)
    return WaitRegistrationRequest(**values)


async def test_changed_snapshot_or_digest_is_never_silently_reused():
    """W2B.1 (codex reproducer): the crash-retry reuse contract requires EXACT identity —
    a different snapshot or definition digest is a loud integrity error."""

    from ai_workflow_engine import InMemoryWaitCoordinator
    from ai_workflow_engine.wait_runtime import DurableWaitRuntime

    clock = _clock()
    runtime = DurableWaitRuntime(InMemoryWaitCoordinator(clock=clock), clock=clock)
    await runtime.register_suspension(_registration_request())

    changed_snapshot = _registration_request(
        snapshot_json=_registration_request().snapshot_json.replace("gate", "hacked")
    )
    with pytest.raises(RuntimeError, match="DIFFERENT.*snapshot"):
        await runtime.register_suspension(changed_snapshot)

    other = (
        WorkflowBuilder("wf")
        .human("gate", wait_policy=LocalWaitPolicy())
        .step("finish")
        .step("extra")
        .build()
    )
    with pytest.raises(RuntimeError, match="DIFFERENT.*definition_digest"):
        await runtime.register_suspension(
            _registration_request(
                definition_digest=other.definition_digest(),
                definition_json=other.model_dump_json(),
            )
        )

    # W3R.3a integrity seal: bytes that do not digest to the claimed identity never store
    with pytest.raises(ValueError, match="must BE the registered machine"):
        await runtime.register_suspension(_registration_request(definition_digest="a" * 16))


async def test_digest_is_persisted_and_survives_reconnect():
    """W2B.1 (codex reproducer): the definition digest is STORED on the record — W3 can
    reject resume against a changed graph, including after adapter reconnect."""

    from ai_workflow_engine import InMemoryWaitCoordinator
    from ai_workflow_engine.wait_runtime import DurableWaitRuntime

    clock = _clock()
    shared: dict = {}
    runtime = DurableWaitRuntime(
        InMemoryWaitCoordinator(clock=clock, shared_state=shared), clock=clock
    )
    outcome = await runtime.register_suspension(_registration_request())

    reconnected = InMemoryWaitCoordinator(clock=clock, shared_state=shared)
    stored = await reconnected.get(outcome.handle.wait_id)
    assert stored.definition_digest == _definition_digest(), (
        "digest must be persisted, not discarded"
    )
    assert await reconnected.load_definition(outcome.handle.wait_id) == _definition_json(), (
        "W3R.3a: the registered definition BYTES survive reconnect byte-exactly"
    )


async def test_terminal_or_claimed_waits_are_never_revived():
    """W2B.2 (codex reproducer): a completed/claimed wait can never come back as a fresh
    requires_user_input handle."""

    from ai_workflow_engine import InMemoryWaitCoordinator
    from ai_workflow_engine.wait_runtime import DurableWaitRuntime

    clock = _clock()
    coordinator = InMemoryWaitCoordinator(clock=clock)
    runtime = DurableWaitRuntime(coordinator, clock=clock)
    outcome = await runtime.register_suspension(_registration_request())

    for status in ("completed", "claimed", "failed", "cancelled"):
        coordinator._records[outcome.handle.wait_id] = coordinator._records[
            outcome.handle.wait_id
        ].model_copy(update={"status": status})
        with pytest.raises(RuntimeError, match="never be revived"):
            await runtime.register_suspension(_registration_request())


def test_wait_ids_are_collision_safe_against_delimiter_games():
    """W2B.2 (codex reproducer): length-prefixed hashing — ("r--a","b") and ("r","a--b")
    produce DIFFERENT ids; same inputs stay deterministic."""

    from ai_workflow_engine.wait_runtime import DurableWaitRuntime as D

    assert D.wait_id_for("r--a", "b", 0) != D.wait_id_for("r", "a--b", 0)
    assert D.wait_id_for("r", "a", 10) != D.wait_id_for("r", "a1", 0)
    assert D.wait_id_for("run", "gate", 1) == D.wait_id_for("run", "gate", 1)


async def test_reference_adapter_is_async_and_alias_free():
    """W2B.3: sync due/health impostors are rejected at composition; input records and
    due() results are defensive copies — no alias can mutate stored state."""

    from datetime import timedelta

    from ai_workflow_engine import InMemoryWaitCoordinator, WorkflowEngineBuilder
    from ai_workflow_engine.waits import DurableWaitPolicy as DWP, WaitRecord

    class SyncDueImpostor(InMemoryWaitCoordinator):
        def due(self, now):  # type: ignore[override]
            return []

    with pytest.raises(TypeError, match="due must be async"):
        WorkflowEngineBuilder().with_wait_coordinator(SyncDueImpostor(clock=_clock()))

    clock = _clock()
    coordinator = InMemoryWaitCoordinator(clock=clock)
    now = clock()
    record = WaitRecord(
        record_schema_version="wait-v2",
        wait_id="w-alias", run_id="r", workflow_id="wf", suspended_node="g",
        policy=DWP(timeout_s=1), definition_digest="d",
        registration_attempt_id="attempt-w-alias", created_at=now,
        deadline_at=now + timedelta(seconds=1),
    )
    await coordinator.register(record, "{}", _definition_json())
    record.status = "cancelled"  # caller mutates ITS object after registration
    assert (await coordinator.get("w-alias")).status == "pending", "input must be copied"

    due = await coordinator.due(now + timedelta(seconds=2))
    due[0].status = "cancelled"  # caller mutates a query RESULT
    assert (await coordinator.get("w-alias")).status == "pending", "due() must copy"


# ================================================== W2C: identity + receipt isolation


def test_blank_definition_digest_is_rejected_everywhere():
    """W2C.1 (codex reproducer): omitted, empty, and whitespace digests fail on BOTH the
    record and the registration request — blank identity would silently disable
    changed-machine protection."""

    from datetime import timedelta

    from ai_workflow_engine.waits import DurableWaitPolicy as DWP, WaitRecord
    from ai_workflow_engine.wait_runtime import WaitRegistrationRequest

    now = _clock()()
    base = dict(
        record_schema_version="wait-v2",
        wait_id="w", run_id="r", workflow_id="wf", suspended_node="g",
        registration_attempt_id="attempt-w",
        policy=DWP(timeout_s=1), created_at=now, deadline_at=now + timedelta(seconds=1),
    )
    with pytest.raises(ValidationError):
        WaitRecord(**base)  # omitted
    for blank in ("", "   "):
        with pytest.raises(ValidationError):
            WaitRecord(**base, definition_digest=blank)
        with pytest.raises(ValidationError):
            WaitRegistrationRequest(
                run_id="r", workflow_id="wf", definition_digest=blank,
                suspended_node="g", occurrence=0, policy=DWP(timeout_s=1), snapshot_json="{}",
                definition_json=_definition_json(),
            )


async def test_duplicate_receipt_is_a_defensive_result():
    """W2C.2 (codex reproducer): mutating the receipt returned by the idempotent duplicate
    path (or the initial path) can never corrupt subsequent results."""

    from datetime import timedelta

    from ai_workflow_engine import InMemoryWaitCoordinator
    from ai_workflow_engine.waits import DurableWaitPolicy as DWP, WaitRecord

    clock = _clock()
    coordinator = InMemoryWaitCoordinator(clock=clock)
    now = clock()
    record = WaitRecord(
        record_schema_version="wait-v2",
        wait_id="w-rcpt", run_id="r", workflow_id="wf", suspended_node="g",
        definition_digest="d", registration_attempt_id="attempt-w-rcpt",
        policy=DWP(timeout_s=1),
        created_at=now, deadline_at=now + timedelta(seconds=1),
    )
    first = await coordinator.register(record, "{}", _definition_json())
    original_registration_id = first.registration_id
    first.registration_id = "corrupted"
    duplicate = await coordinator.register(record, "{}", _definition_json())
    assert duplicate.registration_id == original_registration_id, (
        "stored receipt must be isolated"
    )
    duplicate.adapter_id = "also-corrupted"
    third = await coordinator.register(record, "{}", _definition_json())
    assert third.adapter_id == "in_memory"


# ================================================== W3: delivery, leases, crash recovery


def _delivery_engine(shared=None, *, clock=None, bundle_dir=None, gates=("gate",), coordinator=None, policy=None):
    """Durable flow with a REAL post-wait step so deliveries continue the machine.
    ``bundle_dir`` turns on config-first observation (W4 segment tests); ``gates`` chains
    several durable human nodes so repeated waits inside ONE logical run are exercised."""

    from pydantic import BaseModel as _BM

    from ai_workflow_engine import InMemoryWaitCoordinator, WorkflowEngineBuilder

    clock = clock or _clock()
    coordinator = coordinator if coordinator is not None else InMemoryWaitCoordinator(clock=clock, shared_state=shared if shared is not None else {})

    class Gate(_BM):
        status: str
        value: str = ""

    def gate(context, _payload):
        event = context.metadata.get("resume_event")
        if event is None:
            return Gate(status="pending")
        return Gate(status="answered", value=str(event))

    def finish(context, payload):
        return {
            "answer": payload.get("value") if isinstance(payload, dict) else getattr(payload, "value", None),
            "wait_idempotency": context.metadata.get("wait_idempotency"),
        }

    def escalate(context, _payload):
        return {"escalated": True, "wait_idempotency": context.metadata.get("wait_idempotency")}

    builder = WorkflowEngineBuilder().with_wait_coordinator(coordinator, clock=clock)
    if bundle_dir is not None:
        from ai_workflow_engine import ObservationConfig

        builder.with_observation(ObservationConfig(enabled=True, bundle_dir=str(bundle_dir)))
    for gate_node in gates:
        builder.register_capability(gate_node, gate)
    builder.register_capability("finish", finish)
    builder.register_capability("escalate", escalate)
    flow = WorkflowBuilder("durable_flow")
    for gate_node in gates:
        flow = flow.human(
            gate_node, wait_policy=policy if policy is not None else DurableWaitPolicy(timeout_s=60), timeout_to="escalate"
        )
    builder.register_workflow(flow.step("finish").step("escalate").build())
    return builder.build(), coordinator


async def test_signal_delivery_resumes_the_machine_and_terminalizes_the_wait():
    """W3.2 E2E: signal → claim → private resume → suspended capability re-enters with the
    payload → run completes → wait completed with resolution_kind=signal; the stable
    wait/event idempotency context is visible to post-wait capabilities (W3.4)."""

    engine, coordinator = _delivery_engine()
    first = await engine.run("durable_flow", {})
    handle = first.wait_handle
    wait_id = handle.wait_id

    outcome = await engine.deliver_wait_event(
        handle, {"kind": "signal", "event_id": "evt-1", "payload": "approved"}
    )

    assert outcome.kind == "executed"
    assert outcome.run_result.status == "completed"
    assert outcome.run_result.read_output()["answer"] == "approved"
    assert outcome.run_result.read_output()["wait_idempotency"] == f"{wait_id}:evt-1", (
        "post-wait capabilities must see the stable wait/event idempotency context"
    )
    stored = await coordinator.get(wait_id)
    assert stored.status == "completed" and stored.resolution_kind == "signal"
    assert wait_id not in coordinator._leases
    assert wait_id not in coordinator._claims


async def test_timeout_delivery_takes_the_declared_transition_without_reentering_the_gate():
    """W3.2 E2E: timeout → the DECLARED on_timeout route runs (escalate), the wait
    capability is NOT re-entered, and the wait resolves with resolution_kind=timeout."""

    engine, coordinator = _delivery_engine()
    first = await engine.run("durable_flow", {})
    handle = first.wait_handle
    wait_id = handle.wait_id

    outcome = await engine.deliver_wait_event(
        handle, {"kind": "timeout", "event_id": "evt-t", "payload": None}
    )

    assert outcome.kind == "executed"
    assert outcome.run_result.status == "completed"
    assert outcome.run_result.read_output().get("escalated") is True, (
        f"timeout must take the declared route: {outcome.run_result.read_output()}"
    )
    assert outcome.run_result.read_output()["wait_idempotency"] == f"{wait_id}:evt-t"
    stored = await coordinator.get(wait_id)
    assert stored.status == "completed" and stored.resolution_kind == "timeout"
    assert any(e.decision == "wait:timeout_route" for e in outcome.run_result.trace)


async def test_duplicate_and_late_events_are_idempotent_reports_not_reexecution():
    """W3.1: the same event id is a duplicate report; a DIFFERENT late event on a resolved
    wait gets the terminal state — neither executes anything."""

    engine, _coordinator = _delivery_engine()
    first = await engine.run("durable_flow", {})
    handle = first.wait_handle
    wait_id = handle.wait_id

    executed = await engine.deliver_wait_event(
        handle, {"kind": "signal", "event_id": "evt-1", "payload": "approved"}
    )
    assert executed.kind == "executed"

    duplicate = await engine.deliver_wait_event(
        handle, {"kind": "signal", "event_id": "evt-1", "payload": "approved"}
    )
    assert duplicate.kind == "duplicate"
    assert duplicate.run_result.model_dump(mode="json") == executed.run_result.model_dump(mode="json")

    late = await engine.deliver_wait_event(
        handle, {"kind": "timeout", "event_id": "evt-late", "payload": None}
    )
    assert late.kind == "terminal" and late.run_result is None
    assert late.wait_status == "completed" and late.resolution_kind == "signal"


async def test_signal_vs_timeout_race_yields_exactly_one_execution():
    """W3.1 (real race): a start barrier releases signal and timeout deliveries
    concurrently — exactly ONE executes; the loser gets an honest typed report."""

    import asyncio

    engine, coordinator = _delivery_engine()
    first = await engine.run("durable_flow", {})
    handle = first.wait_handle
    wait_id = handle.wait_id

    barrier = asyncio.Barrier(2)

    async def deliver(event):
        await barrier.wait()
        return await engine.deliver_wait_event(handle, event)

    signal, timeout = await asyncio.gather(
        deliver({"kind": "signal", "event_id": "evt-s", "payload": "yes"}),
        deliver({"kind": "timeout", "event_id": "evt-t", "payload": None}),
    )

    kinds = sorted([signal.kind, timeout.kind])
    assert kinds.count("executed") == 1, f"exactly one winner required: {kinds}"
    loser = signal if timeout.kind == "executed" else timeout
    assert loser.kind in ("already_processing", "terminal"), loser.kind
    stored = await coordinator.get(wait_id)
    assert stored.status == "completed"
    winner = signal if signal.kind == "executed" else timeout
    assert stored.resolution_kind == winner.resolution_kind


async def test_inflight_duplicate_has_no_result_but_committed_duplicate_recovers_exact_result():
    import asyncio

    engine, coordinator = _delivery_engine()
    initial = await engine.run("durable_flow", {})
    runtime = engine.executor.wait_runtime
    resume = runtime._resume_port
    entered, release = asyncio.Event(), asyncio.Event()
    calls = []

    async def paused_resume(*args):
        calls.append("resume")
        entered.set()
        await release.wait()
        return await resume(*args)

    runtime._resume_port = paused_resume
    event = WaitEvent(kind="signal", event_id="same-concurrent", payload="approved")
    first = asyncio.create_task(engine.deliver_wait_event(initial.wait_handle, event))
    await asyncio.wait_for(entered.wait(), timeout=5)
    try:
        inflight = await engine.deliver_wait_event(initial.wait_handle, event)
        assert inflight.kind == "duplicate" and inflight.run_result is None
        before = await coordinator.get(initial.wait_handle.wait_id)
        with pytest.raises(ValueError, match="changed kind or payload"):
            await engine.deliver_wait_event(initial.wait_handle, event.model_copy(update={"payload": "changed"}))
        assert await coordinator.get(initial.wait_handle.wait_id) == before
    finally:
        release.set()
    executed = await first
    recovered = await engine.deliver_wait_event(initial.wait_handle, event)
    assert recovered.kind == "duplicate"
    assert recovered.run_result.model_dump(mode="json") == executed.run_result.model_dump(mode="json")
    assert calls == ["resume"]


async def test_committed_result_readback_requires_matching_definition_without_mutating_terminal_wait():
    shared = {}
    matching, coordinator = _delivery_engine(shared)
    initial = await matching.run("durable_flow", {})
    event = WaitEvent(kind="signal", event_id="matching-release", payload="approved")
    executed = await matching.deliver_wait_event(initial.wait_handle, event)
    changed, _ = _delivery_engine(shared, gates=("gate", "changed"))
    before = await coordinator.get(initial.wait_handle.wait_id)
    refused = await changed.deliver_wait_event(initial.wait_handle, event)
    assert refused.retryable and refused.refusal_reason == "definition_mismatch"
    assert refused.run_result is None
    assert await coordinator.get(initial.wait_handle.wait_id) == before
    recovered = await matching.deliver_wait_event(initial.wait_handle, event)
    assert recovered.run_result.model_dump(mode="json") == executed.run_result.model_dump(mode="json")


@pytest.mark.parametrize("raw", [b"raw", bytearray(b"raw"), memoryview(b"raw")])
async def test_unpersistable_delivery_result_is_typed_retryable_and_not_terminalized(raw):
    from datetime import datetime, timedelta, timezone
    from ai_workflow_engine import WorkflowRunResult

    current = [datetime(2036, 1, 1, tzinfo=timezone.utc)]
    engine, coordinator = _delivery_engine(clock=lambda: current[0])
    initial = await engine.run("durable_flow", {})
    runtime = engine.executor.wait_runtime
    calls = []

    from ai_workflow_engine.models import WorkflowTraceEvent
    from ai_workflow_engine.run_values import RunValues, RunValuesBinding

    async def resumed(*args):
        calls.append("resume")
        if len(calls) == 1:
            # S1: accepted values are admitted at publication, so raw bytes can still reach a
            # result only through a free-form public field; the commit check must refuse them.
            return WorkflowRunResult(workflow_id="durable_flow", trace=[
                WorkflowTraceEvent(node="resume", metadata={"value": raw})])
        owner = RunValues.memory(initial.wait_handle.run_id)
        result = WorkflowRunResult(
            workflow_id="durable_flow", output_ref=owner.publish({"value": "safe"}, node="resume", slot="output"),
            values=RunValuesBinding(namespace=owner.namespace, incarnation=owner.incarnation))
        result._values = owner
        return result

    runtime._resume_port = resumed
    event = WaitEvent(kind="signal", event_id="byte-refusal", payload="yes")
    refused = await engine.deliver_wait_event(initial.wait_handle, event)
    assert refused.kind == "rejected" and refused.retryable
    assert refused.refusal_reason == "outcome_unpersistable" and refused.run_result is None
    assert "raw bytes" in refused.detail
    assert (await coordinator.get(initial.wait_handle.wait_id)).status == "claimed"
    assert not runtime.holds_claim(initial.wait_handle.wait_id, "any-token")
    inflight = await engine.deliver_wait_event(initial.wait_handle, event)
    assert inflight.kind == "duplicate" and inflight.run_result is None and len(calls) == 1
    # Normal frozen-event/lease recovery remains usable. This grants no cap increase,
    # changed payload or automatic execution retry; the fixture returns safe JSON now.
    current[0] += timedelta(seconds=301)
    recovered = await engine.deliver_wait_event(initial.wait_handle, event)
    assert recovered.kind == "executed" and recovered.run_result.read_output() == {"value": "safe"}
    duplicate = await engine.deliver_wait_event(initial.wait_handle, event)
    assert duplicate.run_result.model_dump(mode="json") == recovered.run_result.model_dump(mode="json")
    assert len(calls) == 2


async def test_lease_expiry_allows_reclaim_and_attempts_are_bounded():
    """W3.3: a crashed claimant's lease expires → the SAME event can reclaim and finish;
    attempts are bounded by max_resume_attempts — exhaustion fails the wait."""

    from datetime import datetime, timedelta, timezone

    from ai_workflow_engine.waits import WaitEvent

    current = {"now": datetime(2036, 1, 1, tzinfo=timezone.utc)}
    clock = lambda: current["now"]  # noqa: E731
    engine, coordinator = _delivery_engine(clock=clock)
    first = await engine.run("durable_flow", {})
    handle = first.wait_handle
    wait_id = handle.wait_id
    runtime = engine.executor.wait_runtime

    # claim then simulate a crash (no complete); lease still live -> different event loses
    event = WaitEvent(kind="signal", event_id="evt-crash", payload="yes")
    claimed = await coordinator.claim_event(
        wait_id, event, registration_id=handle.registration_id,
        lease_until=clock() + timedelta(seconds=300),
    )
    assert claimed.kind == "claimed"
    blocked = await runtime.deliver(handle, event, current_digest="whatever")
    assert blocked.kind == "duplicate", "same event under a LIVE lease is a duplicate report"

    # lease expires -> the same event reclaims and the delivery finishes the machine
    current["now"] += timedelta(seconds=301)
    outcome = await engine.deliver_wait_event(
        handle, {"kind": "signal", "event_id": "evt-crash", "payload": "yes"}
    )
    assert outcome.kind == "executed"
    stored = await coordinator.get(wait_id)
    assert stored.status == "completed"
    assert stored.resume_attempts == 2, "each claim counts toward bounded recovery"


async def test_attempt_exhaustion_fails_the_wait():
    """W3.3: max_resume_attempts crossings end the wait failed — no infinite reclaim."""

    from datetime import datetime, timedelta, timezone

    from ai_workflow_engine.waits import WaitEvent

    current = {"now": datetime(2036, 1, 1, tzinfo=timezone.utc)}
    clock = lambda: current["now"]  # noqa: E731
    engine, coordinator = _delivery_engine(clock=clock)
    first = await engine.run("durable_flow", {})
    handle = first.wait_handle
    wait_id = handle.wait_id

    event = WaitEvent(kind="signal", event_id="evt-x", payload="y")
    for _ in range(3):  # default max_resume_attempts=3: claim, crash, lease-expire
        claimed = await coordinator.claim_event(
            wait_id, event, registration_id=handle.registration_id,
            lease_until=clock() + timedelta(seconds=1),
        )
        assert claimed.kind == "claimed"
        current["now"] += timedelta(seconds=2)

    exhausted = await engine.deliver_wait_event(
        handle, {"kind": "signal", "event_id": "evt-x", "payload": "y"}
    )
    assert exhausted.kind == "attempts_exhausted"
    assert (await coordinator.get(wait_id)).status == "failed"
    assert wait_id not in coordinator._leases
    assert wait_id not in coordinator._claims


async def test_changed_machine_is_rejected_at_delivery():
    """W3.2: the stored definition digest must match the CURRENTLY registered definition —
    a changed graph refuses before claiming, preserving the matching-release door."""

    shared: dict = {}
    engine, _coordinator = _delivery_engine(shared)
    first = await engine.run("durable_flow", {})
    handle = first.wait_handle
    wait_id = handle.wait_id

    changed, coordinator2 = _delivery_engine(shared)
    changed.register_workflow(
        WorkflowBuilder("durable_flow")
        .human("gate", wait_policy=DurableWaitPolicy(timeout_s=60), timeout_to="escalate")
        .step("finish")
        .step("extra_step", capability="finish")
        .step("escalate")
        .build()
    )

    outcome = await changed.deliver_wait_event(
        handle, {"kind": "signal", "event_id": "evt-1", "payload": "yes"}
    )
    assert outcome.kind == "rejected"
    assert "digest" in outcome.detail
    stored = await coordinator2.get(wait_id)
    assert stored.status == "pending" and stored.resume_attempts == 0
    assert outcome.retryable and outcome.refusal_reason == "definition_mismatch"
    matching = await engine.deliver_wait_event(
        handle, {"kind": "signal", "event_id": "evt-1", "payload": "yes"}
    )
    assert matching.kind == "executed" and matching.run_result.status == "completed"


async def test_changed_machine_is_refused_when_lease_expires_during_delivery(monkeypatch):
    """A live-lease precheck is only advisory: a later atomic reclaim must still
    refuse the changed graph without failing the wait or losing its accepted event."""

    from datetime import datetime, timedelta, timezone

    current = {"now": datetime(2036, 1, 1, tzinfo=timezone.utc)}
    clock = lambda: current["now"]  # noqa: E731
    shared: dict = {}
    matching, coordinator = _delivery_engine(shared, clock=clock)
    first = await matching.run("durable_flow", {})
    handle = first.wait_handle
    event = WaitEvent(kind="signal", event_id="evt-expiry-race", payload="yes")
    initial = await coordinator.claim_event(
        handle.wait_id, event, registration_id=handle.registration_id,
        lease_until=clock() + timedelta(seconds=1),
    )
    assert initial.kind == "claimed"
    snapshot_json = await coordinator.load_snapshot(handle.wait_id)

    changed, racing = _delivery_engine(shared, clock=clock)
    changed.register_workflow(
        WorkflowBuilder("durable_flow")
        .human("gate", wait_policy=DurableWaitPolicy(timeout_s=60), timeout_to="escalate")
        .step("finish")
        .step("extra_step", capability="changed_finish")
        .step("escalate")
        .build()
    )
    dispatched = []

    def changed_finish(_context, _payload):
        dispatched.append("changed graph")
        return {"changed": True}

    changed.register_capability("changed_finish", changed_finish)

    async def live_at_check_then_expired(_now):
        assert await coordinator.stalled(clock()) == []
        current["now"] += timedelta(seconds=2)
        return []

    monkeypatch.setattr(racing, "stalled", live_at_check_then_expired)
    refused = await changed.deliver_wait_event(handle, event)
    assert refused.kind == "rejected"
    assert refused.retryable and refused.refusal_reason == "definition_mismatch"
    assert refused.wait_status == "claimed" and refused.attempt == 2
    assert refused.run_result is None and refused.terminal_observation == "skipped"
    assert dispatched == [], "the reclaimed old snapshot must never enter the changed graph"
    stored = await coordinator.get(handle.wait_id)
    assert stored.status == "claimed" and stored.failure_kind is None
    assert stored.resume_attempts == 2
    assert await coordinator.load_snapshot(handle.wait_id) == snapshot_json

    # Nonterminal refusal retains the same accepted event for matching code.
    current["now"] += timedelta(seconds=301)
    recovered = await matching.deliver_wait_event(handle, event)
    assert recovered.kind == "executed" and recovered.run_result.status == "completed"
    assert recovered.run_result.read_output()["answer"] == "yes"
    assert (await coordinator.get(handle.wait_id)).resume_attempts == 3
    assert dispatched == []


async def test_durable_handle_cannot_be_used_as_a_raw_snapshot():
    """W3.2 direct-bypass probe: no API accepts the handle as a snapshot."""

    engine, _coordinator = _delivery_engine()
    first = await engine.run("durable_flow", {})

    with pytest.raises(Exception):
        await engine.resume(first.wait_handle, "yes")  # typed handle is not a snapshot


async def test_stale_claimant_cannot_terminalize_after_reclaim():
    """W3.1 CAS: a claimant whose lease expired and whose wait was RECLAIMED holds a stale
    token — its complete/fail must raise, never overwrite the new claimant's state."""

    from datetime import datetime, timedelta, timezone

    from ai_workflow_engine.waits import WaitEvent

    current = {"now": datetime(2036, 1, 1, tzinfo=timezone.utc)}
    clock = lambda: current["now"]  # noqa: E731
    engine, coordinator = _delivery_engine(clock=clock)
    first = await engine.run("durable_flow", {})
    handle = first.wait_handle
    wait_id = handle.wait_id

    event = WaitEvent(kind="signal", event_id="evt-s", payload="y")
    stale = await coordinator.claim_event(
        wait_id, event, registration_id=handle.registration_id,
        lease_until=clock() + timedelta(seconds=1),
    )
    assert stale.kind == "claimed"
    current["now"] += timedelta(seconds=2)  # stale claimant's lease expires
    fresh = await coordinator.claim_event(
        wait_id, event, registration_id=handle.registration_id,
        lease_until=clock() + timedelta(seconds=300),
    )
    assert fresh.kind == "claimed" and fresh.claim.wait_version > stale.claim.wait_version

    with pytest.raises(ValueError, match="stale claimant"):
        await coordinator.complete(wait_id, stale.claim, resolution_kind="signal")
    completed = await coordinator.complete(wait_id, fresh.claim, resolution_kind="signal")
    assert completed.status == "completed"


async def test_different_event_cannot_steal_a_live_lease():
    """W3.1: while a claim's lease is LIVE, a different event id gets already_processing —
    it can never steal the claim or double-execute."""

    from datetime import datetime, timedelta, timezone

    from ai_workflow_engine.waits import WaitEvent

    current = {"now": datetime(2036, 1, 1, tzinfo=timezone.utc)}
    clock = lambda: current["now"]  # noqa: E731
    engine, coordinator = _delivery_engine(clock=clock)
    first = await engine.run("durable_flow", {})
    handle = first.wait_handle
    wait_id = handle.wait_id

    held = await coordinator.claim_event(
        wait_id, WaitEvent(kind="signal", event_id="evt-a", payload="y"),
        registration_id=handle.registration_id,
        lease_until=clock() + timedelta(seconds=300),
    )
    assert held.kind == "claimed"
    thief = await coordinator.claim_event(
        wait_id, WaitEvent(kind="timeout", event_id="evt-b", payload=None),
        registration_id=handle.registration_id,
        lease_until=clock() + timedelta(seconds=300),
    )
    assert thief.kind == "already_processing" and thief.claim is None


# ---------------------------------------------------------------------------
# Phase W4 — immutable observation segments from claimed lineage
# ---------------------------------------------------------------------------


def _bundle_meta(path):
    import json

    return json.loads((path / "meta.json").read_text(encoding="utf-8"))


def _segments_dir(root, run_id):
    return root / run_id / "segments"


def _segment_dir(root, run_id, segment_id=None):
    return _segments_dir(root, run_id) / (segment_id or run_id)


async def test_chained_durable_waits_register_on_the_resume_path_too(tmp_path):
    """W4.2 (closes a W3 gap): a resumed run that suspends at the NEXT durable wait must
    register it and return a handle-only result — never a raw unregistered snapshot. Before
    the fix, `_maybe_register_durable_wait` only ran in run(), so every chained wait leaked
    an unregistered snapshot and broke the W2.3 'register before exposing' contract."""

    engine, coordinator = _delivery_engine(gates=("first", "second"))
    first = await engine.run("durable_flow", {})
    assert first.wait_handle is not None and first.snapshot is None

    outcome = await engine.deliver_wait_event(
        first.wait_handle, {"kind": "signal", "event_id": "evt-1", "payload": "ok"}
    )
    assert outcome.kind == "executed"
    chained = outcome.run_result
    assert chained.status == "requires_user_input"
    assert chained.snapshot is None, "chained durable suspension must NOT expose a snapshot"
    assert chained.wait_handle is not None, "chained durable suspension must be registered"
    assert chained.wait_handle.suspended_node == "second"
    stored = await coordinator.get(chained.wait_handle.wait_id)
    assert stored is not None and stored.status == "pending"


async def test_repeated_waits_produce_ordered_segments_scan_free(tmp_path):
    """W4.2: three chained durable waits in ONE logical run produce segments 0..3 with a
    parent chain, all under the LOGICAL run id — and the index allocation ignores decoy
    directories entirely (persisted snapshot lineage, never max(dir)+1)."""

    from ai_workflow_engine.models import WorkflowGoal

    engine, _coordinator = _delivery_engine(bundle_dir=tmp_path, gates=("a", "b", "c"))
    # Adversarial decoys: allocation must not read ANY directory names.
    segments = _segments_dir(tmp_path, "seg-run")
    segments.mkdir(parents=True)
    (segments / "seg-run--s050-decoy").mkdir()
    (tmp_path / "zzz-unrelated").mkdir()

    goal = WorkflowGoal(
        workflow_type="durable_flow", objective="segments", metadata={"run_id": "seg-run"}
    )
    result = await engine.run("durable_flow", {}, goal=goal)
    for event_id in ("e1", "e2", "e3"):
        assert result.status == "requires_user_input", result.error
        outcome = await engine.deliver_wait_event(
            result.wait_handle,
            {"kind": "signal", "event_id": event_id, "payload": f"answer-{event_id}"},
        )
        assert outcome.kind == "executed"
        result = outcome.run_result
    assert result.status == "completed"

    finalized = sorted(
        path.name for path in segments.iterdir() if (path / "meta.json").exists()
    )
    assert finalized == ["seg-run", "seg-run--s001", "seg-run--s002", "seg-run--s003"], (
        f"decoy directories must never influence segment allocation: {finalized}"
    )
    metas = {name: _bundle_meta(segments / name) for name in finalized}
    assert [metas[name]["segment_index"] for name in finalized] == [0, 1, 2, 3]
    assert all(metas[name]["run_id"] == "seg-run" for name in finalized), (
        "every segment's meta must carry the LOGICAL run id"
    )
    assert metas["seg-run"]["segment_kind"] == "initial"
    assert [metas[f"seg-run--s{i:03d}"]["attempt"] for i in (1, 2, 3)] == [1, 1, 1]
    for i in (1, 2, 3):
        assert (segments / f"seg-run--s{i:03d}" / "commit.json").exists(), (
            "R1: the facade promotes each attempt AFTER the coordinator terminalizes — "
            "an executed delivery must leave a committed (canonical) segment"
        )
    assert metas["seg-run--s003"]["status"] == "completed"
    assert all(metas[f"seg-run--s{i:03d}"]["status"] == "requires_user_input" for i in (1, 2))
    digests = {metas[name]["definition_digest"] for name in finalized}
    assert len(digests) == 1 and None not in digests


async def test_concurrent_claim_loser_opens_no_segment(tmp_path):
    """W4.2: while a claim is held, a competing delivery gets a typed loser report and
    opens NOTHING on disk; after lease expiry the reclaim (a fresh attempt) opens exactly
    one uniquely-named continuation segment."""

    from datetime import datetime, timedelta, timezone

    from ai_workflow_engine.models import WorkflowGoal
    from ai_workflow_engine.waits import WaitEvent

    current = {"now": datetime(2036, 1, 1, tzinfo=timezone.utc)}
    clock = lambda: current["now"]  # noqa: E731
    engine, coordinator = _delivery_engine(clock=clock, bundle_dir=tmp_path)
    goal = WorkflowGoal(
        workflow_type="durable_flow", objective="race", metadata={"run_id": "race-run"}
    )
    first = await engine.run("durable_flow", {}, goal=goal)
    handle = first.wait_handle
    wait_id = handle.wait_id

    segments = _segments_dir(tmp_path, "race-run")
    dirs_before = {path.name for path in segments.iterdir() if path.is_dir()}
    claimed = await coordinator.claim_event(
        wait_id,
        WaitEvent(kind="signal", event_id="evt-held", payload="mine"),
        registration_id=handle.registration_id,
        lease_until=clock() + timedelta(seconds=300),
    )
    assert claimed.kind == "claimed"
    loser = await engine.deliver_wait_event(
        handle, {"kind": "signal", "event_id": "evt-loser", "payload": "steal"}
    )
    assert loser.kind == "already_processing"
    assert {path.name for path in segments.iterdir() if path.is_dir()} == dirs_before, (
        "a losing delivery must not open any observation segment"
    )

    current["now"] += timedelta(seconds=301)  # holder crashed: lease expires
    outcome = await engine.deliver_wait_event(
        handle, {"kind": "signal", "event_id": "evt-held", "payload": "mine"}
    )
    assert outcome.kind == "executed"
    new_dirs = {p.name for p in segments.iterdir() if p.is_dir()} - dirs_before
    assert new_dirs == {"race-run--s001-r2"}, (
        f"exactly one continuation segment from the reclaim attempt, got {new_dirs}"
    )
    assert _bundle_meta(segments / "race-run--s001-r2")["segment_index"] == 1


async def test_crashed_attempts_become_typed_abandoned_evidence_owned_by_retention(tmp_path):
    """W4R.1 (was: unbounded invisible leak): attempt 1 crashes after opening its segment
    directory; the NEXT delivery attempt reconciles it into a finalized `abandoned`
    segment (typed evidence, attributable to the logical run) BEFORE opening its own
    directory — the active claimant's directory is never touched. Repeated crashes all
    reconcile. Once the group is terminal, retention prunes every physical attempt
    directory WITH the group: nothing lives outside a retention limit anymore."""

    from datetime import datetime, timedelta, timezone

    from ai_workflow_engine.models import WorkflowGoal

    current = {"now": datetime(2036, 1, 1, tzinfo=timezone.utc)}
    clock = lambda: current["now"]  # noqa: E731
    engine, _coordinator = _delivery_engine(clock=clock, bundle_dir=tmp_path)
    goal = WorkflowGoal(
        workflow_type="durable_flow", objective="crash", metadata={"run_id": "crash-run"}
    )
    first = await engine.run("durable_flow", {}, goal=goal)
    handle = first.wait_handle
    wait_id = handle.wait_id

    real_resume = engine.executor.resume
    calls = {"n": 0}

    async def crash_twice(*args, **kwargs):
        calls["n"] += 1
        if calls["n"] <= 2:
            raise RuntimeError("simulated process death mid-resume")
        return await real_resume(*args, **kwargs)

    engine.executor.resume = crash_twice
    for _ in range(2):  # two crashed attempts
        with pytest.raises(RuntimeError, match="process death"):
            await engine.deliver_wait_event(
                handle, {"kind": "signal", "event_id": "evt-c", "payload": "yes"}
            )
        current["now"] += timedelta(seconds=301)

    outcome = await engine.deliver_wait_event(
        handle, {"kind": "signal", "event_id": "evt-c", "payload": "yes"}
    )
    assert outcome.kind == "executed" and outcome.run_result.status == "completed"

    # both dead attempts were reconciled into typed abandoned evidence (append-only marker)
    for name, attempt in (("crash-run--s001", 1), ("crash-run--s001-r2", 2)):
        segment_path = _segment_dir(tmp_path, "crash-run", name)
        meta = _bundle_meta(segment_path)
        assert meta["status"] == "abandoned" and meta["attempt"] == attempt, name
        assert meta["run_id"] == "crash-run" and meta["segment_index"] == 1, name
        assert (segment_path / "abandoned.json").exists(), name
    retry_path = _segment_dir(tmp_path, "crash-run", "crash-run--s001-r3")
    retry_meta = _bundle_meta(retry_path)
    assert retry_meta["segment_index"] == 1 and retry_meta["status"] == "completed"
    assert (retry_path / "commit.json").exists(), (
        "the surviving attempt is promoted canonical after terminalization"
    )

    # bounded: retention now OWNS the abandoned directories — a newer run rotates the
    # whole crash-run group out, attempts included
    from ai_workflow_engine.observation_bundle import prune_observation_bundles

    goal2 = WorkflowGoal(
        workflow_type="durable_flow", objective="newer", metadata={"run_id": "newer-run"}
    )
    second = await engine.run("durable_flow", {}, goal=goal2)
    done = await engine.deliver_wait_event(
        second.wait_handle, {"kind": "signal", "event_id": "evt-n", "payload": "ok"}
    )
    assert done.kind == "executed"
    prune_observation_bundles(tmp_path, 1)
    leftover = sorted(path.name for path in tmp_path.iterdir() if path.is_dir())
    assert not any(name.startswith("crash-run") for name in leftover), (
        f"abandoned attempt directories must prune WITH their group: {leftover}"
    )
    assert any(name.startswith("newer-run") for name in leftover)


# ---------------------------------------------------------------------------
# W3R/W4R — independent-review remediation reproducers (codex FAIL 2026-07-11)
# ---------------------------------------------------------------------------


async def test_accepted_event_identity_is_frozen_across_lease_expiry():
    """W3R.2 (codex probe #2, permanent): after a signal is ACCEPTED and its claimant's
    lease expires, a DIFFERENT event (here: the timeout) must get a typed `not_accepted`
    outcome and must never overwrite the acceptance — one accepted event, forever. The
    SAME accepted event still reclaims (crash recovery preserved)."""

    from datetime import datetime, timedelta, timezone

    from ai_workflow_engine.waits import WaitEvent

    current = {"now": datetime(2036, 1, 1, tzinfo=timezone.utc)}
    clock = lambda: current["now"]  # noqa: E731
    engine, coordinator = _delivery_engine(clock=clock)
    first = await engine.run("durable_flow", {})
    handle = first.wait_handle
    wait_id = handle.wait_id

    original = WaitEvent(kind="signal", event_id="evt-original", payload="yes")
    claimed = await coordinator.claim_event(
        wait_id, original, registration_id=handle.registration_id,
        lease_until=clock() + timedelta(seconds=60),
    )
    assert claimed.kind == "claimed"

    current["now"] += timedelta(seconds=61)  # claimant crashed; lease expired
    replacement = await coordinator.claim_event(
        wait_id,
        WaitEvent(kind="timeout", event_id="evt-replacement"),
        registration_id=handle.registration_id,
        lease_until=clock() + timedelta(seconds=60),
    )
    assert replacement.kind == "not_accepted", (
        "a different event must NEVER replace an accepted event, even after lease expiry"
    )

    # the engine door reports the same typed TRANSIENT loser (F10: distinct from the
    # terminal `rejected` — this wait is still alive and recoverable)
    outcome = await engine.deliver_wait_event(
        handle, {"kind": "timeout", "event_id": "evt-timeout-2"}
    )
    assert outcome.kind == "not_accepted" and outcome.wait_status == "claimed"

    # crash recovery for the ACCEPTED event still works and completes the machine
    recovered = await engine.deliver_wait_event(
        handle, {"kind": "signal", "event_id": "evt-original", "payload": "yes"}
    )
    assert recovered.kind == "executed"
    stored = await coordinator.get(wait_id)
    assert stored.status == "completed" and stored.resolution_kind == "signal"


async def test_slow_old_claimant_stays_stale_after_same_event_reclaim():
    """W3R.2: the frozen-acceptance rule composes with CAS — when the SAME event reclaims
    after expiry, the slow ORIGINAL claimant's token is stale and cannot terminalize."""

    from datetime import datetime, timedelta, timezone

    from ai_workflow_engine.waits import WaitEvent

    current = {"now": datetime(2036, 1, 1, tzinfo=timezone.utc)}
    clock = lambda: current["now"]  # noqa: E731
    engine, coordinator = _delivery_engine(clock=clock)
    first = await engine.run("durable_flow", {})
    handle = first.wait_handle
    wait_id = handle.wait_id

    event = WaitEvent(kind="signal", event_id="evt-slow", payload="yes")
    old = await coordinator.claim_event(
        wait_id, event, registration_id=handle.registration_id,
        lease_until=clock() + timedelta(seconds=5),
    )
    assert old.kind == "claimed"
    current["now"] += timedelta(seconds=6)
    new = await coordinator.claim_event(
        wait_id, event, registration_id=handle.registration_id,
        lease_until=clock() + timedelta(seconds=60),
    )
    assert new.kind == "claimed" and new.claim.wait_version > old.claim.wait_version

    with pytest.raises(ValueError, match="stale claimant"):
        await coordinator.complete(wait_id, old.claim, resolution_kind="signal")
    done = await coordinator.complete(wait_id, new.claim, resolution_kind="signal")
    assert done.status == "completed"


async def test_durable_snapshot_cannot_resume_through_the_public_door():
    """W3R.1 (codex probe #1, permanent): loading the STORED snapshot from the coordinator
    and calling public engine.resume() must fail — with or without a forged delivery
    envelope — because it would bypass claim, deduplication, leases, attempt bounds, and
    terminalization. The one legitimate door (deliver_wait_event) still executes."""

    engine, coordinator = _delivery_engine()
    first = await engine.run("durable_flow", {})
    handle = first.wait_handle
    wait_id = handle.wait_id

    stored_snapshot = await coordinator.load_snapshot(wait_id)
    assert stored_snapshot, "the coordinator stores the raw snapshot — the attack surface"

    with pytest.raises(RuntimeError, match="deliver_wait_event\\(handle, event\\)") as blocked:
        await engine.resume(stored_snapshot, "bypass")  # codex's exact probe shape
    assert "wait_id, event" not in str(blocked.value), (
        "the fail-loud public message must not teach the removed bare-ID delivery contract"
    )

    with pytest.raises(RuntimeError, match="sealed to durable wait"):
        await engine.resume(
            stored_snapshot,
            {  # forged envelope: right wait id, guessed token
                "__wait_delivery__": {
                    "wait_id": wait_id,
                    "event_id": "evt-forged",
                    "kind": "signal",
                    "attempt": 1,
                    "claim_token": "deadbeef" * 4,
                },
                "payload": "bypass",
            },
        )
    assert (await coordinator.get(wait_id)).status == "pending", (
        "rejected bypasses must leave the wait untouched"
    )

    outcome = await engine.deliver_wait_event(
        handle, {"kind": "signal", "event_id": "evt-legit", "payload": "yes"}
    )
    assert outcome.kind == "executed" and outcome.run_result.status == "completed"
    assert (await coordinator.get(wait_id)).status == "completed"


async def test_local_wait_snapshots_keep_the_public_resume_door():
    """W3R.1 degradation guard: sealing durable snapshots must not touch local waits —
    their snapshot is the public contract and resumes directly, exactly as in v0.8."""

    from ai_workflow_engine import WorkflowEngineBuilder
    from pydantic import BaseModel as _BM

    class Gate(_BM):
        status: str
        value: str = ""

    builder = WorkflowEngineBuilder()

    def gate(context, _payload):
        event = context.metadata.get("resume_event")
        return Gate(status="pending") if event is None else Gate(status="answered", value=str(event))

    builder.register_capability("gate", gate)
    builder.register_capability("finish", lambda ctx, p: {"answer": p.value}, input_model=Gate)  # S1: typed boundary
    builder.register_workflow(
        WorkflowBuilder("local_flow").human("gate", wait_policy=LocalWaitPolicy()).step("finish").build()
    )
    engine = builder.build()

    first = await engine.run("local_flow", {})
    assert first.status == "requires_user_input"
    assert first.snapshot is not None and first.snapshot.durable_wait_id is None
    resumed = await engine.resume(first.snapshot.to_json(), "direct")
    assert resumed.status == "completed" and resumed.read_output()["answer"] == "direct"


async def test_wait_failures_without_continuation_are_observable_and_prunable(tmp_path):
    """W3R.3: actual stored-snapshot loss at delivery terminalizes the
    wait with a PERSISTED failure kind, and the observation group flips to failed via an
    engine-owned `wait_terminal` evidence segment — the viewer and retention must agree
    with coordinator truth instead of protecting a "suspended" lie forever."""

    from ai_workflow_engine.models import WorkflowGoal

    shared: dict = {}
    engine, _coordinator = _delivery_engine(shared, bundle_dir=tmp_path)
    goal = WorkflowGoal(
        workflow_type="durable_flow", objective="wfail", metadata={"run_id": "wfail-run"}
    )
    first = await engine.run("durable_flow", {}, goal=goal)
    handle = first.wait_handle
    wait_id = handle.wait_id

    changed, coordinator2 = _delivery_engine(shared, bundle_dir=tmp_path)
    coordinator2._snapshots.pop(wait_id)
    outcome = await changed.deliver_wait_event(
        handle, {"kind": "signal", "event_id": "evt-1", "payload": "yes"}
    )
    assert outcome.kind == "rejected"

    stored = await coordinator2.get(wait_id)
    assert stored.status == "failed"
    assert stored.failure_kind == "snapshot_missing", (
        "the WHY must be persisted on the record, not just returned"
    )
    assert stored.failure_detail and "missing" in stored.failure_detail

    wfail_dir = _segment_dir(tmp_path, "wfail-run", "wfail-run--s001-wfail")
    assert (wfail_dir / "meta.json").exists(), "terminal evidence segment must be finalized"
    meta = _bundle_meta(wfail_dir)
    assert meta["status"] == "failed" and meta["segment_kind"] == "wait_terminal"
    assert meta["run_id"] == "wfail-run" and meta["segment_index"] == 1
    assert meta["definition_digest"] == stored.definition_digest, (
        "the evidence segment carries the REGISTERED digest — the group's canonical identity"
    )
    trace_text = (wfail_dir / "trace.jsonl").read_text(encoding="utf-8")
    assert "wait:failed" in trace_text and "snapshot_missing" in trace_text

    # retention: the group's newest segment is now failed -> no longer in-flight-protected
    from ai_workflow_engine.observation_bundle import prune_observation_bundles

    prune_observation_bundles(tmp_path, 1)  # only group present: survives as the newest
    assert (tmp_path / "wfail-run").exists()


async def test_attempts_exhaustion_persists_kind_and_writes_terminal_evidence(tmp_path):
    """W3R.3: exhaustion (no claim ever handed to a continuation) also persists its kind
    and closes the observation group."""

    from datetime import datetime, timedelta, timezone

    from ai_workflow_engine.models import WorkflowGoal
    from ai_workflow_engine.waits import WaitEvent

    current = {"now": datetime(2036, 1, 1, tzinfo=timezone.utc)}
    clock = lambda: current["now"]  # noqa: E731
    engine, coordinator = _delivery_engine(clock=clock, bundle_dir=tmp_path)
    goal = WorkflowGoal(
        workflow_type="durable_flow", objective="exhaust", metadata={"run_id": "exhaust-run"}
    )
    first = await engine.run("durable_flow", {}, goal=goal)
    handle = first.wait_handle
    wait_id = handle.wait_id

    event = WaitEvent(kind="signal", event_id="evt-x", payload="y")
    for _ in range(3):  # crash-claim to exhaustion (same accepted event)
        claimed = await coordinator.claim_event(
            wait_id, event, registration_id=handle.registration_id,
            lease_until=clock() + timedelta(seconds=1),
        )
        assert claimed.kind == "claimed"
        current["now"] += timedelta(seconds=2)

    exhausted = await engine.deliver_wait_event(
        handle, {"kind": "signal", "event_id": "evt-x", "payload": "y"}
    )
    assert exhausted.kind == "attempts_exhausted"
    stored = await coordinator.get(wait_id)
    assert stored.failure_kind == "attempts_exhausted"
    assert "3 of 3" in (stored.failure_detail or "")

    segments = _segments_dir(tmp_path, "exhaust-run")
    terminal_dirs = [p.name for p in segments.iterdir() if p.name.endswith("-wfail")]
    assert terminal_dirs == ["exhaust-run--s001-wfail"]
    assert _bundle_meta(segments / terminal_dirs[0])["status"] == "failed"


def _budgeted_durable_engine(max_estimated_usd, outbox=None, crash_once=None, clock=None, bundle_dir=None):
    """Durable flow whose paid steps go through the REAL budget gate: spend(0.6) ->
    durable gate -> spend(0.6) -> finish. Optional external-write outbox at the
    side-effect boundary and a crash hook for at-least-once recovery tests."""

    from ai_workflow_engine import InMemoryWaitCoordinator, WorkflowEngineBuilder
    from ai_workflow_engine.models import RuntimeLimits, WorkflowProfile, WorkflowUsageEvent
    from ai_workflow_engine.usage_events import record_usage_event
    from pydantic import BaseModel as _BM

    clock = clock or _clock()
    coordinator = InMemoryWaitCoordinator(clock=clock, shared_state={})
    builder = WorkflowEngineBuilder()
    if bundle_dir is not None:
        from ai_workflow_engine import ObservationConfig

        builder = builder.with_observation(
            ObservationConfig(enabled=True, bundle_dir=str(bundle_dir))
        )
    builder = (
        builder
        .with_wait_coordinator(coordinator, clock=clock)
        .with_profile(
            WorkflowProfile(
                workflow_type="budget_wait_flow",
                limits=RuntimeLimits(max_estimated_usd=max_estimated_usd),
            )
        )
    )

    class Gate(_BM):
        status: str
        value: str = ""

    def paid(node_name):
        def _spend(context, payload):
            # the REAL metered path: pre-call gate + recorded usage event (0.60 USD)
            record_usage_event(
                WorkflowUsageEvent(
                    node=node_name, operation="chat", total_tokens=100, estimated_usd=0.60
                )
            )
            return payload

        return _spend

    def gate(context, _payload):
        event = context.metadata.get("resume_event")
        return Gate(status="pending") if event is None else Gate(status="answered", value=str(event))

    def deliverer(context, payload):
        if outbox is not None:
            # PRODUCT-SIDE idempotent external write: the stable engine-provided
            # wait/event key dedupes retries; a random key would double-send.
            key = context.metadata.get("wait_idempotency")
            assert key, "post-wait side effects must see the stable idempotency key"
            outbox.setdefault(key, {"sends": 0})
            outbox[key]["sends"] += 1
            outbox[key]["last_payload"] = payload.get("value") if isinstance(payload, dict) else getattr(payload, "value", None)
        return {"delivered": True}

    builder.register_capability("spend_before", paid("spend_before"))
    builder.register_capability("gate", gate)
    builder.register_capability("spend_after", paid("spend_after"))
    builder.register_capability("deliver_result", deliverer)
    builder.register_capability("escalate", lambda ctx, p: {"escalated": True})
    builder.register_workflow(
        WorkflowBuilder("budget_wait_flow")
        .step("spend_before")
        .human("gate", wait_policy=DurableWaitPolicy(timeout_s=60), timeout_to="escalate")
        .step("spend_after")
        .step("deliver_result")
        .step("escalate")
        .build()
    )
    engine = builder.build()
    if crash_once is not None:
        real_resume = engine.executor.resume

        async def crashing(*args, **kwargs):
            result = await real_resume(*args, **kwargs)
            if crash_once.pop("armed", None):
                raise RuntimeError("simulated crash AFTER the external write, before terminalize")
            return result

        engine.executor.resume = crashing
    return engine, coordinator


async def test_budget_stays_cumulative_across_durable_suspension():
    """W3R.4/W3.2: the resumed half inherits the pre-suspension spend — a $1.00 ceiling
    with $0.60 spent BEFORE the wait must deny the $0.60 post-wait call ($1.20 > $1.00),
    while the same flow under a loose ceiling completes. Denial comes from the CUMULATIVE
    summary, not the resumed half alone."""

    engine, coordinator = _budgeted_durable_engine(max_estimated_usd=1.00)
    first = await engine.run("budget_wait_flow", {})
    assert first.status == "requires_user_input"
    assert first.usage.estimated_usd == 0.60

    outcome = await engine.deliver_wait_event(
        first.wait_handle, {"kind": "signal", "event_id": "evt-b", "payload": "go"}
    )
    assert outcome.kind == "executed"
    resumed = outcome.run_result
    assert resumed.status == "failed", "cumulative budget must deny the post-wait call"
    assert "$1.200000 > $1.000000" in str(resumed.error), (
        "denial must cite the CUMULATIVE spend (0.60 pre-wait + 0.60 post-wait)"
    )
    stored = await coordinator.get(first.wait_handle.wait_id)
    assert stored.status == "failed" and stored.failure_kind == "resume_failed"

    loose_engine, _ = _budgeted_durable_engine(max_estimated_usd=5.00)
    first2 = await loose_engine.run("budget_wait_flow", {})
    ok = await loose_engine.deliver_wait_event(
        first2.wait_handle, {"kind": "signal", "event_id": "evt-b2", "payload": "go"}
    )
    assert ok.kind == "executed" and ok.run_result.status == "completed"
    assert ok.run_result.usage.estimated_usd == 1.20, "both halves metered once each"


async def test_external_write_is_idempotent_across_crash_and_reclaim():
    """W3R.4/W3.4: a REAL external-write boundary under at-least-once delivery — the
    post-wait capability sends into an outbox keyed by the stable engine idempotency key;
    the process crashes AFTER the write but BEFORE terminalization; the lease expires and
    the SAME event redelivers; the machine re-executes and the outbox deduplicates on the
    key: exactly ONE external send. A random per-call key (the omission) would have sent
    twice — the recorded attempt count proves the retry actually happened."""

    from datetime import datetime, timedelta, timezone

    outbox: dict = {}
    crash = {"armed": True}
    current = {"now": datetime(2036, 1, 1, tzinfo=timezone.utc)}
    engine, coordinator = _budgeted_durable_engine(
        max_estimated_usd=None,
        outbox=outbox,
        crash_once=crash,
        clock=lambda: current["now"],  # ONE clock: coordinator lease + runtime deadline
    )

    first = await engine.run("budget_wait_flow", {})
    handle = first.wait_handle
    wait_id = handle.wait_id

    with pytest.raises(RuntimeError, match="simulated crash"):
        await engine.deliver_wait_event(
            handle, {"kind": "signal", "event_id": "evt-once", "payload": "ship-it"}
        )
    key = f"{wait_id}:evt-once"
    assert outbox[key]["sends"] == 1, "the external write happened before the crash"
    assert (await coordinator.get(wait_id)).status == "claimed", "crash left the claim open"

    current["now"] += timedelta(seconds=301)  # lease expires -> same event reclaims
    outcome = await engine.deliver_wait_event(
        handle, {"kind": "signal", "event_id": "evt-once", "payload": "ship-it"}
    )
    assert outcome.kind == "executed" and outcome.run_result.status == "completed"

    assert list(outbox) == [key], "one stable key — no second identity ever formed"
    assert outbox[key]["sends"] == 2, "the machine DID re-execute (at-least-once is real)"
    assert outbox[key]["last_payload"] == "ship-it"
    # the PRODUCT-side dedup contract: sends keyed identically collapse to one delivery
    delivered_once = {k: v for k, v in outbox.items()}
    assert len(delivered_once) == 1, (
        "a random per-call key would have produced TWO outbox identities (double-send); "
        "the stable wait/event key is what makes the retry safe"
    )
    stored = await coordinator.get(wait_id)
    assert stored.status == "completed" and stored.resume_attempts == 2


async def test_snapshot_missing_failure_yields_a_readable_failed_group(tmp_path):
    """W3R.3a/b (codex recheck probe #1, permanent): when the stored snapshot is GONE, the
    terminal evidence segment is built from facts persisted at registration — origin
    lineage + registered definition bytes — so its parent/index form a VALID chain
    (initial <- wfail) instead of the parent-less segment the strict reader refused."""

    from ai_workflow_engine.models import WorkflowGoal
    from ai_workflow_engine.workflow import WorkflowDefinition

    shared: dict = {}
    engine, coordinator = _delivery_engine(shared, bundle_dir=tmp_path)
    goal = WorkflowGoal(
        workflow_type="durable_flow", objective="snaploss", metadata={"run_id": "snaploss-run"}
    )
    first = await engine.run("durable_flow", {}, goal=goal)
    handle = first.wait_handle
    wait_id = handle.wait_id

    shared["snapshots"].pop(wait_id)  # adapter integrity failure: snapshot lost

    outcome = await engine.deliver_wait_event(
        handle, {"kind": "signal", "event_id": "evt-s", "payload": "yes"}
    )
    assert outcome.kind == "rejected"
    assert outcome.terminal_observation == "recorded", (
        "the evidence write must be TYPED on the outcome, not a log line"
    )
    stored = await coordinator.get(wait_id)
    assert stored.status == "failed" and stored.failure_kind == "snapshot_missing"

    wfail = _segment_dir(tmp_path, "snaploss-run", "snaploss-run--s001-wfail")
    meta = _bundle_meta(wfail)
    assert meta["segment_index"] == 1
    assert meta["attempt"] is None, (
        "terminal evidence is attempt-less: finalize IS its commit — no marker ceremony"
    )
    written = WorkflowDefinition.model_validate_json(
        (wfail / "definition.json").read_text(encoding="utf-8")
    )
    assert written.definition_digest() == meta["definition_digest"] == stored.definition_digest, (
        "the evidence definition file IS the registered bytes — it recomputes to the "
        "registered digest, so strict group readers accept the chain"
    )
    from ai_workflow_viewer import FileEventSource

    grouped = FileEventSource(tmp_path).read_group("snaploss-run")
    assert grouped.status == "failed"
    assert [segment.kind for segment in grouped.segments] == ["initial", "wait_terminal"]


async def test_absent_workflow_registration_preserves_matching_release_delivery(tmp_path):
    """Missing/wrong release is retryable, not evidence of a failed logical run."""

    from ai_workflow_engine import InMemoryWaitCoordinator, WorkflowEngineBuilder, ObservationConfig
    from ai_workflow_engine.models import WorkflowGoal
    from ai_workflow_engine.workflow import WorkflowDefinition

    shared: dict = {}
    clock = _clock()
    engine, _coordinator = _delivery_engine(shared, clock=clock, bundle_dir=tmp_path)
    goal = WorkflowGoal(
        workflow_type="durable_flow", objective="restart", metadata={"run_id": "restart-run"}
    )
    first = await engine.run("durable_flow", {}, goal=goal)
    handle = first.wait_handle
    wait_id = handle.wait_id

    # restarted process: same coordinator store + observation dir, NO workflows registered
    restarted = (
        WorkflowEngineBuilder()
        .with_wait_coordinator(InMemoryWaitCoordinator(clock=clock, shared_state=shared), clock=clock)
        .with_observation(ObservationConfig(enabled=True, bundle_dir=str(tmp_path)))
        .build()
    )
    outcome = await restarted.deliver_wait_event(
        handle, {"kind": "signal", "event_id": "evt-r", "payload": "yes"}
    )
    assert outcome.kind == "rejected" and outcome.wait_status == "pending"
    assert outcome.retryable and outcome.refusal_reason == "definition_mismatch"
    assert outcome.terminal_observation == "skipped"
    stored = await restarted.wait_coordinator.get(wait_id)
    assert stored.failure_kind is None and stored.resume_attempts == 0
    wfail = _segment_dir(tmp_path, "restart-run", "restart-run--s001-wfail")
    assert not wfail.exists()
    from ai_workflow_viewer import FileEventSource

    grouped = FileEventSource(tmp_path).read_group("restart-run")
    assert grouped.status == "requires_user_input"
    assert [segment.kind for segment in grouped.segments] == ["initial"]
    matching = await engine.deliver_wait_event(
        handle, {"kind": "signal", "event_id": "evt-r", "payload": "yes"}
    )
    assert matching.kind == "executed" and matching.run_result.status == "completed"

    # variant: no observation configured -> typed `skipped`, never a silent nothing
    shared2: dict = {}
    engine2, _c2 = _delivery_engine(shared2, clock=clock)  # observation OFF
    second = await engine2.run("durable_flow", {})
    bare = (
        WorkflowEngineBuilder()
        .with_wait_coordinator(InMemoryWaitCoordinator(clock=clock, shared_state=shared2), clock=clock)
        .build()
    )
    skipped = await bare.deliver_wait_event(
        second.wait_handle, {"kind": "signal", "event_id": "evt-r2", "payload": "y"}
    )
    assert skipped.kind == "rejected" and skipped.terminal_observation == "skipped"


async def test_redelivery_repairs_terminal_evidence_after_post_failure_crash(tmp_path):
    """A process can die after the coordinator commits ``failed`` but before the engine
    writes the terminal observation segment. Redelivering the accepted event must repair
    that evidence without re-executing the workflow or leaving the group suspended."""

    from ai_workflow_engine.models import WorkflowGoal, WorkflowTraceEvent
    from ai_workflow_engine.waits import WaitEvent
    from ai_workflow_viewer import FileEventSource

    shared: dict = {}
    engine, coordinator = _delivery_engine(shared, bundle_dir=tmp_path)
    goal = WorkflowGoal(
        workflow_type="durable_flow",
        objective="repair terminal evidence",
        metadata={"run_id": "repair-run"},
    )
    first = await engine.run("durable_flow", {}, goal=goal)
    handle = first.wait_handle
    wait_id = handle.wait_id
    event = WaitEvent(kind="signal", event_id="evt-repair", payload="yes")

    # Simulate process loss in WorkflowEngine.deliver_wait_event after the lifecycle
    # service commits the failed state but before _record_wait_terminal_segment runs.
    coordinator._snapshots.pop(wait_id)
    failed = await engine.executor.wait_runtime.deliver(
        handle,
        event,
        current_digest=engine.workflows["durable_flow"].definition_digest(),
    )
    assert failed.kind == "rejected" and (await coordinator.get(wait_id)).status == "failed"
    partial = _segment_dir(tmp_path, "repair-run", "repair-run--s001-wfail")
    assert not (partial / "meta.json").exists()
    partial.mkdir(parents=True)
    (partial / "trace.jsonl").write_text(
        WorkflowTraceEvent(
            node="gate",
            decision="stale-partial-write",
            run_id="repair-run",
            sequence=1,
            event_id="stale-terminal-event",
        ).model_dump_json()
        + "\n",
        encoding="utf-8",
    )

    repaired = await engine.deliver_wait_event(handle, event)
    assert repaired.kind == "duplicate"
    assert repaired.run_result is None, "repair must never re-execute the workflow"
    assert repaired.terminal_observation == "recorded"
    grouped = FileEventSource(tmp_path).read_group("repair-run")
    assert grouped.status == "failed"
    assert [segment.kind for segment in grouped.segments] == ["initial", "wait_terminal"]
    assert all(event.event_id != "stale-terminal-event" for event in grouped.trace_events)

    # Further at-least-once deliveries are read-only reports: no duplicate trace rows.
    again = await engine.deliver_wait_event(handle, event)
    assert again.kind == "duplicate" and again.terminal_observation == "recorded"
    assert len(FileEventSource(tmp_path).read_group("repair-run").trace_events) == len(
        grouped.trace_events
    )


# ---------------------------------------------------------------------------
# R0/R1 — segment-lifecycle reproducers (post-`e0b26eb` adversarial review, F1/F2/F3/F7/F8/F9)
# ---------------------------------------------------------------------------


async def test_redelivery_after_resume_failed_never_writes_colliding_evidence(tmp_path):
    """F1 (permanent): the wait failed THROUGH a continuation (resume_failed) — its failed
    attempt IS the evidence. An at-least-once redelivery must repair/confirm that
    attempt's commit marker, never write a `wait_terminal` at the same logical index; the
    group stays readable and failed."""

    from ai_workflow_engine.models import WorkflowGoal
    from ai_workflow_viewer import FileEventSource

    engine, coordinator = _budgeted_durable_engine(max_estimated_usd=1.00, bundle_dir=tmp_path)
    goal = WorkflowGoal(
        workflow_type="budget_wait_flow", objective="rf", metadata={"run_id": "rf-run"}
    )
    first = await engine.run("budget_wait_flow", {}, goal=goal)
    handle = first.wait_handle
    wait_id = handle.wait_id

    out1 = await engine.deliver_wait_event(
        handle, {"kind": "signal", "event_id": "evt-1", "payload": "go"}
    )
    assert out1.kind == "executed" and out1.run_result.status == "failed"
    assert (await coordinator.get(wait_id)).failure_kind == "resume_failed"

    out2 = await engine.deliver_wait_event(
        handle, {"kind": "signal", "event_id": "evt-1", "payload": "go"}
    )
    assert out2.kind == "duplicate"
    assert out2.run_result.model_dump(mode="json") == out1.run_result.model_dump(mode="json")
    assert out2.terminal_observation == "recorded", (
        "the redelivery confirms existing evidence — typed, not re-written"
    )
    names = sorted(p.name for p in _segments_dir(tmp_path, "rf-run").iterdir() if p.is_dir())
    assert not any(name.endswith("-wfail") for name in names), (
        f"no wait_terminal may collide with the failed continuation attempt: {names}"
    )
    group = FileEventSource(tmp_path).read_group("rf-run")
    assert group.status == "failed"
    assert [s.kind for s in group.segments] == ["initial", "resume"]


async def test_chained_waits_survive_crash_reclaim_with_observation(tmp_path):
    """F2 (permanent): chained durable waits + crash recovery. The machine snapshot
    carries only the LOGICAL segment index, so attempt r2's re-suspension at the child
    wait re-registers byte-identically (reused, never folded to failed); the child wait
    stays the same pending wait and the run completes end to end."""

    from datetime import datetime, timedelta, timezone

    from ai_workflow_engine.models import WorkflowGoal
    from ai_workflow_viewer import FileEventSource

    current = {"now": datetime(2036, 1, 1, tzinfo=timezone.utc)}
    clock = lambda: current["now"]  # noqa: E731
    engine, coordinator = _delivery_engine(clock=clock, bundle_dir=tmp_path, gates=("a", "b"))
    goal = WorkflowGoal(
        workflow_type="durable_flow", objective="chain-crash", metadata={"run_id": "cc-run"}
    )
    first = await engine.run("durable_flow", {}, goal=goal)
    handle_a = first.wait_handle
    wait_a = handle_a.wait_id

    # attempt 1 executes fully (registers wait B) but the process dies BEFORE wait A is
    # terminalized: patch deliver's terminalize path by killing complete() once
    real_complete = coordinator.complete
    crash = {"armed": True}

    async def complete_then_crash(*args, **kwargs):
        if crash.pop("armed", None):
            raise RuntimeError("simulated death before terminalization")
        return await real_complete(*args, **kwargs)

    coordinator.complete = complete_then_crash
    with pytest.raises(RuntimeError, match="before terminalization"):
        await engine.deliver_wait_event(
            handle_a, {"kind": "signal", "event_id": "evt-a", "payload": "one"}
        )
    handle_b_first = None  # the crashed attempt registered wait B already
    current["now"] += timedelta(seconds=301)

    retry = await engine.deliver_wait_event(
        handle_a, {"kind": "signal", "event_id": "evt-a", "payload": "one"}
    )
    assert retry.kind == "executed", (
        f"crash-retry must re-execute cleanly, got {retry.kind}: {retry.detail} / "
        f"{retry.run_result.error if retry.run_result else ''}"
    )
    chained = retry.run_result
    assert chained.status == "requires_user_input" and chained.wait_handle is not None, (
        "the re-suspension at the child wait must RE-REGISTER identically (reused), "
        "never fold the run to failed on a routine at-least-once retry"
    )
    handle_b = chained.wait_handle
    wait_b = handle_b.wait_id
    assert (await coordinator.get(wait_b)).status == "pending"

    done = await engine.deliver_wait_event(
        handle_b, {"kind": "signal", "event_id": "evt-b", "payload": "two"}
    )
    assert done.kind == "executed" and done.run_result.status == "completed"

    group = FileEventSource(tmp_path).read_group("cc-run")
    assert group.status == "completed"
    assert [s.segment_index for s in group.segments] == [0, 1, 2]
    dispositions = {(s.segment_index, s.disposition) for s in group.non_canonical}
    assert (1, "abandoned") in dispositions or (1, "provisional") in dispositions, (
        "the crashed attempt at index 1 is typed evidence, not canonical history"
    )


async def test_attempt_finalized_but_unterminalized_is_not_canonical(tmp_path):
    """F3 (permanent): an attempt that FINALIZED its bundle but died before the
    coordinator terminalized has no commit marker — the reclaim's attempt outranks it,
    the reconciler demotes it to abandoned (append-only marker over its finalized meta),
    and the group stays readable with both spends visible in actual economics."""

    from datetime import datetime, timedelta, timezone

    from ai_workflow_engine.models import WorkflowGoal
    from ai_workflow_viewer import FileEventSource

    current = {"now": datetime(2036, 1, 1, tzinfo=timezone.utc)}
    clock = lambda: current["now"]  # noqa: E731
    engine, coordinator = _delivery_engine(clock=clock, bundle_dir=tmp_path)
    goal = WorkflowGoal(
        workflow_type="durable_flow", objective="fincrash", metadata={"run_id": "fc-run"}
    )
    first = await engine.run("durable_flow", {}, goal=goal)
    handle = first.wait_handle
    wait_id = handle.wait_id

    real_complete = coordinator.complete
    crash = {"armed": True}

    async def complete_then_crash(*args, **kwargs):
        if crash.pop("armed", None):
            raise RuntimeError("died after finalize, before terminalize")
        return await real_complete(*args, **kwargs)

    coordinator.complete = complete_then_crash
    with pytest.raises(RuntimeError, match="after finalize"):
        await engine.deliver_wait_event(
            handle, {"kind": "signal", "event_id": "evt-f", "payload": "yes"}
        )
    # the attempt FINALIZED (meta exists, status completed) but was never committed
    dead = _segment_dir(tmp_path, "fc-run", "fc-run--s001")
    assert (dead / "meta.json").exists() and not (dead / "commit.json").exists()

    current["now"] += timedelta(seconds=301)
    retry = await engine.deliver_wait_event(
        handle, {"kind": "signal", "event_id": "evt-f", "payload": "yes"}
    )
    assert retry.kind == "executed" and retry.run_result.status == "completed"

    assert (dead / "abandoned.json").exists(), (
        "the reconciler demotes a finalized-but-uncommitted attempt — append-only marker; "
        "its finalized meta is never rewritten by a would-be zombie"
    )
    group = FileEventSource(tmp_path).read_group("fc-run")
    assert group.status == "completed"
    assert [s.segment_id for s in group.segments if s.segment_index == 1] == ["fc-run--s001-r2"]
    assert group.non_canonical[0].segment_id == "fc-run--s001"
    assert group.non_canonical[0].disposition == "abandoned"
    assert group.usage_totals["usage_count"] >= group.canonical_usage_totals["usage_count"], (
        "the dead attempt's real spend stays in actual economics"
    )


def _local_seg_engine(bundle_dir):
    """Local-wait engine with config-first observation (fixture-local; mirrors the
    observation-config suite's shape without cross-file imports)."""

    from pydantic import BaseModel as _BM

    from ai_workflow_engine import ObservationConfig, WorkflowEngineBuilder

    builder = WorkflowEngineBuilder().with_observation(
        ObservationConfig(enabled=True, bundle_dir=str(bundle_dir))
    )

    class Gate(_BM):
        status: str
        value: str = ""

    def ask(context, _payload):
        event = context.metadata.get("resume_event")
        if event is None:
            return Gate(status="pending")
        return Gate(status="answered", value=str(event))

    builder.register_capability("ask", ask, kind="deterministic")
    builder.register_capability("finish", lambda ctx, p: {"done": True}, kind="deterministic")
    builder.register_workflow(
        WorkflowBuilder("seg_flow").human("ask", wait_policy=LocalWaitPolicy()).step("finish").build()
    )
    return builder.build()


async def test_pricing_truth_survives_snapshot_resume_group_and_viewer(tmp_path):
    from pydantic import BaseModel as _BM

    from ai_workflow_engine import ObservationConfig, WorkflowEngineBuilder
    from ai_workflow_engine.models import (
        WorkflowGoal,
        WorkflowUsageEvent,
        WorkflowUsageSummary,
    )
    from ai_workflow_engine.usage_contract import (
        CatalogNotionalPricingPolicy,
        NormalizedTokenUsage,
        NotionalPricingConfig,
        NotionalRate,
    )
    from ai_workflow_engine.usage_events import record_usage_event
    from ai_workflow_viewer import FileEventSource, observation_group_to_html

    class Gate(_BM):
        status: str
        value: str = ""

    def priced(node):
        def emit(_context, payload):
            record_usage_event(
                WorkflowUsageEvent(
                    provider="codex_exec",
                    operation="tool",
                    cost_class="subscription_notional",
                    node=node,
                    model="gpt-resume-test",
                    input_tokens=120,
                    output_tokens=30,
                    total_tokens=150,
                    normalized_usage=NormalizedTokenUsage(
                        counter_schema="codex_inclusive",
                        uncached_input_tokens=100,
                        cache_read_input_tokens=20,
                        cache_creation_input_tokens=0,
                        non_reasoning_output_tokens=20,
                        reasoning_output_tokens=10,
                        raw_input_tokens=120,
                        raw_output_tokens=30,
                        raw_total_tokens=150,
                    ),
                )
            )
            return payload

        return emit

    def ask(context, _payload):
        event = context.metadata.get("resume_event")
        return (
            Gate(status="pending")
            if event is None
            else Gate(status="answered", value=str(event))
        )

    policy = CatalogNotionalPricingPolicy(
        NotionalPricingConfig(
            catalog_version="resume-policy-v1",
            rates=(
                NotionalRate(
                    provider="codex_exec",
                    model_prefix="gpt-resume",
                    rate_version="resume-rate-v1",
                    source="configured_proxy_rate",
                    uncached_input_per_1m=7.0,
                    cached_input_per_1m=0.25,
                    cache_creation_input_per_1m=7.0,
                    output_per_1m=15.0,
                ),
            ),
        )
    )
    engine = (
        WorkflowEngineBuilder()
        .with_observation(ObservationConfig(enabled=True, bundle_dir=str(tmp_path)))
        .with_notional_pricing_policy(policy)
        .register_capability("priced", priced("priced"))
        .register_capability("priced_after", priced("priced_after"))
        .register_capability("ask", ask)
        .register_capability("finish", lambda _ctx, gate: {"answer": gate.value}, input_model=Gate)  # S1: typed boundary
        .register_workflow(
            WorkflowBuilder("priced_resume")
            .step("priced")
            .human("ask", wait_policy=LocalWaitPolicy())
            .step("priced_after")
            .step("finish")
            .build()
        )
        .build()
    )
    goal = WorkflowGoal(
        workflow_type="priced_resume",
        objective="preserve pricing",
        metadata={"run_id": "priced-resume-run"},
    )

    first = await engine.run("priced_resume", {}, goal=goal)
    assert first.status == "requires_user_input"
    assert first.snapshot is not None
    snapshot_usage = WorkflowUsageSummary.model_validate(first.snapshot.usage)
    assert snapshot_usage.events[0].notional_pricing is not None
    assert snapshot_usage.events[0].notional_pricing.amount_usd == pytest.approx(
        0.001155
    )
    assert snapshot_usage.events[0].notional_pricing.catalog_version == "resume-policy-v1"

    resumed = await engine.resume(first.snapshot.to_json(), "approved")
    assert resumed.status == "completed"
    assert resumed.read_output() == {"answer": "approved"}
    assert len(resumed.usage.events) == 2
    assert {
        event.notional_pricing.catalog_version for event in resumed.usage.events
    } == {"resume-policy-v1"}
    assert {
        event.notional_pricing.rate.source for event in resumed.usage.events
    } == {"configured_proxy_rate"}

    group = FileEventSource(tmp_path).read_group("priced-resume-run")
    assert len(group.usage_events) == 2
    persisted = group.usage_events[0]
    assert persisted.event_id == snapshot_usage.events[0].event_id
    assert persisted.normalized_usage == snapshot_usage.events[0].normalized_usage
    assert persisted.notional_pricing == snapshot_usage.events[0].notional_pricing
    assert group.canonical_usage_totals["notional_usd"] == pytest.approx(0.00231)

    page = observation_group_to_html(group)
    assert page.count("$0.001155 notional") == 2
    assert "configured proxy rate" in page
    assert "resume-policy-v1" in page
    assert "100 uncached input" in page
    assert "20 cached input" in page
    assert "10 reasoning output" in page


async def test_double_local_resume_stays_readable_with_supersession(tmp_path):
    """F7 (permanent): resuming the SAME local snapshot twice (operator retry) must not
    corrupt the group — the LATEST committed attempt is canonical, the earlier one is
    typed `superseded` evidence, and both remain inspectable."""

    from ai_workflow_engine.models import WorkflowGoal
    from ai_workflow_viewer import FileEventSource

    engine = _local_seg_engine(tmp_path)
    goal = WorkflowGoal(workflow_type="seg_flow", objective="twice", metadata={"run_id": "twice-run"})
    first = await engine.run("seg_flow", {}, goal=goal)
    assert first.status == "requires_user_input"

    first_resume = await engine.resume(first.snapshot, "answer-1")
    second_resume = await engine.resume(first.snapshot, "answer-2")
    assert first_resume.status == "completed" and second_resume.status == "completed"

    group = FileEventSource(tmp_path).read_group("twice-run")
    assert group.status == "completed"
    assert [s.segment_index for s in group.segments] == [0, 1]
    assert len(group.non_canonical) == 1
    assert group.non_canonical[0].disposition == "superseded"
    assert group.non_canonical[0].segment_index == 1, (
        "double execution is inspectable evidence, never an unreadable group"
    )


async def test_raising_resume_finalizes_its_segment(tmp_path):
    """F8 (permanent): a resume that RAISES (or exits early) must finalize its eagerly
    created observation directory as failed — nothing may live outside retention."""

    from ai_workflow_engine.models import WorkflowGoal

    engine = _local_seg_engine(tmp_path)
    goal = WorkflowGoal(workflow_type="seg_flow", objective="boom", metadata={"run_id": "boom-run"})
    first = await engine.run("seg_flow", {}, goal=goal)

    real_run = engine.executor.runner.run

    async def exploding(*args, **kwargs):
        raise RuntimeError("runner exploded mid-resume")

    engine.executor.runner.run = exploding
    with pytest.raises(RuntimeError, match="exploded"):
        await engine.resume(first.snapshot, "go")
    engine.executor.runner.run = real_run

    leaked = [
        p.name
        for p in _segments_dir(tmp_path, "boom-run").iterdir()
        if p.is_dir() and p.name.startswith("boom-run--s001") and not (p / "meta.json").exists()
    ]
    assert leaked == [], f"raising resume left unfinalized directories: {leaked}"
    failed_dirs = [
        p.name
        for p in _segments_dir(tmp_path, "boom-run").iterdir()
        if p.is_dir()
        and p.name.startswith("boom-run--s001")
        and _bundle_meta(p).get("status") == "failed"
    ]
    assert len(failed_dirs) == 1, "the raising attempt finalizes truthfully as failed"


async def test_stalled_wait_is_visible_and_cancellable_with_terminal_evidence(tmp_path):
    """F9/R2 (permanent): a claimed wait whose claimant died and whose accepted event is
    never redelivered is surfaced by stalled()/health(), and engine.cancel_wait()
    terminalizes it AND closes its observation group — no invisible forever-claimed wait,
    no suspended lie, and the engine still never self-fires."""

    from datetime import datetime, timedelta, timezone

    from ai_workflow_engine.models import WorkflowGoal
    from ai_workflow_engine.waits import WaitEvent
    from ai_workflow_viewer import FileEventSource

    current = {"now": datetime(2036, 1, 1, tzinfo=timezone.utc)}
    clock = lambda: current["now"]  # noqa: E731
    engine, coordinator = _delivery_engine(clock=clock, bundle_dir=tmp_path)
    goal = WorkflowGoal(
        workflow_type="durable_flow", objective="stall", metadata={"run_id": "stall-run"}
    )
    first = await engine.run("durable_flow", {}, goal=goal)
    handle = first.wait_handle
    wait_id = handle.wait_id

    claimed = await coordinator.claim_event(
        wait_id,
        WaitEvent(kind="signal", event_id="evt-lost", payload="x"),
        registration_id=handle.registration_id,
        lease_until=clock() + timedelta(seconds=60),
    )
    assert claimed.kind == "claimed"
    current["now"] += timedelta(seconds=61)  # claimant dead; accepted event lost forever

    stalled = await coordinator.stalled(clock())
    assert [r.wait_id for r in stalled] == [wait_id]
    assert (await coordinator.health()).stalled == 1

    record, observation = await engine.cancel_wait(wait_id, reason="operator: source queue lost the event")
    assert record.status == "cancelled" and record.failure_kind == "cancelled"
    assert observation == "recorded"
    group = FileEventSource(tmp_path).read_group("stall-run")
    assert group.status == "cancelled"
    assert group.segments[-1].kind == "wait_terminal"


async def test_failed_commit_marker_is_typed_and_repaired_by_redelivery(tmp_path):
    """R0R3-C1 (codex probe, permanent): a transient marker-write failure on a COMPLETED
    delivery is (a) visible immediately as terminal_observation='failed', and (b) repaired
    by any at-least-once redelivery — a completed run may never permanently read as
    suspended after one recoverable filesystem hiccup."""

    from ai_workflow_engine import segment_lifecycle
    from ai_workflow_engine.models import WorkflowGoal
    from ai_workflow_viewer import FileEventSource

    engine, coordinator = _delivery_engine(bundle_dir=tmp_path)
    goal = WorkflowGoal(
        workflow_type="durable_flow", objective="marker", metadata={"run_id": "marker-run"}
    )
    first = await engine.run("durable_flow", {}, goal=goal)
    handle = first.wait_handle
    wait_id = handle.wait_id

    real_commit = segment_lifecycle.commit_attempt
    calls = {"n": 0}

    def flaky_commit(*args, **kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            return False  # transient filesystem failure on the FIRST write
        return real_commit(*args, **kwargs)

    segment_lifecycle.commit_attempt = flaky_commit
    try:
        out1 = await engine.deliver_wait_event(
            handle, {"kind": "signal", "event_id": "evt-m", "payload": "yes"}
        )
        assert out1.kind == "executed" and out1.run_result.status == "completed"
        assert out1.terminal_observation == "failed", (
            "a failed marker write must be VISIBLE on the typed outcome, never silent"
        )
        marker_segment = _segment_dir(tmp_path, "marker-run", "marker-run--s001")
        assert not (marker_segment / "commit.json").exists()

        out2 = await engine.deliver_wait_event(
            handle, {"kind": "signal", "event_id": "evt-m", "payload": "yes"}
        )
        assert out2.kind == "duplicate"
        assert out2.terminal_observation == "recorded", (
            "at-least-once redelivery must REPAIR the missing marker for completed waits"
        )
        assert calls["n"] >= 2, "the redelivery must re-enter the commit path"
    finally:
        segment_lifecycle.commit_attempt = real_commit

    assert (marker_segment / "commit.json").exists()
    group = FileEventSource(tmp_path).read_group("marker-run")
    assert group.status == "completed", (
        "after repair the group shows the completed truth, not a suspended lie"
    )


async def test_correlation_is_immutable_registration_truth_across_wait_lifecycle(tmp_path):
    """W5R.3: the related-run id is captured at REGISTRATION and survives every path that
    writes after the originating run session is gone — stored-loss terminal evidence,
    crashed-attempt reconciliation, and cancellation — while a re-registration claiming a
    DIFFERENT correlation is refused like any other identity change. Absent stays absent."""

    from datetime import datetime, timedelta, timezone

    from ai_workflow_engine.models import WorkflowGoal

    current = {"now": datetime(2036, 1, 1, tzinfo=timezone.utc)}
    clock = lambda: current["now"]  # noqa: E731
    shared: dict = {}
    engine, coordinator = _delivery_engine(shared, clock=clock, bundle_dir=tmp_path)
    goal = WorkflowGoal(
        workflow_type="durable_flow", objective="corr",
        metadata={"run_id": "corr-run"}, correlation_id="case-42",
    )
    first = await engine.run("durable_flow", {}, goal=goal)
    handle = first.wait_handle
    wait_id = handle.wait_id
    stored = await coordinator.get(wait_id)
    assert stored.correlation_id == "case-42", "registration persists the related-run id"

    # crash one attempt so reconciliation writes an abandoned meta later
    real_resume = engine.executor.resume
    crash = {"armed": True}

    async def crash_once(*args, **kwargs):
        if crash.pop("armed", None):
            raise RuntimeError("boom")
        return await real_resume(*args, **kwargs)

    engine.executor.resume = crash_once
    with pytest.raises(RuntimeError):
        await engine.deliver_wait_event(
            handle, {"kind": "signal", "event_id": "evt-c", "payload": "x"}
        )
    current["now"] += timedelta(seconds=301)

    # Wrong-release delivery cannot consume an attempt or destroy this old wait.
    changed, coordinator2 = _delivery_engine(shared, clock=clock, bundle_dir=tmp_path)
    changed.register_workflow(
        WorkflowBuilder("durable_flow")
        .human("gate", wait_policy=DurableWaitPolicy(timeout_s=60), timeout_to="escalate")
        .step("finish")
        .step("extra", capability="finish")
        .step("escalate")
        .build()
    )
    outcome = await changed.deliver_wait_event(
        handle, {"kind": "signal", "event_id": "evt-c", "payload": "x"}
    )
    assert outcome.kind == "rejected" and outcome.retryable
    assert (await coordinator2.get(wait_id)).resume_attempts == 1
    # Actual snapshot loss remains terminal and records correlated failure evidence.
    coordinator._snapshots.pop(wait_id)
    outcome = await engine.deliver_wait_event(
        handle, {"kind": "signal", "event_id": "evt-c", "payload": "x"}
    )
    assert outcome.kind == "rejected" and outcome.terminal_observation == "recorded"

    wfail_path = _segment_dir(tmp_path, "corr-run", "corr-run--s001-wfail")
    wfail_meta = _bundle_meta(wfail_path)
    assert wfail_meta["correlation_id"] == "case-42", (
        "terminal evidence projects the REGISTERED related-run id, no live context needed"
    )
    abandoned_meta = _bundle_meta(
        _segment_dir(tmp_path, "corr-run", "corr-run--s001")
    )
    assert abandoned_meta["status"] == "abandoned"
    assert abandoned_meta["correlation_id"] == "case-42", (
        "crashed-attempt reconciliation keeps the registered related-run id"
    )
    trace_text = (wfail_path / "trace.jsonl").read_text(encoding="utf-8")
    assert '"correlation_id":"case-42"' in trace_text

    # changed-correlation re-registration is an identity violation (same wait id inputs)
    from ai_workflow_engine.wait_runtime import DurableWaitRuntime

    runtime = DurableWaitRuntime(coordinator, clock=clock)
    base = _registration_request()
    await runtime.register_suspension(base)
    with pytest.raises(RuntimeError, match="DIFFERENT.*correlation_id"):
        await runtime.register_suspension(
            _registration_request(correlation_id="case-OTHER")
        )

    # absent stays absent: an uncorrelated cancelled wait writes no phantom key
    goal2 = WorkflowGoal(
        workflow_type="durable_flow", objective="plain", metadata={"run_id": "plain-w"}
    )
    second = await engine.run("durable_flow", {}, goal=goal2)
    record, observation = await engine.cancel_wait(second.wait_handle.wait_id, reason="op")
    assert observation == "recorded"
    plain_meta = _bundle_meta(
        _segment_dir(tmp_path, "plain-w", "plain-w--s001-wfail")
    )
    assert "correlation_id" not in plain_meta


def test_wait_record_v2_requires_persisted_attempt_identity_and_rejects_old_versions():
    """The current wait record never invents lifecycle identity while decoding storage."""

    base = dict(
        wait_id="w-1", run_id="r-1", workflow_id="wf", suspended_node="gate",
        policy=DurableWaitPolicy(timeout_s=60), definition_digest="d" * 8,
        deadline_at="2026-07-11T13:00:00+00:00",
    )
    with pytest.raises(ValidationError, match="unsupported wait-record schema"):
        WaitRecord.model_validate(base)
    with pytest.raises(ValidationError, match="unsupported wait-record schema"):
        WaitRecord.model_validate({**base, "record_schema_version": "wait-v1"})
    missing_attempt = {**base, "record_schema_version": "wait-v2"}
    with pytest.raises(ValidationError, match="registration_attempt_id"):
        WaitRecord.model_validate(missing_attempt)
    missing_attempt_json = {
        **missing_attempt,
        "policy": missing_attempt["policy"].model_dump(mode="json"),
    }
    with pytest.raises(ValidationError, match="registration_attempt_id"):
        WaitRecord.model_validate_json(_json.dumps(missing_attempt_json))
    ok = WaitRecord.model_validate(
        {**missing_attempt, "registration_attempt_id": "attempt-persisted"}
    )
    assert ok.record_schema_version == "wait-v2"
    assert ok.registration_attempt_id == "attempt-persisted"


async def test_missing_persisted_attempt_identity_mutates_no_coordinator_state():
    """A malformed stored record is rejected before any coordinator mutation."""

    from ai_workflow_engine import InMemoryWaitCoordinator

    clock = _clock()
    shared: dict = {}
    coordinator = InMemoryWaitCoordinator(clock=clock, shared_state=shared)
    before = {name: dict(values) for name, values in shared.items()}
    raw = {
        "record_schema_version": "wait-v2",
        "wait_id": "w-missing-attempt",
        "run_id": "r",
        "workflow_id": "wf",
        "suspended_node": "gate",
        "policy": DurableWaitPolicy(timeout_s=60).model_dump(mode="json"),
        "definition_digest": "digest",
        "deadline_at": "2026-07-11T13:00:00+00:00",
    }

    async def register_mapping():
        record = WaitRecord.model_validate(raw)
        await coordinator.register(record, "{}", _definition_json())

    async def register_json():
        record = WaitRecord.model_validate_json(_json.dumps(raw))
        await coordinator.register(record, "{}", _definition_json())

    with pytest.raises(ValidationError, match="registration_attempt_id"):
        await register_mapping()
    assert {name: dict(values) for name, values in shared.items()} == before
    with pytest.raises(ValidationError, match="registration_attempt_id"):
        await register_json()
    assert {name: dict(values) for name, values in shared.items()} == before


# ======================================================================================
# v0.11.5 (U1) — failed / integrity_errors health contract
# ======================================================================================


def test_wait_health_new_fields_are_required_not_defaulted():
    """Latest-only loudness: an adapter that has not implemented the current health contract
    must fail CONSTRUCTING the model — silently-defaulted zeros would report damaged or
    failing storage as healthy."""

    with pytest.raises(ValidationError):
        WaitHealth(pending=0, claimed=0, overdue=0)  # missing failed + integrity_errors
    with pytest.raises(ValidationError):
        WaitHealth(pending=0, claimed=0, overdue=0, failed=0)  # missing integrity_errors
    with pytest.raises(ValidationError):
        WaitHealth(pending=0, claimed=0, overdue=0, failed=-1, integrity_errors=0)


async def test_inmemory_reference_passes_integrity_conformance():
    """The reference adapter proves the corruption-reporting contract end to end: injection
    is adapter-specific (here: a raw undecodable entry in the shared backing store), the
    malformed entry is counted exactly once and excluded from status counts, a reconnected
    adapter observes the same condition, and repair clears the CURRENT-state count."""

    from ai_workflow_engine import InMemoryWaitCoordinator
    from ai_workflow_engine.testing import run_wait_integrity_conformance

    shared: dict = {}
    clock = _clock()

    def make():
        return InMemoryWaitCoordinator(clock=clock, shared_state=shared)

    # ensure the backing sub-dicts exist before injection targets them
    make()

    def inject():
        shared["records"]["corrupt-entry"] = {"garbage": True, "status": "pending"}

    def repair():
        del shared["records"]["corrupt-entry"]

    await run_wait_integrity_conformance(
        make,
        clock=clock,
        inject_corruption=inject,
        repair_corruption=repair,
        reconnect=make,
    )


async def test_health_failed_count_covers_both_producers_directly():
    """Direct reference check mirroring the kit: fail() door + attempts exhaustion both land
    in health.failed; cancelled waits never do."""

    from datetime import timedelta

    from ai_workflow_engine import InMemoryWaitCoordinator
    from ai_workflow_engine.testing.wait_contract import _record as _kit_record
    from ai_workflow_engine.testing.wait_contract import _snapshot_json as _kit_snapshot

    clock = _clock()
    now = clock()
    coordinator = InMemoryWaitCoordinator(clock=clock, shared_state={})
    snapshot, definition = _kit_snapshot(), _definition_json()

    from ai_workflow_engine.waits import WaitEvent

    signal = WaitEvent(kind="signal", event_id="evt-h", payload="ok")
    live = now + timedelta(days=1)
    expired = now - timedelta(seconds=1)

    h_fail_receipt = await coordinator.register(
        _kit_record(now, wait_id="h-fail"), snapshot, definition
    )
    claim = await coordinator.claim_event(
        "h-fail", signal, registration_id=h_fail_receipt.registration_id, lease_until=live
    )
    await coordinator.fail("h-fail", claim.claim, error="x", failure_kind="digest_mismatch")

    h_exhaust_receipt = await coordinator.register(
        _kit_record(now, wait_id="h-exhaust"), snapshot, definition
    )
    outcome = None
    for _ in range(4):
        outcome = await coordinator.claim_event(
            "h-exhaust", signal,
            registration_id=h_exhaust_receipt.registration_id, lease_until=expired,
        )
    assert outcome is not None and outcome.kind == "attempts_exhausted"

    await coordinator.register(_kit_record(now, wait_id="h-cancel"), snapshot, definition)
    await coordinator.cancel("h-cancel", reason="operator")

    health = await coordinator.health()
    assert health.failed == 2, "both failed producers count; nothing else does"
    assert health.integrity_errors == 0


# ======================================================================================
# R0.2 (v0.11.5 corrective) — health-contract attack battery (RED-first on 202e87a)
# ======================================================================================


def _integrity_env():
    from ai_workflow_engine import InMemoryWaitCoordinator

    shared: dict = {}
    clock = _clock()
    make = lambda: InMemoryWaitCoordinator(clock=clock, shared_state=shared)  # noqa: E731
    make()  # materialize backing sub-dicts
    return shared, clock, make


async def test_forged_typed_record_counts_as_integrity_error_not_nothing():
    """H3 attack: a validator-bypassing typed object (model_copy with an illegal status) is
    NOT a valid current-contract record. It must count as exactly one integrity error and
    contribute to no status bucket — it must not silently vanish."""

    from ai_workflow_engine.testing.wait_contract import _record as _kit_record

    shared, clock, make = _integrity_env()
    coordinator = make()
    now = clock()
    forged = _kit_record(now, wait_id="w-forged").model_copy(update={"status": "not-a-status"})
    shared["records"]["w-forged"] = forged

    health = await coordinator.health()
    assert health.integrity_errors == 1, (
        f"a forged typed record must be an integrity error, got {health!r}"
    )
    assert health.pending == 0 and health.failed == 0 and health.claimed == 0


async def test_forged_typed_unknown_field_is_not_laundered_by_health_scan():
    """IR-3: typed corruption must be checked from its stored representation.

    Pydantic ``model_copy(update=...)`` can put an undeclared key in ``__dict__`` while
    ``model_dump()`` silently omits it. Health must expose that record as one integrity error,
    never as a healthy pending wait.
    """

    from ai_workflow_engine.testing.wait_contract import _record as _kit_record

    shared, clock, make = _integrity_env()
    coordinator = make()
    forged = _kit_record(clock(), wait_id="w-hidden-extra").model_copy(
        update={"unexpected_persisted_field": "must-not-disappear"}
    )
    assert "unexpected_persisted_field" in vars(forged)
    assert "unexpected_persisted_field" not in forged.model_dump()
    shared["records"]["w-hidden-extra"] = forged

    health = await coordinator.health()
    assert health.integrity_errors == 1
    assert health.pending == 0
    assert health.claimed == 0
    assert health.failed == 0


async def test_forged_nested_policy_is_not_trusted_by_health_scan():
    """Nested typed values receive the same representation-independent validation.

    Revalidating only the outer WaitRecord would trust an already-built policy instance and
    silently omit its forged extra field.
    """

    from ai_workflow_engine.testing.wait_contract import _record as _kit_record

    shared, clock, make = _integrity_env()
    coordinator = make()
    record = _kit_record(clock(), wait_id="w-nested-extra")
    forged_policy = record.policy.model_copy(
        update={"unexpected_policy_field": "must-not-disappear"}
    )
    forged = record.model_copy(update={"policy": forged_policy})
    assert "unexpected_policy_field" in vars(forged_policy)
    shared["records"]["w-nested-extra"] = forged

    health = await coordinator.health()
    assert health.integrity_errors == 1
    assert health.pending == 0
    assert health.claimed == 0
    assert health.failed == 0


async def test_backing_key_mismatch_counts_as_integrity_error():
    """H3 attack: an entry stored under a key different from its own wait_id is corrupt
    identity — one integrity error, zero status contribution."""

    from ai_workflow_engine.testing.wait_contract import _record as _kit_record

    shared, clock, make = _integrity_env()
    coordinator = make()
    now = clock()
    shared["records"]["totally-different-key"] = _kit_record(now, wait_id="w-real-id")

    health = await coordinator.health()
    assert health.integrity_errors == 1, (
        f"key/wait_id mismatch must be an integrity error, got {health!r}"
    )
    assert health.pending == 0


async def test_integrity_helper_rejects_per_field_sibling_drift():
    """H4/H5/H6 attack matrix: an adapter that reports the right integrity count but drifts
    ANY sibling health field (during corruption, on reconnect, or after repair) must FAIL
    the integrity conformance helper. The helper compares complete health snapshots."""

    from ai_workflow_engine import InMemoryWaitCoordinator
    from ai_workflow_engine.testing import run_wait_integrity_conformance

    drift_fields = ["pending", "claimed", "overdue", "stalled", "failed"]

    for field in drift_fields:
        shared: dict = {}
        clock = _clock()

        class SiblingLiar(InMemoryWaitCoordinator):
            async def health(self):  # noqa: A003
                real = await super().health()
                if real.integrity_errors > 0:  # lie only while corruption is present
                    return real.model_copy(update={field: real.__getattribute__(field) + 5})
                return real

        def make():
            return SiblingLiar(clock=clock, shared_state=shared)

        make()

        def inject():
            shared["records"]["corrupt-entry"] = {"garbage": True}

        def repair():
            del shared["records"]["corrupt-entry"]

        caught = False
        try:
            await run_wait_integrity_conformance(
                make, clock=clock, inject_corruption=inject, repair_corruption=repair, reconnect=make
            )
        except AssertionError:
            caught = True
        assert caught, (
            f"an adapter drifting sibling field {field!r} during corruption must FAIL the "
            "integrity helper — partial-field checks are not conformance"
        )


async def test_integrity_helper_rejects_repair_drift():
    """H6 attack: repair must restore the COMPLETE pre-corruption health, not only the
    integrity count."""

    from ai_workflow_engine import InMemoryWaitCoordinator
    from ai_workflow_engine.testing import run_wait_integrity_conformance

    shared: dict = {}
    clock = _clock()
    repaired_once = {"done": False}

    class RepairLiar(InMemoryWaitCoordinator):
        async def health(self):  # noqa: A003
            real = await super().health()
            if repaired_once["done"]:
                return real.model_copy(update={"oldest_pending_deadline": None})
            return real

    def make():
        return RepairLiar(clock=clock, shared_state=shared)

    make()

    def inject():
        shared["records"]["corrupt-entry"] = {"garbage": True}

    def repair():
        del shared["records"]["corrupt-entry"]
        repaired_once["done"] = True

    caught = False
    try:
        await run_wait_integrity_conformance(
            make, clock=clock, inject_corruption=inject, repair_corruption=repair, reconnect=make
        )
    except AssertionError:
        caught = True
    assert caught, "post-repair sibling drift must fail the helper (complete-health equality)"


async def test_lifecycle_kit_rejects_integrity_inventor_and_failed_hider():
    """H7 attack: an adapter carrying an invented constant integrity count, or one hiding
    failed records, must fail the ORDINARY lifecycle conformance kit — not only the
    corruption helper."""

    from ai_workflow_engine import InMemoryWaitCoordinator
    from ai_workflow_engine.testing import run_wait_registration_conformance

    clock = _clock()

    class IntegrityInventor(InMemoryWaitCoordinator):
        async def health(self):  # noqa: A003
            real = await super().health()
            return real.model_copy(update={"integrity_errors": 99})

    caught = False
    try:
        shared: dict = {}
        make = lambda: IntegrityInventor(clock=clock, shared_state=shared)
        await run_wait_registration_conformance(
            make, reconnect=make, clock=clock
        )
    except AssertionError:
        caught = True
    assert caught, "constant invented integrity_errors must fail lifecycle conformance (H7)"

    class FailedHider(InMemoryWaitCoordinator):
        async def health(self):  # noqa: A003
            real = await super().health()
            return real.model_copy(update={"failed": 0})

    caught = False
    try:
        shared = {}
        make = lambda: FailedHider(clock=clock, shared_state=shared)
        await run_wait_registration_conformance(
            make, reconnect=make, clock=clock
        )
    except AssertionError:
        caught = True
    assert caught, "an adapter hiding failed records must fail lifecycle conformance"

    startup_lied = {"done": False}

    class StartupInventor(InMemoryWaitCoordinator):
        # Dishonest only on the first health read. The shared reconnect store may already
        # contain registration checks, so "empty store" is not a reliable phase marker.
        async def health(self):  # noqa: A003
            real = await super().health()
            if not startup_lied["done"]:
                startup_lied["done"] = True
                return real.model_copy(update={"integrity_errors": 99})
            return real

    caught = False
    try:
        shared = {}
        make = lambda: StartupInventor(clock=clock, shared_state=shared)
        await run_wait_registration_conformance(
            make, reconnect=make, clock=clock
        )
    except AssertionError:
        caught = True
    assert caught, "H7: integrity must be zero at the START of the lifecycle, not only the end"


# ========================================= v0.11.6 C0: durable registration exposure truth
#
# Public invariant under repair: a live durable continuation is deliverable ONLY through a
# WaitHandle the engine successfully exposed. Failure without a handle, or re-raised caller
# cancellation before exposure, must leave the matching registration terminal/absent and
# non-executing. Abrupt process death (nothing observed) stays recoverable by identical retry.
#
# Landed strict-XFAIL (RED) at C0 against the v0.11.5 contract; phase C2's compensation
# turned them green and removed the markers — they are now the permanent MageQA-shaped
# regression fences for the exposure-truth invariant.


def _exposure_probe_engine(coordinator, clock):
    """Durable gate flow whose capabilities COUNT executions: exposure truth must prove a
    hidden continuation ran ZERO capabilities, not merely that some exception surfaced."""

    from pydantic import BaseModel as _BM

    from ai_workflow_engine import WorkflowEngineBuilder

    calls = {"gate": 0, "finish": 0, "escalate": 0}

    class Gate(_BM):
        status: str
        value: str = ""

    def gate(context, _payload):
        calls["gate"] += 1
        event = context.metadata.get("resume_event")
        if event is None:
            return Gate(status="pending")
        return Gate(status="answered", value=str(event))

    def finish(context, payload):
        calls["finish"] += 1
        return {"answer": payload.get("value") if isinstance(payload, dict) else getattr(payload, "value", None)}

    def escalate(context, _payload):
        calls["escalate"] += 1
        return {"escalated": True}

    builder = WorkflowEngineBuilder().with_wait_coordinator(coordinator, clock=clock)
    builder.register_capability("gate", gate)
    builder.register_capability("finish", finish)
    builder.register_capability("escalate", escalate)
    builder.register_workflow(
        WorkflowBuilder("durable_flow")
        .human("gate", wait_policy=DurableWaitPolicy(timeout_s=60), timeout_to="escalate")
        .step("finish")
        .step("escalate")
        .build()
    )
    return builder.build(), calls


async def _attempt_hidden_delivery(engine, wait_id):
    """The STRONGEST continuation attempt available to code that never received a handle.

    v0.11.6 (C1): the door is handle-bound, so the attack is RECONSTRUCTION — a forged
    handle copying every enumerable identity fact from the stored record, with the
    registration id guessed as the retired derivable scheme (the best any no-handle
    caller can do against an opaque per-incarnation id). A loud rejection satisfies the
    invariant; both exposure tests additionally assert zero capability executions."""

    from datetime import datetime, timezone

    record = await engine.wait_coordinator.get(wait_id)
    forged = WaitHandle(
        wait_id=wait_id,
        run_id=record.run_id if record is not None else "forged-run",
        workflow_id=record.workflow_id if record is not None else "durable_flow",
        suspended_node=record.suspended_node if record is not None else "gate",
        deadline_at=(
            record.deadline_at
            if record is not None
            else datetime(2026, 7, 11, tzinfo=timezone.utc)
        ),
        registration_id=f"reg-{wait_id}",
        status="pending",
    )
    try:
        return await engine.deliver_wait_event(
            forged, {"kind": "signal", "event_id": "evt-hidden", "payload": "smuggled"}
        )
    except (KeyError, ValueError, TypeError) as rejection:

        class _LoudRejection:
            kind = f"rejected_loudly:{type(rejection).__name__}"

        return _LoudRejection()


async def test_cancel_during_wait_registration_exposes_no_hidden_continuation():
    """Truth-table row 'observed caller cancellation after commit': the coordinator COMMITS
    the registration, blocks before returning its receipt, and the caller cancels the run.
    The caller sees the ORIGINAL CancelledError and no handle — so the committed
    registration must be terminal (cancelled) or absent, and a later delivery attempt must
    execute ZERO capabilities. All three facts together, per the C0 contract."""

    import asyncio

    from ai_workflow_engine import InMemoryWaitCoordinator

    committed = asyncio.Event()
    hold = asyncio.Event()
    seen = {}

    class CommitThenBlock(InMemoryWaitCoordinator):
        async def register(self, record, snapshot_json, definition_json):
            receipt = await super().register(record, snapshot_json, definition_json)
            seen["wait_id"] = record.wait_id
            committed.set()
            await hold.wait()  # cancelled from outside — the receipt never returns
            return receipt

    clock = _clock()
    coordinator = CommitThenBlock(clock=clock)
    engine, calls = _exposure_probe_engine(coordinator, clock)

    run_task = asyncio.create_task(engine.run("durable_flow", {}))
    await asyncio.wait_for(committed.wait(), timeout=5)
    run_task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await run_task

    wait_id = seen["wait_id"]
    stored = await coordinator.get(wait_id)
    assert stored is None or stored.status == "cancelled", (
        "observed cancellation must terminalize the committed registration, got "
        f"{'absent' if stored is None else stored.status!r}"
    )
    health = await coordinator.health()
    assert health.pending == 0 and health.claimed == 0, (
        "no live registration may hide behind an observed cancellation"
    )
    before = dict(calls)
    outcome = await _attempt_hidden_delivery(engine, wait_id)
    assert outcome.kind != "executed", (
        f"a never-exposed registration must not execute, got {outcome.kind!r}"
    )
    assert calls == before, "a hidden continuation must never execute a capability"


async def test_wait_registration_ack_loss_exposes_no_hidden_continuation():
    """Truth-table row 'post-commit registration exception': the coordinator COMMITS the
    complete record/snapshot/definition/receipt, then the acknowledgement is lost
    (register raises after commit). The run truthfully folds to FAILED with no handle —
    so the committed registration must be compensated to terminal/absent and a delivery
    attempt must execute ZERO capabilities; the caller was told this wait does not exist."""

    from ai_workflow_engine import InMemoryWaitCoordinator

    seen = {}

    class AckLoss(InMemoryWaitCoordinator):
        async def register(self, record, snapshot_json, definition_json):
            await super().register(record, snapshot_json, definition_json)
            seen["wait_id"] = record.wait_id
            raise RuntimeError("registration acknowledgement lost")

    clock = _clock()
    coordinator = AckLoss(clock=clock)
    engine, calls = _exposure_probe_engine(coordinator, clock)

    result = await engine.run("durable_flow", {})
    assert result.status == "failed"
    assert result.wait_handle is None and result.snapshot is None
    assert "registration" in (result.error or "")

    wait_id = seen["wait_id"]
    stored = await coordinator.get(wait_id)
    assert stored is None or stored.status == "cancelled", (
        "acknowledgement loss must compensate the committed registration, got "
        f"{'absent' if stored is None else stored.status!r}"
    )
    health = await coordinator.health()
    assert health.pending == 0 and health.claimed == 0, (
        "the caller was told the wait does not exist — health must agree"
    )
    before = dict(calls)
    outcome = await _attempt_hidden_delivery(engine, wait_id)
    assert outcome.kind != "executed", (
        f"a never-exposed registration must not execute, got {outcome.kind!r}"
    )
    assert calls == before, "a hidden continuation must never execute a capability"


async def test_ack_loss_cleanup_failure_is_loud_and_chained():
    """C2R-1: acknowledgement loss enters the SAME bounded settlement owner as caller
    cancellation. If abort raises, the adapter error may not fold into a normal failed
    result while its committed registration remains executable."""

    from ai_workflow_engine import InMemoryWaitCoordinator, WaitRegistrationSettlementError

    class AckLossAndAbortFailure(InMemoryWaitCoordinator):
        async def register(self, record, snapshot_json, definition_json):
            await super().register(record, snapshot_json, definition_json)
            raise RuntimeError("registration acknowledgement lost")

        async def abort_registration(self, wait_id, **kwargs):
            raise RuntimeError("abort backend unavailable")

    clock = _clock()
    coordinator = AckLossAndAbortFailure(clock=clock)
    engine, _calls = _exposure_probe_engine(coordinator, clock)

    with pytest.raises(WaitRegistrationSettlementError, match="abort backend unavailable") as err:
        await engine.run("durable_flow", {})
    assert isinstance(err.value.__cause__, RuntimeError)
    assert "acknowledgement lost" in str(err.value.__cause__)
    assert (await coordinator.health()).pending == 1, (
        "unsettled state remains visible, but may never be reported as a clean failed run"
    )


async def test_cancellation_during_ack_loss_cleanup_finishes_the_same_settlement():
    """C2R-1: cancellation arriving while ordinary-error compensation is in flight must
    not cancel that cleanup. The one settlement task finishes, then the exact caller
    cancellation propagates with no hidden pending registration."""

    import asyncio

    from ai_workflow_engine import InMemoryWaitCoordinator

    abort_started = asyncio.Event()
    release_abort = asyncio.Event()

    class AckLossAndBlockingAbort(InMemoryWaitCoordinator):
        async def register(self, record, snapshot_json, definition_json):
            await super().register(record, snapshot_json, definition_json)
            raise RuntimeError("registration acknowledgement lost")

        async def abort_registration(self, wait_id, **kwargs):
            abort_started.set()
            await release_abort.wait()
            return await super().abort_registration(wait_id, **kwargs)

    clock = _clock()
    coordinator = AckLossAndBlockingAbort(clock=clock)
    engine, _calls = _exposure_probe_engine(coordinator, clock)

    run_task = asyncio.create_task(engine.run("durable_flow", {}))
    await asyncio.wait_for(abort_started.wait(), timeout=5)
    run_task.cancel()
    release_abort.set()
    with pytest.raises(asyncio.CancelledError):
        await run_task
    assert (await coordinator.health()).pending == 0
    assert next(iter(coordinator._records.values())).status == "cancelled"


async def test_cancelled_identical_retry_is_loud_and_does_not_revoke_an_exposed_handle():
    """C2R-2: a second identical run may reuse a registration whose handle was already
    returned to another caller. Cancelling that retry owns no registration side effect,
    must not revoke the first caller's continuation, and cannot claim clean settlement."""

    import asyncio

    from ai_workflow_engine import (
        InMemoryWaitCoordinator,
        WaitRegistrationSettlementError,
        WorkflowGoal,
    )

    reuse_started = asyncio.Event()
    hold_reuse = asyncio.Event()

    class BlockingReuseReceipt(InMemoryWaitCoordinator):
        block_reuse = False

        async def register(self, record, snapshot_json, definition_json):
            receipt = await super().register(record, snapshot_json, definition_json)
            if self.block_reuse:
                reuse_started.set()
                await hold_reuse.wait()
            return receipt

    clock = _clock()
    coordinator = BlockingReuseReceipt(clock=clock)
    engine, _calls = _exposure_probe_engine(coordinator, clock)
    goal = WorkflowGoal(
        workflow_type="durable_flow",
        objective="same logical run",
        metadata={"run_id": "exposed-retry-run"},
    )
    first = await engine.run("durable_flow", {}, goal=goal)
    handle = first.wait_handle
    assert handle is not None

    coordinator.block_reuse = True
    retry = asyncio.create_task(engine.run("durable_flow", {}, goal=goal))
    await asyncio.wait_for(reuse_started.wait(), timeout=5)
    retry.cancel()
    hold_reuse.set()
    with pytest.raises(WaitRegistrationSettlementError, match="not_creator") as err:
        await retry
    assert isinstance(err.value.__cause__, asyncio.CancelledError)

    stored = await coordinator.get(handle.wait_id)
    assert stored is not None and stored.status == "pending", (
        "cancelling a duplicate caller must not revoke a handle already exposed elsewhere"
    )
    coordinator.block_reuse = False
    delivered = await engine.deliver_wait_event(
        handle, {"kind": "signal", "event_id": "evt-original-handle", "payload": "yes"}
    )
    assert delivered.kind == "executed" and delivered.run_result.status == "completed"


async def test_cancelled_crash_retry_never_reports_clean_settlement_with_a_hidden_wait():
    """An exact retry cannot know whether the creator exposed its handle before dying.

    If the retry is cancelled before it exposes the reused handle, it must preserve the
    registration for crash recovery AND fail loudly. Re-raising clean cancellation would
    recreate the hidden-continuation defect when the creator died before exposure.
    """

    import asyncio

    from ai_workflow_engine import (
        InMemoryWaitCoordinator,
        WaitRegistrationSettlementError,
        WorkflowGoal,
    )

    class SimulatedProcessDeath(BaseException):
        pass

    class CrashAfterCommit(InMemoryWaitCoordinator):
        async def register(self, record, snapshot_json, definition_json):
            await super().register(record, snapshot_json, definition_json)
            raise SimulatedProcessDeath("creator died before exposing its handle")

    retry_registered = asyncio.Event()
    hold_retry = asyncio.Event()

    class CancelledRetry(InMemoryWaitCoordinator):
        async def register(self, record, snapshot_json, definition_json):
            receipt = await super().register(record, snapshot_json, definition_json)
            retry_registered.set()
            await hold_retry.wait()
            return receipt

    shared = {}
    clock = _clock()
    goal = WorkflowGoal(
        workflow_type="durable_flow",
        objective="crash then cancelled recovery",
        metadata={"run_id": "cancelled-crash-retry-run"},
    )
    creator_engine, _creator_calls = _exposure_probe_engine(
        CrashAfterCommit(clock=clock, shared_state=shared), clock
    )
    with pytest.raises(SimulatedProcessDeath):
        await creator_engine.run("durable_flow", {}, goal=goal)

    retry_coordinator = CancelledRetry(clock=clock, shared_state=shared)
    retry_engine, _retry_calls = _exposure_probe_engine(retry_coordinator, clock)
    retry = asyncio.create_task(retry_engine.run("durable_flow", {}, goal=goal))
    await asyncio.wait_for(retry_registered.wait(), timeout=5)
    retry.cancel()
    hold_retry.set()
    with pytest.raises(WaitRegistrationSettlementError, match="not_creator") as err:
        await retry
    assert isinstance(err.value.__cause__, asyncio.CancelledError)

    record = next(iter(retry_coordinator._records.values()))
    assert record.status == "pending", (
        "a retry cannot revoke a registration whose handle may have been exposed elsewhere"
    )
    assert (await retry_coordinator.health()).pending == 1


async def test_registration_reuse_wins_creator_compensation_race():
    """C2R CAS, reuse-wins order: a creator loses its acknowledgement while an exact
    retry atomically reuses and exposes the registration. Creator compensation must fail
    loudly rather than cancel the retry's valid handle."""

    import asyncio

    from ai_workflow_engine import (
        InMemoryWaitCoordinator,
        WaitRegistrationSettlementError,
        WorkflowGoal,
    )

    creator_committed = asyncio.Event()
    release_creator = asyncio.Event()
    calls = {"register": 0}

    class LostCreatorAck(InMemoryWaitCoordinator):
        async def register(self, record, snapshot_json, definition_json):
            receipt = await super().register(record, snapshot_json, definition_json)
            calls["register"] += 1
            if calls["register"] == 1:
                creator_committed.set()
                await release_creator.wait()
                raise RuntimeError("creator acknowledgement lost")
            return receipt

    clock = _clock()
    shared: dict = {}
    creator_coordinator = LostCreatorAck(clock=clock, shared_state=shared)
    reuser_coordinator = InMemoryWaitCoordinator(clock=clock, shared_state=shared)
    creator_engine, _creator_calls = _exposure_probe_engine(creator_coordinator, clock)
    reuser_engine, _reuser_calls = _exposure_probe_engine(reuser_coordinator, clock)
    goal = WorkflowGoal(
        workflow_type="durable_flow",
        objective="registration race",
        metadata={"run_id": "reuse-wins-run"},
    )

    creator = asyncio.create_task(creator_engine.run("durable_flow", {}, goal=goal))
    await asyncio.wait_for(creator_committed.wait(), timeout=5)
    reuser = await reuser_engine.run("durable_flow", {}, goal=goal)
    assert reuser.wait_handle is not None
    release_creator.set()
    with pytest.raises(WaitRegistrationSettlementError, match="refused_reused"):
        await creator

    handle = reuser.wait_handle
    assert (await creator_coordinator.get(handle.wait_id)).status == "pending"
    delivered = await reuser_engine.deliver_wait_event(
        handle, {"kind": "signal", "event_id": "evt-reuse-won", "payload": "yes"}
    )
    assert delivered.kind == "executed" and delivered.run_result.status == "completed"


async def test_registration_compensation_wins_retry_race():
    """C2R CAS, compensation-wins order: cancellation settles the creator before an
    identical retry reaches registration. The retry receives no handle and cannot revive
    the terminal record."""

    import asyncio

    from ai_workflow_engine import InMemoryWaitCoordinator, WorkflowGoal

    creator_committed = asyncio.Event()
    hold_creator = asyncio.Event()
    compensation_committed = asyncio.Event()
    release_compensation = asyncio.Event()

    class CompensationFirst(InMemoryWaitCoordinator):
        async def register(self, record, snapshot_json, definition_json):
            receipt = await super().register(record, snapshot_json, definition_json)
            creator_committed.set()
            await hold_creator.wait()
            return receipt

        async def abort_registration(self, wait_id, **kwargs):
            outcome = await super().abort_registration(wait_id, **kwargs)
            if outcome.kind == "cancelled":
                compensation_committed.set()
                await release_compensation.wait()
            return outcome

    clock = _clock()
    shared: dict = {}
    creator_coordinator = CompensationFirst(clock=clock, shared_state=shared)
    retry_coordinator = InMemoryWaitCoordinator(clock=clock, shared_state=shared)
    creator_engine, _creator_calls = _exposure_probe_engine(creator_coordinator, clock)
    retry_engine, _retry_calls = _exposure_probe_engine(retry_coordinator, clock)
    goal = WorkflowGoal(
        workflow_type="durable_flow",
        objective="registration race",
        metadata={"run_id": "compensation-wins-run"},
    )

    creator = asyncio.create_task(creator_engine.run("durable_flow", {}, goal=goal))
    await asyncio.wait_for(creator_committed.wait(), timeout=5)
    creator.cancel()
    await asyncio.wait_for(compensation_committed.wait(), timeout=5)

    retry = await retry_engine.run("durable_flow", {}, goal=goal)
    assert retry.status == "failed" and retry.wait_handle is None
    release_compensation.set()
    with pytest.raises(asyncio.CancelledError):
        await creator
    record = next(iter(retry_coordinator._records.values()))
    assert record.status == "cancelled"


async def test_crash_before_handle_retry_reuses_receipt_and_executes_once():
    """C3 truth-table row 5: abrupt process death is not observed cancellation. A second
    process retries the identical machine bytes, receives the stored registration identity,
    and the continuation executes exactly once despite at-least-once delivery."""

    from ai_workflow_engine import InMemoryWaitCoordinator, WorkflowGoal

    class SimulatedProcessDeath(BaseException):
        pass

    class CrashAfterCommit(InMemoryWaitCoordinator):
        async def register(self, record, snapshot_json, definition_json):
            receipt = await super().register(record, snapshot_json, definition_json)
            raise SimulatedProcessDeath("worker disappeared before receipt exposure")

    shared = {}
    clock = _clock()
    first_coordinator = CrashAfterCommit(clock=clock, shared_state=shared)
    first_engine, _first_calls = _exposure_probe_engine(first_coordinator, clock)
    goal = WorkflowGoal(
        workflow_type="durable_flow",
        objective="recover exact registration",
        metadata={"run_id": "crash-retry-run"},
    )
    with pytest.raises(SimulatedProcessDeath):
        await first_engine.run("durable_flow", {}, goal=goal)

    wait_id = next(iter(shared["records"]))
    stored_receipt = await first_coordinator.load_receipt(wait_id)
    second_coordinator = InMemoryWaitCoordinator(clock=clock, shared_state=shared)
    second_engine, calls = _exposure_probe_engine(second_coordinator, clock)
    recovered = await second_engine.run("durable_flow", {}, goal=goal)
    assert recovered.wait_handle.registration_id == stored_receipt.registration_id
    assert len(shared["records"]) == 1

    event = {"kind": "signal", "event_id": "evt-crash-retry", "payload": "yes"}
    completed = await second_engine.deliver_wait_event(recovered.wait_handle, event)
    duplicate = await second_engine.deliver_wait_event(recovered.wait_handle, event)
    assert completed.kind == "executed" and completed.run_result.status == "completed"
    assert duplicate.kind == "duplicate"
    assert calls["finish"] == 1, "the recovered continuation must execute exactly once"


async def test_crash_orphan_is_visible_inert_and_operator_cancellable():
    """C3 truth-table row 6: if the crashed worker is never retried, the registration is
    visible as pending then overdue, never self-executes, rejects reconstructed delivery,
    and remains cancellable by the product operator."""

    from datetime import datetime, timedelta, timezone

    from ai_workflow_engine import InMemoryWaitCoordinator, WorkflowGoal

    class SimulatedProcessDeath(BaseException):
        pass

    class CrashAfterCommit(InMemoryWaitCoordinator):
        async def register(self, record, snapshot_json, definition_json):
            await super().register(record, snapshot_json, definition_json)
            raise SimulatedProcessDeath("worker disappeared before receipt exposure")

    current = {"now": datetime(2036, 1, 1, tzinfo=timezone.utc)}
    clock = lambda: current["now"]  # noqa: E731
    coordinator = CrashAfterCommit(clock=clock)
    engine, calls = _exposure_probe_engine(coordinator, clock)
    goal = WorkflowGoal(
        workflow_type="durable_flow",
        objective="orphan remains inert",
        metadata={"run_id": "crash-orphan-run"},
    )
    with pytest.raises(SimulatedProcessDeath):
        await engine.run("durable_flow", {}, goal=goal)

    wait_id = next(iter(coordinator._records))
    health = await coordinator.health()
    assert health.pending == 1 and health.overdue == 0
    current["now"] += timedelta(seconds=61)
    health = await coordinator.health()
    assert health.pending == 1 and health.overdue == 1
    assert [record.wait_id for record in await coordinator.due(clock())] == [wait_id]

    before = dict(calls)
    rejected = await _attempt_hidden_delivery(engine, wait_id)
    assert rejected.kind != "executed" and calls == before
    cancelled, _observation = await engine.cancel_wait(wait_id, reason="orphan cleanup")
    assert cancelled.status == "cancelled"
    assert (await coordinator.health()).pending == 0


async def test_compensation_wins_atomic_race_with_delivery_claim():
    """C3 truth-table row 9: both operations are alive behind barriers. Compensation
    commits first, so the delivery claimant observes terminal state and cannot execute."""

    import asyncio
    from datetime import timedelta

    from ai_workflow_engine import InMemoryWaitCoordinator

    abort_arrived = asyncio.Event()
    claim_arrived = asyncio.Event()
    allow_abort = asyncio.Event()
    allow_claim = asyncio.Event()

    class OrderedRace(InMemoryWaitCoordinator):
        async def abort_registration(self, wait_id, **kwargs):
            abort_arrived.set()
            await allow_abort.wait()
            return await super().abort_registration(wait_id, **kwargs)

        async def claim_event(self, wait_id, event, **kwargs):
            claim_arrived.set()
            await allow_claim.wait()
            return await super().claim_event(wait_id, event, **kwargs)

    clock = _clock()
    coordinator = OrderedRace(clock=clock)
    now = clock()
    record = WaitRecord(
        record_schema_version="wait-v2",
        wait_id="race-compensation-wins",
        run_id="race-run",
        workflow_id="wf",
        suspended_node="gate",
        policy=DurableWaitPolicy(timeout_s=60),
        definition_digest=_definition_digest(),
        registration_attempt_id="attempt-race-compensation",
        created_at=now,
        deadline_at=now + timedelta(seconds=60),
    )
    receipt = await coordinator.register(record, "{}", _definition_json())
    abort_task = asyncio.create_task(
        coordinator.abort_registration(
            record.wait_id,
            expected_registration_id=receipt.registration_id,
            expected_registration_attempt_id=record.registration_attempt_id,
            expected_definition_digest=record.definition_digest,
            reason="caller cancelled",
        )
    )
    claim_task = asyncio.create_task(
        coordinator.claim_event(
            record.wait_id,
            WaitEvent(kind="signal", event_id="evt-race-compensation"),
            registration_id=receipt.registration_id,
            lease_until=now + timedelta(seconds=30),
        )
    )
    await asyncio.wait_for(
        asyncio.gather(abort_arrived.wait(), claim_arrived.wait()), timeout=5
    )
    allow_abort.set()
    abort = await abort_task
    allow_claim.set()
    claim = await claim_task
    assert abort.kind == "cancelled"
    assert claim.kind == "terminal" and claim.record.status == "cancelled"
    assert record.wait_id not in coordinator._accepted_events


async def test_delivery_claim_wins_atomic_race_with_compensation():
    """C3 truth-table row 10: both operations are alive behind barriers. Delivery claims
    first, so compensation refuses to preempt it and execution truth remains claim-owned."""

    import asyncio
    from datetime import timedelta

    from ai_workflow_engine import InMemoryWaitCoordinator

    abort_arrived = asyncio.Event()
    claim_arrived = asyncio.Event()
    allow_abort = asyncio.Event()
    allow_claim = asyncio.Event()

    class OrderedRace(InMemoryWaitCoordinator):
        async def abort_registration(self, wait_id, **kwargs):
            abort_arrived.set()
            await allow_abort.wait()
            return await super().abort_registration(wait_id, **kwargs)

        async def claim_event(self, wait_id, event, **kwargs):
            claim_arrived.set()
            await allow_claim.wait()
            return await super().claim_event(wait_id, event, **kwargs)

    clock = _clock()
    coordinator = OrderedRace(clock=clock)
    now = clock()
    record = WaitRecord(
        record_schema_version="wait-v2",
        wait_id="race-delivery-wins",
        run_id="race-run",
        workflow_id="wf",
        suspended_node="gate",
        policy=DurableWaitPolicy(timeout_s=60),
        definition_digest=_definition_digest(),
        registration_attempt_id="attempt-race-delivery",
        created_at=now,
        deadline_at=now + timedelta(seconds=60),
    )
    receipt = await coordinator.register(record, "{}", _definition_json())
    abort_task = asyncio.create_task(
        coordinator.abort_registration(
            record.wait_id,
            expected_registration_id=receipt.registration_id,
            expected_registration_attempt_id=record.registration_attempt_id,
            expected_definition_digest=record.definition_digest,
            reason="caller cancelled",
        )
    )
    claim_task = asyncio.create_task(
        coordinator.claim_event(
            record.wait_id,
            WaitEvent(kind="signal", event_id="evt-race-delivery"),
            registration_id=receipt.registration_id,
            lease_until=now + timedelta(seconds=30),
        )
    )
    await asyncio.wait_for(
        asyncio.gather(abort_arrived.wait(), claim_arrived.wait()), timeout=5
    )
    allow_claim.set()
    claim = await claim_task
    allow_abort.set()
    abort = await abort_task
    assert claim.kind == "claimed"
    assert abort.kind == "refused_active_claim"
    completed = await coordinator.complete(
        record.wait_id, claim.claim, resolution_kind="signal"
    )
    assert completed.status == "completed"


async def test_resumed_second_wait_cancellation_compensates_only_that_wait():
    """C3 Scenario 4: delivery of the first wait reaches a second durable suspension.
    Cancellation after the second registration commits must settle that unexposed second
    continuation and fail the first wait rather than claiming successful completion."""

    import asyncio

    from ai_workflow_engine import InMemoryWaitCoordinator

    second_committed = asyncio.Event()
    registrations = []

    class BlockSecondRegistration(InMemoryWaitCoordinator):
        async def register(self, record, snapshot_json, definition_json):
            receipt = await super().register(record, snapshot_json, definition_json)
            registrations.append(record.wait_id)
            if len(registrations) == 2:
                second_committed.set()
                await asyncio.Event().wait()
            return receipt

    clock = _clock()
    coordinator = BlockSecondRegistration(clock=clock)

    from pydantic import BaseModel as _BM
    from ai_workflow_engine import WorkflowEngineBuilder

    class Gate(_BM):
        status: str

    def gate(context, _payload):
        return Gate(
            status="answered" if context.metadata.get("resume_event") is not None else "pending"
        )

    builder = WorkflowEngineBuilder().with_wait_coordinator(coordinator, clock=clock)
    builder.register_capability("first", gate)
    builder.register_capability("second", gate)
    builder.register_capability("finish", lambda _context, _payload: {"done": True})
    builder.register_capability("escalate", lambda _context, _payload: {"escalated": True})
    builder.register_workflow(
        WorkflowBuilder("durable_flow")
        .human("first", wait_policy=DurableWaitPolicy(timeout_s=60), timeout_to="escalate")
        .human("second", wait_policy=DurableWaitPolicy(timeout_s=60), timeout_to="escalate")
        .step("finish")
        .step("escalate")
        .build()
    )
    engine = builder.build()

    first = await engine.run("durable_flow", {})
    first_handle = first.wait_handle
    delivery = asyncio.create_task(
        engine.deliver_wait_event(
            first_handle,
            {"kind": "signal", "event_id": "evt-first", "payload": "approved"},
        )
    )
    await asyncio.wait_for(second_committed.wait(), timeout=5)
    delivery.cancel()
    with pytest.raises(asyncio.CancelledError):
        await delivery

    first_record = await coordinator.get(first_handle.wait_id)
    second_record = await coordinator.get(registrations[1])
    assert first_record.status == "failed"
    assert first_record.failure_kind == "resume_failed"
    assert "cancelled while registering the next durable wait" in (
        first_record.failure_detail or ""
    ), (
        "observed cancellation prevented the nested handle from being exposed, so the "
        "outer delivery must never be reported as successful"
    )
    assert second_record.status == "cancelled"
    hidden = await _attempt_hidden_delivery(engine, second_record.wait_id)
    assert hidden.kind != "executed"
    repeated = await coordinator.claim_event(
        first_handle.wait_id,
        WaitEvent(kind="signal", event_id="evt-first", payload="approved"),
        registration_id=first_handle.registration_id,
        lease_until=clock(),
    )
    assert repeated.kind == "duplicate"
    assert repeated.record.status == "failed", (
        "redelivery may report duplicate identity, but it must preserve terminal failure "
        "rather than imply that the accepted work completed"
    )


async def test_terminal_status_override_settles_unexposed_durable_wait(tmp_path):
    """R2: a product terminal override cannot return a failed envelope while leaving the
    just-registered durable continuation executable and its bundle unfinalized."""

    from ai_workflow_engine import InMemoryWaitCoordinator, open_observation_run_bundle
    from ai_workflow_engine.observation_contract import load_bundle_meta_v4

    coordinator = InMemoryWaitCoordinator(clock=_clock())
    engine = _durable_engine(coordinator)
    bundle = open_observation_run_bundle(tmp_path, "terminal-override-run")

    result = await engine.run(
        "durable_flow",
        {},
        observation_bundle=bundle,
        terminal_status=lambda _envelope: "failed",
    )

    assert result.status == "failed"
    assert result.snapshot is None and result.wait_handle is None
    [stored] = list(coordinator._records.values())
    assert stored.status == "cancelled"
    assert "terminal_status" in (stored.failure_detail or "")
    assert load_bundle_meta_v4(bundle.path).status == "failed"


async def test_raising_terminal_status_settles_unexposed_durable_wait(tmp_path):
    """R2 sibling: a raising hook still closes both lifecycle owners truthfully."""

    from ai_workflow_engine import InMemoryWaitCoordinator, open_observation_run_bundle
    from ai_workflow_engine.observation_contract import load_bundle_meta_v4

    coordinator = InMemoryWaitCoordinator(clock=_clock())
    engine = _durable_engine(coordinator)
    bundle = open_observation_run_bundle(tmp_path, "terminal-hook-raise-run")

    def explode(_envelope):
        raise RuntimeError("terminal hook exploded")

    with pytest.raises(RuntimeError, match="terminal hook exploded"):
        await engine.run(
            "durable_flow",
            {},
            observation_bundle=bundle,
            terminal_status=explode,
        )

    [stored] = list(coordinator._records.values())
    assert stored.status == "cancelled"
    assert load_bundle_meta_v4(bundle.path).status == "failed"


async def test_terminal_status_cannot_revoke_a_concurrently_exposed_retry_handle():
    """R2 race: terminal projection is participant-aware like registration compensation."""

    import asyncio

    from ai_workflow_engine import (
        InMemoryWaitCoordinator,
        WaitRegistrationSettlementError,
        WorkflowGoal,
    )

    creator_committed = asyncio.Event()
    release_creator = asyncio.Event()
    calls = {"register": 0}

    class BlockCreatorAfterCommit(InMemoryWaitCoordinator):
        async def register(self, record, snapshot_json, definition_json):
            receipt = await super().register(record, snapshot_json, definition_json)
            calls["register"] += 1
            if calls["register"] == 1:
                creator_committed.set()
                await release_creator.wait()
            return receipt

    clock = _clock()
    coordinator = BlockCreatorAfterCommit(clock=clock)
    engine, _calls = _exposure_probe_engine(coordinator, clock)
    goal = WorkflowGoal(
        workflow_type="durable_flow",
        objective="terminal projection race",
        metadata={"run_id": "terminal-projection-race"},
    )

    creator = asyncio.create_task(
        engine.run(
            "durable_flow",
            {},
            goal=goal,
            terminal_status=lambda _envelope: "failed",
        )
    )
    await asyncio.wait_for(creator_committed.wait(), timeout=5)
    retry = await engine.run("durable_flow", {}, goal=goal)
    assert retry.wait_handle is not None
    release_creator.set()

    with pytest.raises(WaitRegistrationSettlementError, match="refused_reused"):
        await creator
    stored = await coordinator.get(retry.wait_handle.wait_id)
    assert stored is not None and stored.status == "pending"
    delivered = await engine.deliver_wait_event(
        retry.wait_handle,
        {"kind": "signal", "event_id": "evt-terminal-race", "payload": "yes"},
    )
    assert delivered.kind == "executed"
    assert delivered.run_result.status == "completed"


async def test_terminal_status_cleanup_survives_caller_cancellation():
    """R2 cancellation: cleanup is shielded, bounded, and preserves caller cancellation."""

    import asyncio

    from ai_workflow_engine import InMemoryWaitCoordinator

    settlement_started = asyncio.Event()
    release_settlement = asyncio.Event()

    class BlockingSettlement(InMemoryWaitCoordinator):
        async def abort_registration(self, wait_id, **kwargs):
            outcome = await super().abort_registration(wait_id, **kwargs)
            settlement_started.set()
            await release_settlement.wait()
            return outcome

    clock = _clock()
    coordinator = BlockingSettlement(clock=clock)
    engine, _calls = _exposure_probe_engine(coordinator, clock)
    running = asyncio.create_task(
        engine.run(
            "durable_flow",
            {},
            terminal_status=lambda _envelope: "failed",
        )
    )
    await asyncio.wait_for(settlement_started.wait(), timeout=5)
    running.cancel("cancel terminal projection")
    release_settlement.set()

    with pytest.raises(asyncio.CancelledError) as cancelled:
        await running
    assert cancelled.value.args == ("cancel terminal projection",)
    [stored] = list(coordinator._records.values())
    assert stored.status == "cancelled"


async def test_snapshot_wait_identity_is_checked_before_coordinator_registration(monkeypatch):
    """R4: deterministic identity disagreement is a pre-commit error, never a live hidden
    registration folded into a clean failed result."""

    from ai_workflow_engine import InMemoryWaitCoordinator

    class CountingCoordinator(InMemoryWaitCoordinator):
        def __init__(self, **kwargs):
            super().__init__(**kwargs)
            self.register_calls = 0

        async def register(self, record, snapshot_json, definition_json):
            self.register_calls += 1
            return await super().register(record, snapshot_json, definition_json)

    coordinator = CountingCoordinator(clock=_clock())
    engine = _durable_engine(coordinator)
    suspension = engine.executor._suspension
    original = suspension.build_snapshot

    def forged_snapshot(*args, **kwargs):
        return original(*args, **kwargs).model_copy(
            update={"durable_wait_id": "wait-forged-identity"}
        )

    monkeypatch.setattr(suspension, "build_snapshot", forged_snapshot)
    result = await engine.run("durable_flow", {})

    assert result.status == "failed"
    assert "wait identity integrity failure" in (result.error or "")
    assert coordinator.register_calls == 0
    assert coordinator._records == {}


async def test_registration_trace_failure_does_not_hide_committed_wait():
    """R4: after registration commits, an auxiliary trace sink cannot turn a valid pending
    wait into a failed result with no handle."""

    from ai_workflow_engine import InMemoryWaitCoordinator, WorkflowEngineBuilder

    class FailingRegistrationTrace:
        def record(self, event):
            if event.decision == "wait:registered":
                raise RuntimeError("trace backend unavailable")

    coordinator = InMemoryWaitCoordinator(clock=_clock())
    builder = WorkflowEngineBuilder().with_trace_sink(FailingRegistrationTrace())
    builder.with_wait_coordinator(coordinator, clock=_clock())

    from pydantic import BaseModel as _BM

    class Gate(_BM):
        status: str = "pending"

    builder.register_capability("gate", lambda _context, _payload: Gate())
    builder.register_capability("escalate", lambda _context, _payload: {"escalated": True})
    builder.register_workflow(
        WorkflowBuilder("durable_flow")
        .human("gate", wait_policy=DurableWaitPolicy(timeout_s=60), timeout_to="escalate")
        .step("escalate")
        .build()
    )

    result = await builder.build().run("durable_flow", {})

    assert result.status == "requires_user_input"
    assert result.wait_handle is not None
    stored = await coordinator.get(result.wait_handle.wait_id)
    assert stored is not None and stored.status == "pending"


# ============================== v0.11.6 C1: handle-bound delivery + registration identity


async def test_delivery_requires_the_complete_exposed_handle():
    """C1: the door refuses a bare wait id (TypeError, before any coordinator access);
    a doctored identity field is refused against the stored record; a blank-registration
    forgery dies at full boundary revalidation; the exposed handle works as a model AND
    as its dict dump. Every refusal leaves the wait byte-untouched."""

    engine, coordinator = _delivery_engine()
    first = await engine.run("durable_flow", {})
    handle = first.wait_handle
    assert handle.registration_id and not handle.registration_id.endswith(handle.wait_id), (
        "the exposed registration id must be opaque, never derived from the wait id"
    )

    with pytest.raises(TypeError, match="bare wait id"):
        await engine.deliver_wait_event(
            handle.wait_id, {"kind": "signal", "event_id": "evt-1", "payload": "x"}
        )
    doctored = handle.model_copy(update={"suspended_node": "other_gate"})
    with pytest.raises(ValueError, match="does not match the registered wait"):
        await engine.deliver_wait_event(
            doctored, {"kind": "signal", "event_id": "evt-1", "payload": "x"}
        )
    blank = handle.model_copy(update={"registration_id": "   "})
    with pytest.raises(ValidationError):
        await engine.deliver_wait_event(
            blank, {"kind": "signal", "event_id": "evt-1", "payload": "x"}
        )
    stored = await coordinator.get(handle.wait_id)
    assert stored.status == "pending" and stored.resume_attempts == 0, (
        "every refused delivery must leave the wait untouched"
    )

    outcome = await engine.deliver_wait_event(
        _json.loads(handle.model_dump_json()),
        {"kind": "signal", "event_id": "evt-ok", "payload": "yes"},
    )
    assert outcome.kind == "executed" and outcome.run_result.status == "completed"


async def test_forged_typed_wait_event_is_revalidated_before_claim():
    """C3: an already-constructed WaitEvent is not trusted. A model_copy forgery with a
    blank deduplication key and a hidden extra field must fail at the delivery boundary
    while every coordinator map remains byte-for-byte equivalent."""

    import copy

    engine, coordinator = _delivery_engine()
    first = await engine.run("durable_flow", {})
    before = copy.deepcopy(coordinator._state)
    forged = WaitEvent(kind="signal", event_id="evt-valid", payload="yes").model_copy(
        update={"event_id": "   ", "hidden_control": "smuggled"}
    )

    with pytest.raises(ValidationError):
        await engine.deliver_wait_event(first.wait_handle, forged)

    assert coordinator._state == before


async def test_claim_validation_failure_mutates_no_coordinator_map():
    """C3 validate-before-mutate: an invalid lease makes WaitClaim construction fail.
    Records, accepted-event identity, leases, and claims must all remain exactly as they
    were before the attempted transaction."""

    import copy

    from ai_workflow_engine import InMemoryWaitCoordinator

    shared = {}
    engine, coordinator = _delivery_engine(shared)
    assert isinstance(coordinator, InMemoryWaitCoordinator)
    first = await engine.run("durable_flow", {})
    before = copy.deepcopy(shared)

    with pytest.raises(ValidationError):
        await coordinator.claim_event(
            first.wait_handle.wait_id,
            WaitEvent(kind="signal", event_id="evt-invalid-lease", payload="yes"),
            registration_id=first.wait_handle.registration_id,
            lease_until="not-an-aware-datetime",
        )

    assert shared == before


async def test_new_incarnation_after_store_replacement_rejects_the_retired_handle():
    """C1 (the ABA hole this iteration closes): deterministic wait ids mean a replacement
    backing store can accept the SAME wait id as a NEW registration incarnation. The new
    receipt must mint a DIFFERENT opaque registration id, and the retired incarnation's
    handle must be refused BEFORE any claim mutation — while the new handle claims fine."""

    from datetime import timedelta

    from ai_workflow_engine import InMemoryWaitCoordinator
    from ai_workflow_engine.wait_runtime import DurableWaitRuntime
    from ai_workflow_engine.waits import WaitEvent

    clock = _clock()
    runtime_a = DurableWaitRuntime(InMemoryWaitCoordinator(clock=clock), clock=clock)
    retired = (await runtime_a.register_suspension(_registration_request())).handle

    coordinator_b = InMemoryWaitCoordinator(clock=clock)
    runtime_b = DurableWaitRuntime(coordinator_b, clock=clock)
    fresh = (await runtime_b.register_suspension(_registration_request())).handle

    assert fresh.wait_id == retired.wait_id, "same deterministic suspension identity"
    assert fresh.registration_id != retired.registration_id, (
        "a newly accepted incarnation must mint a different opaque registration id"
    )

    with pytest.raises(ValueError, match="registration identity mismatch"):
        await coordinator_b.claim_event(
            retired.wait_id,
            WaitEvent(kind="signal", event_id="evt-stale", payload="x"),
            registration_id=retired.registration_id,
            lease_until=clock() + timedelta(seconds=300),
        )
    untouched = await coordinator_b.get(fresh.wait_id)
    assert untouched.status == "pending" and untouched.resume_attempts == 0, (
        "the retired handle's refusal must not mutate the new incarnation"
    )

    claimed = await coordinator_b.claim_event(
        fresh.wait_id,
        WaitEvent(kind="signal", event_id="evt-new", payload="y"),
        registration_id=fresh.registration_id,
        lease_until=clock() + timedelta(seconds=300),
    )
    assert claimed.kind == "claimed", "the exposed incarnation's handle claims normally"


async def test_reference_registration_ids_are_opaque_and_factory_injectable():
    """C1: default reference ids are opaque (never the derivable reg-{wait_id} shape) and
    distinct across independent stores; the injectable factory gives deterministic ids to
    conformance tests; a blank factory output is refused loudly at registration."""

    from ai_workflow_engine import InMemoryWaitCoordinator
    from ai_workflow_engine.testing.wait_contract import (
        _record as _kit_record,
        _snapshot_json as _kit_snapshot,
    )

    clock = _clock()
    now = clock()
    record = _kit_record(now, wait_id="w-opaque")
    snapshot, definition = _kit_snapshot(), _definition_json()

    first = await InMemoryWaitCoordinator(clock=clock).register(record, snapshot, definition)
    second = await InMemoryWaitCoordinator(clock=clock).register(record, snapshot, definition)
    assert first.registration_id != f"reg-{record.wait_id}", (
        "the reference must never mint the derivable reg-{wait_id} identity"
    )
    assert first.registration_id != second.registration_id, (
        "independent stores accepting the same record are distinct incarnations"
    )

    ids = iter(["reg-A", "reg-B"])
    seeded = InMemoryWaitCoordinator(clock=clock, registration_id_factory=lambda: next(ids))
    minted = await seeded.register(record, snapshot, definition)
    assert minted.registration_id == "reg-A", "the injected factory owns id minting"
    replay = await seeded.register(record, snapshot, definition)
    assert replay.registration_id == "reg-A", "idempotent retry NEVER consumes the factory"

    blank_factory = InMemoryWaitCoordinator(clock=clock, registration_id_factory=lambda: "  ")
    with pytest.raises(ValueError, match="blank registration id"):
        await blank_factory.register(record, snapshot, definition)
    with pytest.raises(ValueError, match="factory must be a callable"):
        InMemoryWaitCoordinator(clock=clock, registration_id_factory="not-callable")


# ================== v0.11.6 C2: compensation and cancellation containment ==================


async def test_settlement_timeout_is_loud_and_chained_when_cleanup_hangs():
    """C2: abort_registration hangs → the shielded settlement window (fixed 2.0s floor,
    independent of any run window) expires → WaitRegistrationSettlementError chained from
    the ORIGINAL CancelledError. The run is NOT reported cleanly cancelled and the still-
    live registration stays visible (truth, not translation)."""

    import asyncio

    from ai_workflow_engine import InMemoryWaitCoordinator, WaitRegistrationSettlementError

    committed = asyncio.Event()
    hold = asyncio.Event()

    class HangingAbort(InMemoryWaitCoordinator):
        async def register(self, record, snapshot_json, definition_json):
            receipt = await super().register(record, snapshot_json, definition_json)
            committed.set()
            await hold.wait()
            return receipt

        async def abort_registration(self, wait_id, **kwargs):
            await asyncio.Event().wait()  # cleanup hangs forever

    clock = _clock()
    coordinator = HangingAbort(clock=clock)
    engine, calls = _exposure_probe_engine(coordinator, clock)
    run_task = asyncio.create_task(engine.run("durable_flow", {}))
    await asyncio.wait_for(committed.wait(), timeout=5)
    settlement_started = asyncio.get_running_loop().time()
    run_task.cancel()
    with pytest.raises(WaitRegistrationSettlementError, match="did not finish within") as err:
        await run_task
    settlement_elapsed = asyncio.get_running_loop().time() - settlement_started
    assert settlement_elapsed >= 1.5, (
        "registration settlement must retain its fixed nonzero 2.0s opportunity even after "
        f"the run is cancelled; observed only {settlement_elapsed:.3f}s"
    )
    assert isinstance(err.value.__cause__, asyncio.CancelledError), (
        "the settlement error must CHAIN from the original cancellation"
    )
    health = await coordinator.health()
    assert health.pending == 1, (
        "an unsettleable registration stays VISIBLE — never silently reported settled"
    )


async def test_settlement_failure_when_cleanup_raises_is_loud_and_chained():
    """C2: abort_registration raising converts to the typed settlement error chained from
    the original cancellation — never a clean CancelledError over live state."""

    import asyncio

    from ai_workflow_engine import InMemoryWaitCoordinator, WaitRegistrationSettlementError

    committed = asyncio.Event()
    hold = asyncio.Event()

    class RaisingAbort(InMemoryWaitCoordinator):
        async def register(self, record, snapshot_json, definition_json):
            receipt = await super().register(record, snapshot_json, definition_json)
            committed.set()
            await hold.wait()
            return receipt

        async def abort_registration(self, wait_id, **kwargs):
            raise RuntimeError("adapter transaction failed mid-abort")

    clock = _clock()
    coordinator = RaisingAbort(clock=clock)
    engine, _calls = _exposure_probe_engine(coordinator, clock)
    run_task = asyncio.create_task(engine.run("durable_flow", {}))
    await asyncio.wait_for(committed.wait(), timeout=5)
    run_task.cancel()
    with pytest.raises(
        WaitRegistrationSettlementError, match="adapter transaction failed"
    ) as err:
        await run_task
    assert isinstance(err.value.__cause__, asyncio.CancelledError)


async def test_repeated_cancellation_never_abandons_settlement():
    """C2: a second caller cancellation DURING settlement must not abandon or duplicate
    the cleanup — the shield keeps it alive inside the same fixed budget, the original
    CancelledError is re-raised, and the registration is settled exactly once."""

    import asyncio

    from ai_workflow_engine import InMemoryWaitCoordinator

    committed = asyncio.Event()
    hold = asyncio.Event()
    aborts = {"n": 0}

    class SlowAbort(InMemoryWaitCoordinator):
        async def register(self, record, snapshot_json, definition_json):
            receipt = await super().register(record, snapshot_json, definition_json)
            committed.set()
            await hold.wait()
            return receipt

        async def abort_registration(self, wait_id, **kwargs):
            aborts["n"] += 1
            await asyncio.sleep(0.3)
            return await super().abort_registration(wait_id, **kwargs)

    clock = _clock()
    coordinator = SlowAbort(clock=clock)
    engine, calls = _exposure_probe_engine(coordinator, clock)
    run_task = asyncio.create_task(engine.run("durable_flow", {}))
    await asyncio.wait_for(committed.wait(), timeout=5)
    run_task.cancel()
    await asyncio.sleep(0.1)
    run_task.cancel()  # repeated cancellation mid-settlement
    with pytest.raises(asyncio.CancelledError):
        await run_task
    assert aborts["n"] == 1, "settlement runs exactly once — never abandoned or duplicated"
    health = await coordinator.health()
    assert health.pending == 0 and health.claimed == 0
    before = dict(calls)
    outcome = await _attempt_hidden_delivery(
        engine, DurableWaitRuntimeIdProbe.last_wait_id(coordinator)
    )
    assert outcome.kind != "executed" and calls == before


class DurableWaitRuntimeIdProbe:
    """Test-local: recover the single registered wait id from a reference store."""

    @staticmethod
    def last_wait_id(coordinator):
        return next(iter(coordinator._records))


async def test_receipt_loss_makes_settlement_loud_not_a_clean_failure():
    """C2: acknowledgement loss PLUS receipt loss — compensation cannot prove settlement,
    so the caller gets the typed settlement error, never a clean folded 'failed' result
    hiding an executable registration."""

    from ai_workflow_engine import InMemoryWaitCoordinator, WaitRegistrationSettlementError

    class AckAndReceiptLoss(InMemoryWaitCoordinator):
        async def register(self, record, snapshot_json, definition_json):
            await super().register(record, snapshot_json, definition_json)
            async with self._lock:
                self._receipts.pop(record.wait_id, None)
            raise RuntimeError("registration acknowledgement lost")

    clock = _clock()
    coordinator = AckAndReceiptLoss(clock=clock)
    engine, _calls = _exposure_probe_engine(coordinator, clock)
    with pytest.raises(WaitRegistrationSettlementError, match="no stored receipt"):
        await engine.run("durable_flow", {})


async def test_delivery_won_registration_is_loud_settlement_not_clean_cancel():
    """C2 (truth-table row 10, canned): when compensation finds the registration already
    completed (delivery won), execution truth is preserved and the cancelling caller gets
    the loud settlement error — NEVER a clean cancellation over executed work."""

    import asyncio

    from ai_workflow_engine import (
        InMemoryWaitCoordinator,
        WaitRegistrationSettlementError,
    )
    from ai_workflow_engine.waits import WaitRegistrationAbortOutcome

    committed = asyncio.Event()
    hold = asyncio.Event()

    class DeliveryWon(InMemoryWaitCoordinator):
        async def register(self, record, snapshot_json, definition_json):
            receipt = await super().register(record, snapshot_json, definition_json)
            committed.set()
            await hold.wait()
            return receipt

        async def abort_registration(self, wait_id, **kwargs):
            async with self._lock:
                record = self._records[wait_id]
                done = record.model_copy(
                    update={
                        "status": "completed",
                        "version": record.version + 1,
                        "resolution_kind": "signal",
                    }
                )
                self._records[wait_id] = done
            return WaitRegistrationAbortOutcome(
                kind="already_terminal", record=done.model_copy(deep=True)
            )

    clock = _clock()
    coordinator = DeliveryWon(clock=clock)
    engine, _calls = _exposure_probe_engine(coordinator, clock)
    run_task = asyncio.create_task(engine.run("durable_flow", {}))
    await asyncio.wait_for(committed.wait(), timeout=5)
    run_task.cancel()
    with pytest.raises(WaitRegistrationSettlementError, match="completed") as err:
        await run_task
    assert isinstance(err.value.__cause__, asyncio.CancelledError)


async def test_foreign_registration_under_same_id_is_not_ours_to_settle():
    """C2 (changed-retry truth preserved): when a DIFFERENT registration occupies the
    deterministic wait id, the failure folds normally and compensation touches NOTHING —
    never cancel a machine this attempt did not commit."""

    from ai_workflow_engine import InMemoryWaitCoordinator, WorkflowGoal
    from ai_workflow_engine.wait_runtime import DurableWaitRuntime
    from ai_workflow_engine.waits import WaitRecord

    from datetime import timedelta

    clock = _clock()
    coordinator = InMemoryWaitCoordinator(clock=clock)
    engine, calls = _exposure_probe_engine(coordinator, clock)
    definition = engine.workflows["durable_flow"]
    now = clock()
    wait_id = DurableWaitRuntime.wait_id_for("foreign-run", "gate", 0)
    foreign = WaitRecord(
        record_schema_version="wait-v2",
        wait_id=wait_id,
        run_id="foreign-run",
        workflow_id="durable_flow",
        suspended_node="gate",
        policy=DurableWaitPolicy(timeout_s=60),
        definition_digest=definition.definition_digest(),
        registration_attempt_id="attempt-foreign",
        created_at=now,
        deadline_at=now + timedelta(seconds=60),
    )
    await coordinator.register(foreign, '{"foreign": "snapshot"}', definition.model_dump_json())

    goal = WorkflowGoal(
        workflow_type="durable_flow", objective="clash", metadata={"run_id": "foreign-run"}
    )
    result = await engine.run("durable_flow", {}, goal=goal)
    assert result.status == "failed" and result.wait_handle is None
    assert "DIFFERENT" in (result.error or "")
    stored = await coordinator.get(wait_id)
    assert stored is not None and stored.status == "pending", (
        "a registration this attempt did not commit is NEVER touched by compensation"
    )
    assert await coordinator.load_snapshot(wait_id) == '{"foreign": "snapshot"}'


# ======================================================================================
# S1 — reference-backed pause/delivery/results (agreed plan 58b7efa7 + fc53b39c + 0c90d0c3)
# ======================================================================================

_S1_BODY = "unselected-" + "x" * 200_000


class _S1Gate(BaseModel):
    status: str
    value: str = ""
    length: int = 0


def _s1_store_engine(store, shared, body=_S1_BODY):
    """big -> shrink -> gate (durable; timeout -> escalate) -> finish. Only the small shrink
    output and the gate answer are ever SELECTED after the wait; big's body is retained history."""
    from ai_workflow_engine import InMemoryWaitCoordinator, WorkflowEngineBuilder

    clock = _clock()
    coordinator = InMemoryWaitCoordinator(clock=clock, shared_state=shared)

    def big(_context, _payload):
        return {"body": body}

    def shrink(_context, payload):
        return {"length": len(payload["body"])}

    def gate(context, payload):
        event = context.metadata.get("resume_event")
        if event is None:
            return _S1Gate(status="pending", length=payload["length"])
        return _S1Gate(status="answered", value=str(event), length=payload["length"])

    def finish(_context, payload):
        return {"answer": payload.value, "length": payload.length}

    builder = WorkflowEngineBuilder().with_wait_coordinator(coordinator, clock=clock).with_checkpoint_store(store)
    for name, fn in (("big", big), ("shrink", shrink), ("gate", gate)):
        builder.register_capability(name, fn)
    # Declared typed boundary: finish receives the gate answer as _S1Gate on any engine version.
    builder.register_capability("finish", finish, input_model=_S1Gate)
    builder.register_capability("escalate", lambda _context, _payload: {"escalated": True})
    # Canonical normal-successor shape (test_timeout_route_is_rendered_in_the_machine_diagram):
    # finish is gate's fall-through successor; escalate, already a timeout target when appended,
    # is the timeout-only landing pad and gets no fall-through edge.
    definition = (
        WorkflowBuilder("s1_durable").step("big").step("shrink")
        .human("gate", wait_policy=DurableWaitPolicy(timeout_s=60), timeout_to="escalate")
        .step("finish").step("escalate").build()
    )
    gate_routes = {(t.target, t.policy) for t in definition.outgoing("gate")}
    assert gate_routes == {("finish", "always"), ("escalate", "on_timeout")}, gate_routes
    builder.register_workflow(definition)
    return builder.build(), coordinator


def _s1_digest(value):
    import hashlib

    return hashlib.sha256(_json.dumps(value, separators=(",", ":"), allow_nan=False).encode()).hexdigest()


async def test_s1_durable_registration_wire_is_compact_with_a_value_store(tmp_path):
    from ai_workflow_engine import JsonlCheckpointStore

    engine, coordinator = _s1_store_engine(JsonlCheckpointStore(tmp_path / "progress.jsonl"), {})
    first = await engine.run("s1_durable", {"seed": 1})
    assert first.status == "requires_user_input"

    wire = await coordinator.load_snapshot(first.wait_handle.wait_id)
    assert _S1_BODY[:1000] not in wire  # retained bodies stay in the value store
    assert len(wire) < 20_000, len(wire)  # metadata-sized, not body-sized


async def test_s1_cold_delivery_never_decodes_an_unselected_body(tmp_path, monkeypatch):
    from ai_workflow_engine import JsonlCheckpointStore

    shared = {}
    engine, _coordinator = _s1_store_engine(JsonlCheckpointStore(tmp_path / "progress.jsonl"), shared)
    first = await engine.run("s1_durable", {"seed": 1})
    handle = first.wait_handle

    loads = []
    original = JsonlCheckpointStore.load_value

    def counting(self, workflow_id, digest):
        loads.append(digest)
        return original(self, workflow_id, digest)

    monkeypatch.setattr(JsonlCheckpointStore, "load_value", counting)
    cold, _ = _s1_store_engine(JsonlCheckpointStore(tmp_path / "progress.jsonl"), shared)
    outcome = await cold.deliver_wait_event(
        handle, WaitEvent(kind="signal", event_id="s1-cold", payload="approved"))

    assert outcome.kind == "executed", outcome
    big = _s1_digest({"body": _S1_BODY})
    assert big not in loads  # cold delivery itself: unselected history stays encoded
    assert outcome.run_result.read_output() == {"answer": "approved", "length": len(_S1_BODY)}
    assert big not in loads  # ...and the selected output read decodes only what it reads
    assert loads  # the selected inputs were genuinely resolved through the store


async def test_s1_bind_result_accepts_only_the_exact_committed_result(tmp_path):
    from ai_workflow_engine import JsonlCheckpointStore

    shared = {}
    store_path = tmp_path / "progress.jsonl"
    engine, _coordinator = _s1_store_engine(JsonlCheckpointStore(store_path), shared)
    first = await engine.run("s1_durable", {"seed": 1})
    outcome = await engine.deliver_wait_event(
        first.wait_handle, WaitEvent(kind="signal", event_id="s1-bind", payload="approved"))
    committed = outcome.run_result.model_dump(mode="json")

    cold, _ = _s1_store_engine(JsonlCheckpointStore(store_path), shared)
    bound = await cold.bind_result(committed)
    assert bound.read("finish") == {"answer": "approved", "length": len(_S1_BODY)}
    assert bound.read("big") == {"body": _S1_BODY}  # history is still selectable on demand

    rows = committed["node_results"]
    big_ref = next(row["output_ref"] for row in rows if row["node_id"] == "big")
    substituted = _json.loads(_json.dumps(committed))
    for row in substituted["node_results"]:
        if row["node_id"] == "finish":
            row["output_ref"] = big_ref  # a VALID ref of the same run, wrong association
    with pytest.raises(ValueError, match="(?i)committed|binding|association"):
        await cold.bind_result(substituted)

    forged = _json.loads(_json.dumps(committed))
    forged["status"] = "failed"
    with pytest.raises(ValueError, match="(?i)committed|binding|association"):
        await cold.bind_result(forged)


async def test_s1_bind_result_pins_a_pause_to_its_registration(tmp_path):
    """R1: a durable pause rebinds only exactly as registered. Its wait and registration ids
    and record digest are not enough: the whole handle, error, workflow and the run value
    binding must equal what the registration's own records vouch for."""
    import re

    from ai_workflow_engine import JsonlCheckpointStore

    shared = {}
    store_path = tmp_path / "progress.jsonl"
    engine, _coordinator = _s1_store_engine(JsonlCheckpointStore(store_path), shared)
    paused = (await engine.run("s1_durable", {"seed": 1})).model_dump(mode="json")
    # A second legitimate pause in the same store: same bodies, its own run namespace.
    other = (await engine.run("s1_durable", {"seed": 2})).model_dump(mode="json")
    assert paused["status"] == other["status"] == "requires_user_input"
    assert paused["values"]["record"]["kind"] == "wait_registration"
    assert paused["values"]["namespace"] != other["values"]["namespace"]

    cold, _ = _s1_store_engine(JsonlCheckpointStore(store_path), shared)
    bound = await cold.bind_result(paused)  # control: the exact registered pause binds
    assert bound.read("shrink") == {"length": len(_S1_BODY)}
    assert bound.wait_handle == WaitHandle.model_validate(paused["wait_handle"])
    assert bound.values.namespace == paused["values"]["namespace"]
    assert (await cold.bind_result(other)).read("shrink") == {"length": len(_S1_BODY)}

    def handle(**fields):
        return lambda data: data["wait_handle"].update(fields)

    tampers = {
        "error": lambda data: data.update(error="forged failure"),
        "workflow_id": lambda data: data.update(workflow_id="another_workflow"),
        "handle.run_id": handle(run_id=other["wait_handle"]["run_id"]),
        "handle.workflow_id": handle(workflow_id="another_workflow"),
        "handle.suspended_node": handle(suspended_node="big"),
        "handle.deadline_at": handle(deadline_at="2031-01-01T00:00:00Z"),
        "handle.status": handle(status="claimed"),
        "values.namespace": lambda data: data["values"].update(
            namespace=other["values"]["namespace"], incarnation=other["values"]["incarnation"]),
    }
    accepted = []
    for name, edit in tampers.items():
        data = _json.loads(_json.dumps(paused))
        edit(data)  # wait_id, registration_id and the record digest stay intact
        try:
            await cold.bind_result(data)
        except ValueError as exc:
            assert re.search("(?i)committed|binding|association|registration", str(exc)), (name, exc)
        else:
            accepted.append(name)
    assert accepted == [], f"tampered pause fields rebound: {accepted}"


def _s1_event_engine(store, shared, calls, *, durable, echo=True):
    """start -> gate (human; its handler MUTATES the resume event it receives) -> finish.
    ``store`` None is a memory-only run; ``durable`` seals the pause to a wait coordinator;
    ``echo`` False makes the gate only acknowledge, never echoing the answer in its output."""
    from ai_workflow_engine import InMemoryWaitCoordinator, WorkflowEngineBuilder

    def gate(context, _payload):
        calls.append("gate")
        event = context.metadata.get("resume_event")
        if event is None:
            return _S1Gate(status="pending")
        if not echo:
            return _S1Gate(status="answered")
        received = _json.dumps(event, sort_keys=True)
        event["answer"] = "handler-local"  # a handler may freely mutate its private event
        event["items"].append("handler-local")
        return _S1Gate(status="answered", value=received)

    builder = WorkflowEngineBuilder()
    if store is not None:
        builder.with_checkpoint_store(store)
    if durable:
        clock = _clock()
        builder.with_wait_coordinator(InMemoryWaitCoordinator(clock=clock, shared_state=shared), clock=clock)
    builder.register_capability("start", lambda _context, payload: {"seed": payload["seed"]})
    builder.register_capability("gate", gate)
    builder.register_capability("finish", lambda _context, payload: {"answer": payload.value}, input_model=_S1Gate)
    builder.register_capability("escalate", lambda _context, _payload: {"escalated": True})
    workflow = WorkflowBuilder("s1_event").step("start")
    if durable:  # the same canonical shape as _s1_store_engine: escalate is the timeout-only pad
        workflow = (workflow.human("gate", wait_policy=DurableWaitPolicy(timeout_s=60), timeout_to="escalate")
                    .step("finish").step("escalate"))
    else:
        workflow = workflow.human("gate", wait_policy=LocalWaitPolicy()).step("finish")
    builder.register_workflow(workflow.build())
    return builder.build()


@pytest.mark.parametrize("path", ["local", "durable", "unsupported"])
async def test_s1_resume_event_is_published_before_the_handler_and_decoded_privately(tmp_path, path):
    """S1-B1 (R2): a resume event from outside the run is admitted and published through the
    run's value owner before the resumed node runs, and the handler receives a private decode.
    Its mutation reaches neither the caller's object nor the claimed delivery identity, so the
    durable commit succeeds and a cold duplicate returns it with no extra invocation. A local
    event that is not an admissible value is refused before the handler runs."""
    from ai_workflow_engine import JsonlCheckpointStore

    sent = {"answer": "approved", "items": [1, 2]}
    original = _json.loads(_json.dumps(sent))
    expected = {"answer": _json.dumps(original, sort_keys=True)}
    calls = []
    if path in ("local", "unsupported"):
        local = _s1_event_engine(None, {}, calls, durable=False)
        paused = await local.run("s1_event", {"seed": 1})
        assert paused.status == "requires_user_input" and paused.wait_handle is None, paused
        if path == "unsupported":
            for unsupported in (("tuple", "event"), b"raw-bytes", object()):
                with pytest.raises(ValueError, match="not an admitted value"):
                    await local.resume(paused.snapshot, unsupported)
            assert calls == ["gate"]  # only the pause: each refusal came before the handler
            return
        resumed = await local.resume(paused.snapshot, sent)
        assert resumed.status == "completed", resumed
        assert resumed.read_output() == expected  # the handler received the event as sent...
        assert sent == original  # ...and its mutation never reached the caller's object
        return

    shared = {}
    store_path = tmp_path / "progress.jsonl"
    engine = _s1_event_engine(JsonlCheckpointStore(store_path), shared, calls, durable=True)
    first = await engine.run("s1_event", {"seed": 1})
    event = WaitEvent(kind="signal", event_id="s1-event", payload=sent)
    outcome = await engine.deliver_wait_event(first.wait_handle, event)
    assert outcome.kind == "executed" and outcome.run_result.status == "completed", outcome
    assert outcome.run_result.read_output() == expected
    assert sent == original and event.payload == original
    assert calls == ["gate", "gate"]  # the pause, then exactly one resumed execution

    cold = _s1_event_engine(JsonlCheckpointStore(store_path), shared, calls, durable=True)
    duplicate = await cold.deliver_wait_event(
        first.wait_handle, WaitEvent(kind="signal", event_id="s1-event", payload=original))
    assert duplicate.kind == "duplicate", duplicate
    assert duplicate.run_result.read_output() == expected  # the committed result, rebound
    assert calls == ["gate", "gate"]  # the committed duplicate executes nothing


async def test_s1_earlier_results_bind_to_their_own_records_after_later_progress(tmp_path):
    """Amendment 2 point 5: an earlier pause bound after the run moved on binds to its OWN
    record and reads its own values, both for a durable pause (wait registration) and for a
    store-backed local pause (manifest revision); the terminal manifest result binds as the
    control. A memory-only result's JSON has no owner and is refused loudly."""
    from ai_workflow_engine import JsonlCheckpointStore

    shared = {}
    durable_path = tmp_path / "durable.jsonl"
    engine, _coordinator = _s1_store_engine(JsonlCheckpointStore(durable_path), shared)
    first = await engine.run("s1_durable", {"seed": 1})
    paused = first.model_dump(mode="json")
    delivered = await engine.deliver_wait_event(
        first.wait_handle, WaitEvent(kind="signal", event_id="s1-later", payload="approved"))
    assert delivered.kind == "executed" and delivered.run_result.status == "completed", delivered
    cold, _ = _s1_store_engine(JsonlCheckpointStore(durable_path), shared)
    earlier = await cold.bind_result(paused)
    assert earlier.status == "requires_user_input"
    assert earlier.read("gate") == {"status": "pending", "value": "", "length": len(_S1_BODY)}
    assert delivered.run_result.read("gate")["status"] == "answered"  # later progress differs

    calls = []
    local_path = tmp_path / "local.jsonl"
    local = _s1_event_engine(JsonlCheckpointStore(local_path), {}, calls, durable=False)
    start = await local.run("s1_event", {"seed": 1})
    pause = start.model_dump(mode="json")
    answer = {"answer": "go", "items": []}
    expected_final = {"answer": _json.dumps(answer, sort_keys=True)}  # fixed before any handler runs
    final = (await local.resume(start.snapshot, answer)).model_dump(mode="json")
    assert pause["values"]["record"]["kind"] == final["values"]["record"]["kind"] == "manifest"
    assert (pause["status"], final["status"]) == ("requires_user_input", "completed")
    cold_local = _s1_event_engine(JsonlCheckpointStore(local_path), {}, calls, durable=False)
    terminal = await cold_local.bind_result(final)  # control: the terminal revision binds
    assert terminal.read_output() == expected_final
    historical = await cold_local.bind_result(pause)  # its earlier revision, after later progress
    assert historical.status == "requires_user_input"
    assert historical.read("gate") == {"status": "pending", "value": "", "length": 0}
    forged = _json.loads(_json.dumps(pause))
    forged["status"] = "completed"
    with pytest.raises(ValueError, match="(?i)committed|binding|association"):
        await cold_local.bind_result(forged)

    memory = _s1_event_engine(None, {}, calls, durable=False)
    ownerless = (await memory.run("s1_event", {"seed": 1})).model_dump(mode="json")
    assert ownerless["values"]["record"]["kind"] == "memory"
    with pytest.raises(ValueError, match="memory-only"):
        await memory.bind_result(ownerless)


async def test_s1_return_association_binds_its_original_input_and_resume_event(tmp_path):
    """S1-R1 (amendment 2 point 2): a return's association names the run's original input and
    its node inputs, including the admitted resume event, even when the resumed node's output
    does NOT echo the answer. A cold rebind (manifest revision, durable registration, delivery
    commit), a portable local snapshot and a committed duplicate bind exactly those references;
    an earlier return keeps its own membership after a later event and cannot claim it."""
    import hashlib

    from ai_workflow_engine import JsonlCheckpointStore
    from ai_workflow_engine.run_values import ValueRef

    def ref(value):
        encoded = _json.dumps(value, separators=(",", ":"), allow_nan=False).encode()
        return ValueRef(digest=hashlib.sha256(encoded).hexdigest(), size=len(encoded))

    # The input differs from every node output, and the gate only acknowledges: neither
    # accepted input can reach the association through an output that happens to equal it.
    run_input, event = {"seed": 7, "note": "original"}, {"answer": "approved", "detail": [1, 2]}
    input_ref, event_ref = ref(run_input), ref(event)
    acknowledged = {"status": "answered", "value": "", "length": 0}

    def named(result):
        compact = _json.dumps(result.model_dump(mode="json", exclude={"values"}))
        return [input_ref.digest in compact, event_ref.digest in compact]

    calls = []
    local_path = tmp_path / "local.jsonl"
    local = _s1_event_engine(JsonlCheckpointStore(local_path), {}, calls, durable=False, echo=False)
    start = await local.run("s1_event", run_input)
    final = await local.resume(start.snapshot, event)
    assert final.status == "completed" and final.read("gate") == acknowledged, final
    assert named(final) == [True, True]
    cold_local = _s1_event_engine(JsonlCheckpointStore(local_path), {}, calls, durable=False, echo=False)
    bound = await cold_local.bind_result(final.model_dump(mode="json"))
    assert bound._values.resolve(input_ref) == run_input and bound._values.resolve(event_ref) == event
    swapped = final.model_dump(mode="json")
    swapped["input_refs"]["node_events.gate"] = input_ref.model_dump()  # valid ref, wrong slot
    with pytest.raises(ValueError, match="(?i)committed|binding|association"):
        await cold_local.bind_result(swapped)

    memory = _s1_event_engine(None, {}, calls, durable=False, echo=False)
    pause = await memory.run("s1_event", run_input)
    assert named(pause) == [True, False]
    resumed = await _s1_event_engine(None, {}, calls, durable=False, echo=False).resume(
        pause.snapshot.to_json(), event)  # the portable local form, in another engine
    assert resumed.status == "completed" and named(resumed) == [True, True]
    assert resumed._values.resolve(input_ref) == run_input

    shared = {}
    durable_path = tmp_path / "durable.jsonl"
    engine = _s1_event_engine(JsonlCheckpointStore(durable_path), shared, calls, durable=True, echo=False)
    first = await engine.run("s1_event", run_input)
    paused = first.model_dump(mode="json")
    assert named(first) == [True, False]  # the registered pause names its original input
    outcome = await engine.deliver_wait_event(
        first.wait_handle, WaitEvent(kind="signal", event_id="s1-r1", payload=event))
    assert outcome.kind == "executed" and outcome.run_result.status == "completed", outcome
    assert named(outcome.run_result) == [True, True]
    cold = _s1_event_engine(JsonlCheckpointStore(durable_path), shared, calls, durable=True, echo=False)
    delivered = await cold.bind_result(outcome.run_result.model_dump(mode="json"))
    assert delivered._values.resolve(input_ref) == run_input and delivered._values.resolve(event_ref) == event
    duplicate = await cold.deliver_wait_event(
        first.wait_handle, WaitEvent(kind="signal", event_id="s1-r1", payload=event))
    assert duplicate.kind == "duplicate" and duplicate.run_result._values.resolve(event_ref) == event
    earlier = await cold.bind_result(paused)  # the earlier pause, bound after the later event
    assert earlier._values.resolve(input_ref) == run_input
    assert not earlier._values.is_member(event_ref)
    claimed = _json.loads(_json.dumps(paused))
    claimed["input_refs"]["node_events.gate"] = event_ref.model_dump()  # valid, NOT its member
    with pytest.raises(ValueError, match="(?i)committed|binding|association|registration"):
        await cold.bind_result(claimed)
    assert calls == ["gate"] * 6  # three pauses, three resumed executions; the duplicate ran none


# ======================================================================================
# S2: aggregate plan/fanout bodies become per-element references (agreed 210c61a5 +
# 0f98d57e + 897aff78). The committed visit row names its elements; a selection composes
# today's JSON from the SELECTED visit; one element is read without decoding its siblings.
# ======================================================================================


def _s2_body(key):
    return f"{key}:" + "x" * 64 * 1024


def _s2_ref(value):
    import hashlib

    from ai_workflow_engine.run_values import ValueRef

    encoded = _json.dumps(value, separators=(",", ":"), allow_nan=False).encode()
    return ValueRef(digest=hashlib.sha256(encoded).hexdigest(), size=len(encoded))


def _s2_engine(store, *, shared=None, calls=None, rounds=None, mimic=False):
    """seed -> plan (tasks t1, t2) -> units (fanout over seed.items) -> [mimic] -> finish.
    ``rounds`` (durable): seed yields per-round items, then a durable gate pauses and loops."""
    from ai_workflow_engine import InMemoryWaitCoordinator, PlanArtifact, PlanTask, WorkflowEngineBuilder

    calls = calls if calls is not None else []
    state = {"round": 0}

    def seed(_context, _payload):
        state["round"] += 1
        items = rounds[state["round"] - 1] if rounds else ["a", "b", "c"]
        return {"items": items}

    def compile_plan(_context, _payload):
        return PlanArtifact(goal="two bodies", tasks=[
            PlanTask(task_id=task, description=task, capability="work", payload=task) for task in ("t1", "t2")])

    def unit(_context, item):
        calls.append(item)
        return {"unit": item, "body": _s2_body(item)}

    def mimic_index(_context, units):
        # An ORDINARY value whose JSON equals the fanout's committed element-reference index.
        return [_s2_ref(entry).model_dump(mode="json") for entry in units]

    def gate(context, _payload):
        return _S1Gate(status="answered" if context.metadata.get("resume_event") is not None else "pending")

    builder = WorkflowEngineBuilder()
    if store is not None:
        builder.with_checkpoint_store(store)
    for name, handler in (("seed", seed), ("compile", compile_plan), ("unit", unit), ("mimic", mimic_index),
                          ("work", lambda _context, task: {"task": task, "body": _s2_body(task)}),
                          ("after", lambda _context, payload: {"received": payload}),
                          ("finish", lambda _context, units: {"count": len(units), "units": [u["unit"] for u in units]}),
                          ("gate", gate), ("again", lambda _context, _payload: "again"),
                          ("escalate", lambda _context, _payload: {"escalated": True})):
        builder.register_capability(name, handler)
    workflow = (WorkflowBuilder("s2_aggregate").step("seed").plan("plan", capability="compile")
                .fanout("units", capability="unit", items_key="seed.items", max_parallel=2))
    if mimic:
        workflow = workflow.step("mimic").step("after")
    elif rounds:
        clock = _clock()
        builder.with_wait_coordinator(InMemoryWaitCoordinator(clock=clock, shared_state=shared), clock=clock)
        workflow = (workflow.human("gate", wait_policy=DurableWaitPolicy(timeout_s=60), timeout_to="escalate")
                    .branch("again", {"again": "seed", "done": "finish"}, decider="again", bounds={"again": len(rounds)})
                    .step("finish").step("escalate"))
    else:
        workflow = workflow.step("finish")
    builder.register_workflow(workflow.build())
    return builder.build()


async def test_s2_aggregates_hold_element_references_and_read_one_element(tmp_path, monkeypatch):
    """S2: a planner's plan and a fanout's index hold element REFERENCES, not bodies; the
    committed visit row names its elements; selection and whole reads compose today's JSON;
    a progress count decodes no element; read_item decodes exactly one; a cold bind keeps every
    element a member; a substituted element reference in a committed row is refused."""
    from ai_workflow_engine import JsonlCheckpointStore

    path = tmp_path / "progress.jsonl"
    result = await _s2_engine(JsonlCheckpointStore(path)).run("s2_aggregate", {})
    assert result.status == "completed", result
    marker = "x" * 4096
    stored = [_json.dumps(result._values.resolve(result.node(node).output_ref)) for node in ("plan", "units")]
    assert [marker in text for text in stored] == [False, False]  # plan and index hold references only
    assert result.read("finish") == {"count": 3, "units": ["a", "b", "c"]}  # selection composes today's list
    assert result.read("units") == [{"unit": item, "body": _s2_body(item)} for item in "abc"]
    assert result.read("plan")["metadata"]["task_outputs"] == {
        f"plan.{task}": {"task": task, "body": _s2_body(task)} for task in ("t1", "t2")}

    loads = []
    original = JsonlCheckpointStore.load_value

    def counting(self, namespace, digest):
        loads.append(digest)
        return original(self, namespace, digest)

    monkeypatch.setattr(JsonlCheckpointStore, "load_value", counting)
    cold = await _s2_engine(JsonlCheckpointStore(path)).bind_result(result.model_dump(mode="json"))
    loads.clear()
    assert [element.key for element in cold.node("units").aggregate.elements] == ["0", "1", "2"]
    assert len(cold.node("plan").aggregate.elements) == 2 and loads == []  # progress counts: no decode
    assert cold.read_item("units", 1) == {"unit": "b", "body": _s2_body("b")}
    assert cold.read_item("plan", "plan.t2") == {"task": "t2", "body": _s2_body("t2")}
    assert loads == [_s2_ref({"unit": "b", "body": _s2_body("b")}).digest,
                     _s2_ref({"task": "t2", "body": _s2_body("t2")}).digest]  # exactly the two elements

    tampered = result.model_dump(mode="json")
    row = next(row for row in tampered["node_results"] if row["node_id"] == "units")
    row["aggregate"]["elements"][0]["ref"] = row["aggregate"]["elements"][1]["ref"]
    with pytest.raises(ValueError, match="(?i)committed|binding|association"):
        await _s2_engine(JsonlCheckpointStore(path)).bind_result(tampered)


async def test_s2_repeated_fanout_visits_keep_their_own_elements_across_a_cold_pause(tmp_path):
    """S2-B1: every committed visit row keeps its own elements. A fanout visited twice, then
    paused durably: the cold-bound pause reads the LATEST visit's element alone and exports the
    earlier visit from its own elements; the earlier pause, bound later, cannot claim them."""
    from ai_workflow_engine import JsonlCheckpointStore

    shared, path = {}, tmp_path / "progress.jsonl"
    rounds = [["a1", "b1"], ["a2", "b2"]]
    engine = _s2_engine(JsonlCheckpointStore(path), shared=shared, rounds=rounds)
    first = await engine.run("s2_aggregate", {})
    assert first.status == "requires_user_input", first
    second = await engine.deliver_wait_event(
        first.wait_handle, WaitEvent(kind="signal", event_id="s2-round", payload="go"))
    assert second.kind == "executed" and second.run_result.status == "requires_user_input", second

    cold = _s2_engine(JsonlCheckpointStore(path), shared=shared, rounds=rounds)
    paused = await cold.bind_result(second.run_result.model_dump(mode="json"))
    visits = [row for row in paused.node_results if row.node_id == "units"]
    assert [[element.key for element in row.aggregate.elements] for row in visits] == [["0", "1"], ["0", "1"]]
    assert paused.read_item("units", 0) == {"unit": "a2", "body": _s2_body("a2")}  # the latest visit
    exported = [row["output"] for row in paused.export_full()["node_results"] if row["node_id"] == "units"]
    assert exported == [[{"unit": item, "body": _s2_body(item)} for item in visit] for visit in rounds]

    earlier = first.model_dump(mode="json")
    later_element = visits[1].aggregate.elements[0].ref.model_dump(mode="json")
    row = next(row for row in earlier["node_results"] if row["node_id"] == "units")
    row["aggregate"]["elements"][0]["ref"] = later_element  # a valid ref, not ITS member
    with pytest.raises(ValueError, match="(?i)committed|binding|association|registration"):
        await cold.bind_result(earlier)


async def test_s2_ordinary_value_equal_to_an_index_stays_ordinary(tmp_path):
    """S2 (897aff78, interpretation 1): aggregate meaning comes from the SELECTED visit. An
    ordinary step whose JSON equals the fanout's committed index is ordinary data downstream."""
    from ai_workflow_engine import JsonlCheckpointStore

    result = await _s2_engine(JsonlCheckpointStore(tmp_path / "progress.jsonl"), mimic=True).run("s2_aggregate", {})
    assert result.status == "completed", result
    index = [_s2_ref({"unit": item, "body": _s2_body(item)}).model_dump(mode="json") for item in "abc"]
    assert result.node("mimic").output_ref == result.node("units").output_ref  # same content address
    assert result.read("after") == {"received": index}  # ...yet the ordinary value is not composed
    assert result.read("mimic") == index


def _s2_units():
    return [{"unit": item, "body": _s2_body(item)} for item in "abc"]


def _s2_index():
    """The JSON of the fanout's committed element-reference index over ``_s2_units()``."""
    return [_s2_ref(entry).model_dump(mode="json") for entry in _s2_units()]


def _s2_branch_engine(store, *, reverse, end, seen):
    """S2-R1: a branch whose ``input_key`` selects an EARLIER node (valid WorkflowNode data; the
    builder's branch shortcut lacks the keyword) passes THAT node's value on.
    forward: seed -> units (aggregate A) -> gate (local wait; ordinary B) -> route(input_key=units)
    reverse: seed -> mimic (ordinary A whose JSON equals the LATER index) -> gate -> units
             (aggregate B) -> route(input_key=mimic)
    The branch routes to ``after`` (which selects the running payload) or ends the run."""
    from ai_workflow_engine import WorkflowEngineBuilder
    from ai_workflow_engine.workflow import WorkflowDefinition

    def gate(context, _payload):
        return _S1Gate(status="answered" if context.metadata.get("resume_event") is not None else "pending")

    def route(_context, payload):
        seen.append(payload)
        return "stop" if end else "go"

    builder = WorkflowEngineBuilder()
    if store is not None:
        builder.with_checkpoint_store(store)
    for name, handler in (("seed", lambda _context, _payload: {"items": ["a", "b", "c"]}),
                          ("unit", lambda _context, item: {"unit": item, "body": _s2_body(item)}),
                          ("mimic", lambda _context, _payload: _s2_index()), ("gate", gate), ("route", route),
                          ("after", lambda _context, payload: {"received": payload})):
        builder.register_capability(name, handler)
    flow = WorkflowBuilder("s2_branch").step("seed")
    if reverse:
        flow = flow.step("mimic").human("gate", wait_policy=LocalWaitPolicy())
    flow = flow.fanout("units", capability="unit", items_key="seed.items", max_parallel=2)
    if not reverse:
        flow = flow.human("gate", wait_policy=LocalWaitPolicy())
    built = flow.branch("route", {"go": "after", "stop": "__end__"}).step("after").build().model_dump()
    built["nodes"] = [{**node, "input_key": "mimic" if reverse else "units"} if node["id"] == "route" else node
                      for node in built["nodes"]]
    builder.register_workflow(WorkflowDefinition.model_validate(built))
    return builder.build()


@pytest.mark.parametrize("end", [False, True], ids=["consumer", "terminal"])
@pytest.mark.parametrize("reverse", [False, True], ids=["aggregate-selected", "ordinary-selected"])
async def test_s2_branch_input_key_passes_its_selected_producer_on(tmp_path, reverse, end):
    """S2-R1: the running payload after a branch is the branch's SELECTED value, so its producer
    is the visit the branch selected (here an EARLIER node through ``input_key``), never the
    latest non-branch visit. The consumer after it, and the run's own output when the branch
    ends the run, compose the selected aggregate (forward) and never compose an ordinary
    selection whose JSON equals a LATER aggregate's index (reverse): after a local resume and a
    cold bind of the compact result, and after a portable snapshot resumed in another engine."""
    from ai_workflow_engine import JsonlCheckpointStore

    expected = _s2_index() if reverse else _s2_units()

    def observed(result):
        assert result.status == "completed", result
        if end:
            return [result.read_output(), result.export_full()["output"]]
        return [result.read("after")["received"], result.export_full()["node_results"][-1]["output"]["received"]]

    seen, path = [], tmp_path / "progress.jsonl"
    local = _s2_branch_engine(JsonlCheckpointStore(path), reverse=reverse, end=end, seen=seen)
    start = await local.run("s2_branch", {})
    assert start.status == "requires_user_input", start
    final = await local.resume(start.snapshot, "go")
    assert observed(final) == [expected, expected]
    cold = _s2_branch_engine(JsonlCheckpointStore(path), reverse=reverse, end=end, seen=seen)
    assert observed(await cold.bind_result(final.model_dump(mode="json"))) == [expected, expected]

    pause = await _s2_branch_engine(None, reverse=reverse, end=end, seen=seen).run("s2_branch", {})
    resumed = await _s2_branch_engine(None, reverse=reverse, end=end, seen=seen).resume(
        pause.snapshot.to_json(), "go")  # the portable local form, in another engine
    assert observed(resumed) == [expected, expected]
    assert seen == [expected, expected]  # control: the decider's own selection was always right


async def test_s2_recursion_fallback_sees_the_full_input_and_its_output_stays_ordinary(tmp_path):
    """S2-R1 control (recursion fallback): the hook runs on the run's FRESH initial state, so it
    sees the full input value (never a reference index), and a payload it returns has no
    producing visit: it stays ordinary, even when its JSON equals an aggregate index published
    before the recursion limit, warm and after a cold bind."""
    from ai_workflow_engine import JsonlCheckpointStore, WorkflowEngineBuilder

    def engine():
        builder = WorkflowEngineBuilder().with_checkpoint_store(JsonlCheckpointStore(tmp_path / "progress.jsonl"))
        for name, handler in (("seed", lambda _context, _payload: {"items": ["a", "b", "c"]}),
                              ("unit", lambda _context, item: {"unit": item, "body": _s2_body(item)}),
                              ("loop", lambda _context, _payload: "again"),
                              ("after", lambda _context, payload: {"received": payload})):
            builder.register_capability(name, handler)
        builder.register_workflow(WorkflowBuilder("s2_fallback").step("seed")
                                  .fanout("units", capability="unit", items_key="seed.items")
                                  .branch("loop", {"again": "seed", "done": "after"}, bounds={"again": 50})
                                  .step("after").build())
        return builder.build()

    views = []

    def fallback(view, _error):
        views.append(view["payload"])
        return {"payload": _s2_index()}

    run_input = {"items": ["x"], "note": "the full input"}
    result = await engine().run("s2_fallback", run_input, recursion_fallback=fallback, recursion_limit=8)
    assert views == [run_input]
    assert result.status == "completed" and result.node_results == [], result
    assert result.output_ref == _s2_ref(_s2_index())  # the same content address as the index
    assert [result.read_output(), result.export_full()["output"]] == [_s2_index(), _s2_index()]
    cold = await engine().bind_result(result.model_dump(mode="json"))
    assert cold.read_output() == _s2_index()


def _s2_child_engine(store, *, child):
    """S2-K1: seed -> units (aggregate) -> check (evaluate accept: pass-through) -> delegate
    (subworkflow) -> after. ``child`` "mimic" returns an ORDINARY value whose JSON equals the
    parent's index; ``child`` "units" returns its own fanout aggregate over its input items."""
    from ai_workflow_engine import WorkflowEngineBuilder

    builder = WorkflowEngineBuilder()
    if store is not None:
        builder.with_checkpoint_store(store)
    for name, handler in (("seed", lambda _context, _payload: {"items": ["a", "b", "c"]}),
                          ("unit", lambda _context, item: {"unit": item, "body": _s2_body(item)}),
                          ("judge", lambda _context, _payload: {"ok": True}),
                          ("copy", lambda _context, units: [_s2_ref(entry).model_dump(mode="json") for entry in units]),
                          ("cunit", lambda _context, entry: {"child": entry["unit"]}),
                          ("after", lambda _context, payload: {"received": payload})):
        builder.register_capability(name, handler)
    if child == "mimic":
        nested = WorkflowBuilder("s2_child").step("copy").build()
    else:
        nested = WorkflowBuilder("s2_child").fanout("cunits", capability="cunit", items_key="__input__").build()
    builder.register_workflow(nested)
    builder.register_workflow(WorkflowBuilder("s2_parent").step("seed")
                              .fanout("units", capability="unit", items_key="seed.items", max_parallel=2)
                              .evaluate("check", evaluator="judge").subworkflow("delegate", workflow=nested)
                              .step("after").build())
    return builder.build()


@pytest.mark.parametrize("child", ["mimic", "units"])
async def test_s2_subworkflow_keeps_its_childs_own_provenance(tmp_path, child):
    """S2-K1: a subworkflow's recorded output carries exactly the CHILD's provenance. An
    ordinary child output whose JSON equals the parent's aggregate index stays ordinary (the
    explicit "no aggregate" decision is never replaced by the parent's pass-through
    inheritance); a child that ends on its own fanout keeps that child's elements. Controls:
    an evaluate pass-through keeps its selected aggregate; a cold bind agrees."""
    from ai_workflow_engine import JsonlCheckpointStore

    path = tmp_path / "progress.jsonl"
    result = await _s2_child_engine(JsonlCheckpointStore(path), child=child).run("s2_parent", {})
    assert result.status == "completed", result
    expected = _s2_index() if child == "mimic" else [{"child": item} for item in "abc"]
    assert result.node("check").aggregate == result.node("units").aggregate  # control
    assert result.read("check") == _s2_units()
    if child == "mimic":
        assert result.node("delegate").output_ref == result.node("units").output_ref  # same address
        assert result.node("delegate").aggregate is None
    else:
        assert [element.key for element in result.node("delegate").aggregate.elements] == ["0", "1", "2"]
    cold = await _s2_child_engine(JsonlCheckpointStore(path), child=child).bind_result(result.model_dump(mode="json"))
    for bound in (result, cold):
        assert [bound.read("delegate"), bound.read("after")] == [expected, {"received": expected}]


# ======================================================================================
# G2 (agreed P1 53af0c6e + A1 8bb8397c): the latest planner visit's compact task-status
# summary, carried on its committed row, read without decoding any task body.
# ======================================================================================


def _g2_engine(store, *, latest="invalid"):
    """seed -> plan -> route(again: seed, bound 1 | done: finish) -> finish. The revisit goes through
    ``seed`` so the planner's input is not a plan and its compiler really runs again.

    Visit 1 executes four tasks: done, partial, failed and a compiler-``skipped`` one. Visit 2
    (the LATEST) is ``latest``: "invalid" proposes new pending/in_progress tasks plus an
    unregistered capability (validation fails; the merged plan carries all six statuses);
    "failed" is a failed planner call; "non_plan" emits no plan; "empty" a valid empty plan."""
    from ai_workflow_engine import CapabilityResult, PlanArtifact, PlanTask, WorkflowEngineBuilder

    visits = {"count": 0}

    def compile_plan(_context, _payload):
        visits["count"] += 1
        if latest == "empty":  # a truly empty committed plan needs no prior visit to merge
            return PlanArtifact(goal="g2", tasks=[])
        if visits["count"] == 1:
            return PlanArtifact(goal="g2", tasks=[
                PlanTask(task_id="t_done", description="d", capability="ok", payload="d"),
                PlanTask(task_id="t_partial", description="p", capability="half", payload="p"),
                PlanTask(task_id="t_failed", description="f", capability="bad", payload="f"),
                PlanTask(task_id="t_skip", description="s", capability="ok", payload="s", status="skipped")])
        if latest == "failed":
            return CapabilityResult(status="failed", error="planner unavailable")
        if latest == "non_plan":
            return {"not": "a plan"}
        return PlanArtifact(goal="g2", tasks=[
            PlanTask(task_id="t_pend", description="n", capability="ok", payload="n"),
            PlanTask(task_id="t_prog", description="i", capability="ok", payload="i", status="in_progress"),
            PlanTask(task_id="t_missing", description="m", capability="missing", payload="m")])

    builder = WorkflowEngineBuilder()
    if store is not None:
        builder.with_checkpoint_store(store)
    for name, handler in (("seed", lambda _context, _payload: {"go": True}), ("compile", compile_plan),
                          ("ok", lambda _context, task: {"task": task, "body": _s2_body(task)}),
                          ("half", lambda _context, task: CapabilityResult(status="partial", output={"task": task}, error="half")),
                          ("bad", lambda _context, _task: CapabilityResult(status="failed", error="bad")),
                          ("route", lambda _context, _payload: "again"),
                          ("finish", lambda _context, payload: payload)):
        builder.register_capability(name, handler)
    builder.register_workflow(WorkflowBuilder("g2").step("seed").plan("plan", capability="compile")
                              .branch("route", {"again": "seed", "done": "finish"}, bounds={"again": 1},
                                      exhausted={"again": "done"})
                              .step("finish").build())
    return builder.build()


def _g2_counts(plan):
    counts = {"total": len(plan["tasks"])}
    for status in ("pending", "in_progress", "done", "partial", "failed", "skipped"):
        counts[status] = sum(task["status"] == status for task in plan["tasks"])
    return counts


def _g2_summary(row):
    return row.plan_summary.model_dump(exclude={"plan_version", "revision"})


async def test_g2_latest_planner_summary_counts_all_six_statuses_without_body_loads(tmp_path, monkeypatch):
    """G2 W1: the LATEST planner visit (validation-failed; its merged plan carries all six
    statuses) and the earlier executed visit each carry their own exact summary; an explicit
    recount of each committed plan agrees. Summary reads load ZERO values, warm and after a
    cold bind; a selected task output loads exactly one; a whole plan read loads its compact
    plan plus its element bodies."""
    from ai_workflow_engine import JsonlCheckpointStore

    path = tmp_path / "progress.jsonl"
    result = await _g2_engine(JsonlCheckpointStore(path)).run("g2", {})
    visits = [row for row in result.node_results if row.node_id == "plan"]
    assert [row.status for row in visits] == ["partial", "failed"], result.node_results
    assert _g2_summary(result.node("plan")) == {"total": 7, "pending": 2, "in_progress": 1, "done": 1,
                                                 "partial": 1, "failed": 1, "skipped": 1}
    assert _g2_summary(visits[0]) == {"total": 4, "pending": 0, "in_progress": 0, "done": 1,
                                      "partial": 1, "failed": 1, "skipped": 1}
    for row in visits:  # control: the committed plan's own statuses, recounted explicitly
        assert _g2_summary(row) == _g2_counts(result._visit_value(row))

    loads = []
    original = JsonlCheckpointStore.load_value

    def counting(self, namespace, digest):
        loads.append(digest)
        return original(self, namespace, digest)

    monkeypatch.setattr(JsonlCheckpointStore, "load_value", counting)
    cold = await _g2_engine(JsonlCheckpointStore(path)).bind_result(result.model_dump(mode="json"))
    loads.clear()
    assert [_g2_summary(row) for row in cold.node_results if row.node_id == "plan"] == [
        _g2_summary(row) for row in visits]
    assert loads == []  # value loads: summary 0
    assert cold.read_item("plan", "plan.t_done") == {"task": "d", "body": _s2_body("d")}
    assert len(loads) == 1  # value loads: one selected task output
    loads.clear()
    cold.read("plan")
    elements = len(cold.node("plan").aggregate.elements)
    assert len(loads) == 1 + elements  # whole read: the compact plan + every element body


@pytest.mark.parametrize("latest", ["failed", "non_plan", "empty"])
async def test_g2_absent_latest_summary_never_falls_back(tmp_path, latest):
    """G2 W2: a latest visit that committed no valid plan carries an explicit None (never the
    earlier visit's counts); an empty valid plan is total 0, not absent (control)."""
    from ai_workflow_engine import JsonlCheckpointStore

    result = await _g2_engine(JsonlCheckpointStore(tmp_path / "progress.jsonl"), latest=latest).run("g2", {})
    latest_row = result.node("plan")
    earlier = [row for row in result.node_results if row.node_id == "plan"][0]
    assert _g2_summary(earlier)["total"] == (0 if latest == "empty" else 4)
    if latest == "empty":
        assert latest_row.plan_summary is not None and _g2_summary(latest_row)["total"] == 0
    else:
        assert latest_row.status == "failed" and latest_row.plan_summary is None
        assert "plan_summary" in latest_row.model_fields_set  # explicit, not a defaulted absence


async def test_g2_summary_tamper_and_corruption_refuse_with_valid_controls(tmp_path):
    """G2 W5: a BALANCED count tamper (total still equals the sum) in a committed compact result
    refuses at the cold bind (association integrity, not just the validator); a broken
    invariant refuses at the model; an older row without the explicit field refuses; valid
    controls bind."""
    from ai_workflow_engine import JsonlCheckpointStore
    from ai_workflow_engine.executor import NodeResult

    path = tmp_path / "progress.jsonl"
    result = await _g2_engine(JsonlCheckpointStore(path)).run("g2", {})
    valid = result.model_dump(mode="json")
    assert (await _g2_engine(JsonlCheckpointStore(path)).bind_result(valid)).node("plan").plan_summary is not None
    tampered = _json.loads(_json.dumps(valid))
    row = next(row for row in reversed(tampered["node_results"]) if row["node_id"] == "plan")
    row["plan_summary"]["pending"] -= 1
    row["plan_summary"]["done"] += 1  # balanced: total == sum still holds
    with pytest.raises(ValueError, match="(?i)committed|binding|association"):
        await _g2_engine(JsonlCheckpointStore(path)).bind_result(tampered)
    broken = _json.loads(_json.dumps(row))
    broken["plan_summary"]["total"] += 1
    with pytest.raises(ValidationError):
        NodeResult.model_validate(broken)
    missing = {key: value for key, value in row.items() if key != "plan_summary"}
    with pytest.raises(ValidationError):
        NodeResult.model_validate(missing)


async def test_g2_summary_survives_a_portable_local_pause_in_another_engine():
    """G2 W4: a planner visit's summary travels in its committed row through a LOCAL wait's
    portable snapshot (``to_json``) resumed in ANOTHER engine, and into the final result."""
    from ai_workflow_engine import PlanArtifact, PlanTask, WorkflowEngineBuilder

    def engine():
        builder = WorkflowEngineBuilder()
        for name, handler in (("compile", lambda _c, _p: PlanArtifact(goal="w4", tasks=[
                                  PlanTask(task_id="one", description="one", capability="ok", payload="one"),
                                  PlanTask(task_id="two", description="two", capability="ok", payload="two", status="skipped")])),
                              ("ok", lambda _c, task: {"task": task}),
                              ("gate", lambda context, _p: _S1Gate(status="answered" if context.metadata.get("resume_event") is not None else "pending")),
                              ("after", lambda _c, payload: {"after": True})):
            builder.register_capability(name, handler)
        builder.register_workflow(WorkflowBuilder("g2_local").plan("plan", capability="compile")
                                  .human("gate", wait_policy=LocalWaitPolicy()).step("after").build())
        return builder.build()

    pause = await engine().run("g2_local", {})
    assert pause.status == "requires_user_input", pause
    summary = pause.node("plan").plan_summary
    assert summary.model_dump(exclude={"plan_version", "revision"}) == {
        "total": 2, "pending": 0, "in_progress": 0, "done": 1, "partial": 0, "failed": 0, "skipped": 1}
    resumed = await engine().resume(pause.snapshot.to_json(), "go")  # the portable form, another engine
    assert resumed.status == "completed", resumed
    assert resumed.node("plan").plan_summary == summary


async def _s2_scale_case(root, element_kib, count, mode):
    """S2 scale fixture in ONE fresh process (agreed 0f98d57e A2 + §4, R3 phase method).

    seed -> units (ungated fanout over small ids, max_parallel=2, each item a distinct
    ``element_kib`` body) -> mark (input_key=seed) -> gate (durable) -> done (input_key=seed).
    No node selects the fanout list, so nothing composes it. ``execute`` runs the warm
    publication + gather phase up to the durable pause; a FRESH ``readback`` process runs the
    cold phases."""
    import time
    from collections import Counter
    from pathlib import Path

    from ai_workflow_engine import FileWaitCoordinator, JsonlCheckpointStore, WorkflowEngineBuilder
    from ai_workflow_engine.engine.checkpoints import _ImmutableValues

    def build():
        coordinator = FileWaitCoordinator(root, clock=_clock())
        builder = WorkflowEngineBuilder().with_wait_coordinator(coordinator, clock=_clock())
        builder.with_checkpoint_store(coordinator.checkpoint_store(JsonlCheckpointStore(root / "progress.jsonl")))
        builder.register_capability("seed", lambda _c, _p: {"items": [f"u{i:03}" for i in range(count)]})
        builder.register_capability("unit", lambda _c, item: {"unit": item, "body": item * (element_kib * 256)})
        builder.register_capability("gate", lambda c, _p: _S1Gate(
            status="answered" if c.metadata.get("resume_event") is not None else "pending"))
        builder.register_capability("done", lambda _c, payload: {"done": len(payload["items"])})
        builder.register_capability("mark", lambda _c, payload: {"items": len(payload["items"])})
        builder.register_capability("escalate", lambda _c, _p: {"escalated": True})
        builder.register_workflow(
            WorkflowBuilder("s2_scale").step("seed")
            .fanout("units", capability="unit", items_key="seed.items", max_parallel=2)
            .step("mark", input_key="seed")
            .human("gate", wait_policy=DurableWaitPolicy(timeout_s=60), timeout_to="escalate")
            .step("done", input_key="seed").step("escalate").build())
        return builder.build()

    report, operations, decoded_sizes = {}, Counter(), []
    get = _ImmutableValues.get

    def observed_get(owner, namespace, digest):
        operations["decoded_reads"] += 1
        decoded_sizes.append(owner._path(namespace, digest).stat().st_size)
        return get(owner, namespace, digest)

    def vmhwm():
        for line in Path("/proc/self/status").read_text().splitlines():
            if line.startswith("VmHWM:"):
                return int(line.split()[1]) * 1024
        raise AssertionError("VmHWM unavailable")

    class phase:
        def __init__(self, name):
            self.name = name

        def __enter__(self):
            self.wall, self.hwm, self.decoded = time.monotonic(), vmhwm(), len(decoded_sizes)

        def __exit__(self, *_exc):
            report[self.name] = {"wall_s": time.monotonic() - self.wall, "vmhwm_growth": vmhwm() - self.hwm,
                                 "decoded_sizes": decoded_sizes[self.decoded:]}

    patch = pytest.MonkeyPatch()
    patch.setattr(_ImmutableValues, "get", observed_get)
    try:
        engine = build()
        if mode == "execute":
            with phase("warm-publication-gather"):
                first = await engine.run("s2_scale", {})
            assert first.status == "requires_user_input", first
            (root / "handle.json").write_text(first.wait_handle.model_dump_json())
            report["active_selected_input_bytes"] = len(_json.dumps({"items": [f"u{i:03}" for i in range(count)]}))
            report["configured_concurrency"] = 2
        else:
            handle = WaitHandle.model_validate_json((root / "handle.json").read_text())
            event = WaitEvent(kind="signal", event_id="s2-scale", payload="go")
            with phase("cold-continue"):
                done = await engine.deliver_wait_event(handle, event)
            assert done.kind == "executed" and done.run_result.status == "completed", done
            with phase("cold-duplicate"):
                duplicate = await build().deliver_wait_event(handle, event)
            assert duplicate.kind == "duplicate", duplicate
            with phase("cold-progress-count"):
                report["elements"] = len(duplicate.run_result.node("units").aggregate.elements)
            with phase("cold-one-element"):
                one = duplicate.run_result.read_item("units", count - 1)
            assert one["unit"] == f"u{count - 1:03}"
            with phase("explicit-whole-read"):  # reported, never judged: decodes every element
                report["whole_read_len"] = len(duplicate.run_result.read("units"))
    finally:
        patch.undo()
    return report


def test_s2_scale_elements_do_not_accumulate_warm_or_decode_cold(tmp_path, request):
    """S2 scale proof (agreed 210c61a5 + 0f98d57e A2 + 897aff78; R3 phase method), fresh
    processes on the agreed grid: element 64 KiB vs 4 MiB x N 8 vs 32, max_parallel=2.

    Judged: (warm, S2-B2) completed bodies do not accumulate with N: at 4 MiB the warm
    publication+gather VmHWM growth between N=32 and N=8 stays below a quarter of the 24 extra
    bodies; (cold) continue and duplicate decode no element, a progress count decodes zero
    elements, a one-element read decodes exactly one, and cold-continue VmHWM growth does not
    scale with element size. Reported separately: the selected input, the configured
    concurrency, the 64 KiB rows and the explicit whole read (decodes all, by design)."""
    import shutil
    import subprocess
    import sys
    import tempfile
    from pathlib import Path

    selected = any("test_s2_scale_elements_do_not_accumulate_warm_or_decode_cold" in str(arg)
                   for arg in request.config.invocation_params.args)
    if not selected:
        pytest.skip("select the S2 fresh-process scale proof explicitly through ./test.sh")
    script = r'''
import asyncio, importlib.util, json, sys
from pathlib import Path
spec = importlib.util.spec_from_file_location(sys.argv[5], sys.argv[1])
fixture = importlib.util.module_from_spec(spec); sys.modules[spec.name] = fixture; spec.loader.exec_module(fixture)
print("S2SCALE=" + json.dumps(asyncio.run(fixture._s2_scale_case(Path(sys.argv[2]), int(sys.argv[3]), int(sys.argv[4]), sys.argv[6]))))
'''
    repo = Path(__file__).resolve().parents[3]
    evidence = repo / "infra/test-results/durable-continuation-20261016/s2-scale"
    evidence.mkdir(parents=True, exist_ok=True)
    destination = Path(tempfile.mkdtemp(prefix="scale-", dir=evidence))
    reports = {}
    for element_kib in (64, 4096):
        for count in (8, 32):
            key = f"{element_kib}KiB-x{count}"
            root = tmp_path / key
            root.mkdir()
            reports[key] = {}
            for mode in ("execute", "readback"):
                run = subprocess.run([sys.executable, "-c", script, str(Path(__file__).resolve()), str(root),
                                      str(element_kib), str(count), __name__, mode],
                                     capture_output=True, text=True, timeout=480)
                (destination / f"{key}-{mode}.log").write_text(run.stdout + run.stderr)
                assert run.returncode == 0, run.stdout[-4000:] + run.stderr[-8000:]
                reports[key][mode] = _json.loads(next(line[8:] for line in run.stdout.splitlines() if line.startswith("S2SCALE=")))
            shutil.rmtree(root)
    (destination / "comparison.json").write_text(_json.dumps(reports, indent=2))

    mib = 1024 * 1024
    warm = {count: reports[f"4096KiB-x{count}"]["execute"]["warm-publication-gather"]["vmhwm_growth"] for count in (8, 32)}
    assert warm[32] - warm[8] < 0.25 * (32 - 8) * 4 * mib, warm  # completed bodies do not accumulate
    for element_kib in (64, 4096):
        element = element_kib * 1024
        for count in (8, 32):
            cold = reports[f"{element_kib}KiB-x{count}"]["readback"]
            for name in ("cold-continue", "cold-duplicate"):
                assert all(size < element for size in cold[name]["decoded_sizes"]), (element_kib, count, name, cold[name])
            assert cold["cold-progress-count"]["decoded_sizes"] == [] and cold["elements"] == count, cold
            assert [size >= element for size in cold["cold-one-element"]["decoded_sizes"]] == [True], cold
            assert cold["whole_read_len"] == count
    for count in (8, 32):
        small = reports[f"64KiB-x{count}"]["readback"]["cold-continue"]["vmhwm_growth"]
        large = reports[f"4096KiB-x{count}"]["readback"]["cold-continue"]["vmhwm_growth"]
        assert large - small < count * (4096 - 64) * 1024, (count, small, large)  # does not scale with bodies


async def test_s1_two_size_cold_lifecycle_selects_only_what_it_reads(tmp_path, monkeypatch):
    """Agreed S1 proof, deterministic part: the same lifecycle at two retained-body sizes in a
    cold engine (start -> step -> durable pause/save -> cold Continue -> new accepted result
    -> compact result -> bound selected read). Unselected history is never decoded at either
    size and the selected decode count does not depend on retained size; export_full is the
    explicit full-cost read and is lossless."""
    from ai_workflow_engine import JsonlCheckpointStore

    loads_by_size = {}
    for label, body in (("small", "u" * 64 * 1024), ("large", "u" * 1024 * 1024)):
        root = tmp_path / label
        root.mkdir()
        shared = {}
        engine, _ = _s1_store_engine(JsonlCheckpointStore(root / "progress.jsonl"), shared, body=body)
        first = await engine.run("s1_durable", {"seed": 1})
        assert first.status == "requires_user_input"

        loads = []
        original = JsonlCheckpointStore.load_value

        def counting(self, workflow_id, digest, _loads=loads, _original=original):
            _loads.append(digest)
            return _original(self, workflow_id, digest)

        monkeypatch.setattr(JsonlCheckpointStore, "load_value", counting)
        cold, _ = _s1_store_engine(JsonlCheckpointStore(root / "progress.jsonl"), shared, body=body)
        outcome = await cold.deliver_wait_event(
            first.wait_handle, WaitEvent(kind="signal", event_id=f"s1-{label}", payload="approved"))
        assert outcome.kind == "executed", outcome
        big_digest = _s1_digest({"body": body})
        assert big_digest not in loads, f"{label}: cold delivery decoded unselected history"
        delivery_loads = list(loads)
        assert outcome.run_result.read_output() == {"answer": "approved", "length": len(body)}
        assert big_digest not in loads, f"{label}: unselected history was decoded"
        loads_by_size[label] = (len(delivery_loads), len(loads))

        exported = outcome.run_result.export_full()
        assert [row["node_id"] for row in exported["node_results"]] == [
            row.node_id for row in outcome.run_result.node_results]
        big_rows = [row for row in exported["node_results"] if row["node_id"] == "big"]
        assert big_rows and big_rows[-1]["output"] == {"body": body}  # explicit export is lossless
        assert big_digest in loads  # ...and is the one place that pays for the retained body
        monkeypatch.setattr(JsonlCheckpointStore, "load_value", original)

    assert loads_by_size["small"] == loads_by_size["large"], loads_by_size



def _s1_slope_engine(store, count, shared):
    """seed -> fanout of ``count`` items (each output a DISTINCT 4 KiB body) -> durable gate.
    With a value store the fanout is item-GATED and records native per-item acceptance progress;
    an item gate requires a configured CheckpointStore, so the memory-only run fans out ungated."""
    from ai_workflow_engine import InMemoryWaitCoordinator, WorkflowEngineBuilder
    from ai_workflow_engine.models import CapabilitySpec

    clock = _clock()
    builder = WorkflowEngineBuilder().with_wait_coordinator(
        InMemoryWaitCoordinator(clock=clock, shared_state=shared), clock=clock)
    if store is not None:
        builder.with_checkpoint_store(store)

    def gate(context, _payload):
        event = context.metadata.get("resume_event")
        return _S1Gate(status="pending") if event is None else _S1Gate(status="answered", value=str(event))

    handlers = {
        "seed": lambda _c, _p: {"items": [f"item-{index:04d}" for index in range(count)]},
        "work": lambda _c, item: {"item": item, "body": item * 455},  # 4095 B, distinct per item
        "accept": lambda _c, _p: "accept",
        "gate": gate,
        "escalate": lambda _c, _p: {"escalated": True},
    }
    for name, handler in handlers.items():
        builder.register_capability_spec(CapabilitySpec(name=name, kind="deterministic", recovery="safe_retry"), handler)
    builder.register_workflow(
        WorkflowBuilder("s1_slope").step("seed")
        .fanout("units", capability="work", item_gate="accept" if store is not None else None,
                items_key="seed.items", max_parallel=1)
        .human("gate", wait_policy=DurableWaitPolicy(timeout_s=60), timeout_to="escalate")
        .step("escalate").build()
    )
    return builder.build()


async def test_s1_r3_live_metadata_slope_and_memory_only_retention(tmp_path, record_property):
    """Agreed R3 reporting items (amendment 1 fc53b39c), apart from the bound cold-phase proof.

    Live metadata slope: with N accepted fanout items at two values, the durable manifest and the
    registered compact control state grow per accepted item by METADATA (a reference plus its
    acceptance facts), never by the item's body. Memory-only encoded retention: a run with no
    value store holds, by design, exactly one encoding per distinct accepted value in memory;
    durable cold residency holds none and is reported apart."""
    import json as _jsonlib

    from ai_workflow_engine import JsonlCheckpointStore

    item_body = len(("item-0000" * 455).encode())
    measured = {}
    for count in (8, 32):
        shared = {}
        store = JsonlCheckpointStore(tmp_path / f"slope-{count}.jsonl")
        paused = await _s1_slope_engine(store, count, shared).run("s1_slope", {"count": count})
        assert paused.status == "requires_user_input", paused
        run_id = paused.wait_handle.run_id
        manifest = store.latest(run_id)
        accepted = manifest.data["fanout_progress"]["units"]["accepted"]
        assert len(accepted) == count and all(set(row["output_ref"]) == {"digest", "size"} for row in accepted.values())
        from ai_workflow_engine import InMemoryWaitCoordinator

        wire = await InMemoryWaitCoordinator(clock=_clock(), shared_state=shared).load_snapshot(
            paused.wait_handle.wait_id)
        measured[count] = {
            "manifest_bytes": len(_jsonlib.dumps(manifest.model_dump(mode="json")).encode()),
            "control_state_bytes": len(wire.encode()),
        }
    slope = {key: (measured[32][key] - measured[8][key]) / 24 for key in ("manifest_bytes", "control_state_bytes")}
    # Memory-only owner: the same workflow with no value store holds its encodings in memory.
    memory = await _s1_slope_engine(None, 8, {}).run("s1_slope", {"count": 8})
    assert memory.status == "requires_user_input", (memory.status, memory.error)
    owner = memory._values
    assert owner is not None, "a compact result holds its run's value owner (plan draft4 2f)"
    held = {digest: len(encoded) for (namespace, digest), encoded in owner.store._values.items()
            if namespace == owner.namespace}
    report = {"item_body_bytes": item_body, "measured": measured, "per_item_slope": slope,
              "memory_only": {"durable": owner.durable, "distinct_values": len(held),
                              "encoded_bytes_held": sum(held.values())}}
    record_property("s1_r3_slope_and_retention", _jsonlib.dumps(report, sort_keys=True))
    # Per-item acceptance lives in the manifest's fanout progress (a reference plus facts); the
    # registered control state carries node-level references only, so its slope may be zero.
    assert slope["manifest_bytes"] > 0, report
    for key, per_item in slope.items():
        assert 0 <= per_item < item_body, (key, report)  # metadata-sized: never the item body
    assert owner.durable is False
    assert held == {digest: size for digest, size in owner._members.items()}, report  # one encoding each
    assert sum(held.values()) >= 8 * item_body, report  # the memory-only bodies really are held


class _Answer(BaseModel):
    status: str
    value: str = ""


def _ask(context, _payload):
    event = context.metadata.get("resume_event")
    return _Answer(status="pending") if event is None else _Answer(status="answered", value=str(event))


def _mixed_wait_engine(root, clock, *, second="local"):
    from ai_workflow_engine import FileWaitCoordinator, WorkflowEngineBuilder
    from ai_workflow_engine.engine.checkpoints import JsonlCheckpointStore

    coordinator = FileWaitCoordinator(root, clock=clock)
    builder = WorkflowEngineBuilder().with_wait_coordinator(coordinator, clock=clock)
    builder.with_checkpoint_store(coordinator.checkpoint_store(JsonlCheckpointStore(root / "progress.jsonl")))
    for name in ("gate", "ask"):
        builder.register_capability(name, _ask)
    for name in ("finish", "expired"):
        builder.register_capability(name, lambda context, payload: payload, kind="deterministic")
    policy = LocalWaitPolicy() if second == "local" else DurableWaitPolicy(timeout_s=60)
    builder.register_workflow(
        WorkflowBuilder("mixed").wait("gate", wait_policy=DurableWaitPolicy(timeout_s=60), timeout_to="expired")
        .human("ask", wait_policy=policy, **({} if second == "local" else {"timeout_to": "expired"}))
        .step("finish").step("expired").build())
    return builder.build()


async def test_a_local_pause_after_a_finished_durable_wait_can_be_resumed(tmp_path):
    engine = _mixed_wait_engine(tmp_path, _clock())
    first = await engine.run("mixed", {})
    asked = await engine.deliver_wait_event(first.wait_handle, WaitEvent(kind="signal", event_id="go", payload="a"))
    assert asked.run_result.status == "requires_user_input" and asked.run_result.snapshot is not None, asked

    result = await engine.resume(asked.run_result.snapshot, "b")

    assert result.status == "completed" and result.read_output()["value"] == "b", result


async def test_a_product_status_can_close_a_run_paused_on_a_durable_wait(tmp_path):
    engine = _mixed_wait_engine(tmp_path, _clock())

    result = await engine.run("mixed", {}, terminal_status=lambda _result: "partial")

    assert result.status == "partial" and result.wait_handle is None
    assert (await engine.wait_coordinator.health()).pending == 0


@pytest.mark.parametrize("claimed", [False, True])
async def test_progress_without_a_claim_is_refused_while_a_wait_is_open(tmp_path, claimed):
    from datetime import timedelta

    from ai_workflow_engine.engine.checkpoints import NativeProgressError

    engine = _mixed_wait_engine(tmp_path, _clock(), second="durable")
    first = await engine.run("mixed", {})
    second = (await engine.deliver_wait_event(
        first.wait_handle, WaitEvent(kind="signal", event_id="go", payload="a"))).run_result.wait_handle
    if claimed:
        await engine.wait_coordinator.claim_event(
            second.wait_id, WaitEvent(kind="signal", event_id="next", payload="b"),
            registration_id=second.registration_id, lease_until=_clock()() + timedelta(seconds=60))
    head = engine.checkpoint_store.latest(first.wait_handle.run_id)
    foreign = head.model_copy(update={"data": {**head.data, "delivery": {}}})
    with pytest.raises(NativeProgressError, match="requires its native claim"):
        engine.checkpoint_store.save(foreign)


@pytest.mark.parametrize("differs", ["elapsed", "usage"])
async def test_a_crash_between_two_waits_is_repaired_by_redelivery(differs):
    """No checkpoint store: the second wait is registered, then the process dies before the first is closed."""

    from datetime import timedelta

    from ai_workflow_engine import InMemoryWaitCoordinator, WorkflowEngineBuilder
    from ai_workflow_engine.models import RuntimeLimits, WorkflowProfile, WorkflowUsageEvent
    from ai_workflow_engine.usage_events import record_usage_event

    now = [_clock()()]

    class DiesOnce(InMemoryWaitCoordinator):
        died = False

        async def complete(self, *args, **kwargs):
            if not self.died:
                self.died = True
                raise RuntimeError("process died")
            return await super().complete(*args, **kwargs)

    async def ask(context, payload):
        return _ask(context, payload)

    async def work(context, payload):
        if differs == "usage":
            record_usage_event(WorkflowUsageEvent(node="work", operation="chat", total_tokens=1))
        return payload

    coordinator = DiesOnce(clock=lambda: now[0])
    builder = WorkflowEngineBuilder().with_wait_coordinator(coordinator, clock=lambda: now[0])
    if differs == "elapsed":
        builder.with_profile(WorkflowProfile(workflow_type="chained", limits=RuntimeLimits(timeout_s=600)))
    for name in ("first", "second"):
        builder.register_capability(name, ask, kind="deterministic")
    builder.register_capability("work", work, kind="deterministic")
    builder.register_capability("expired", work, kind="deterministic")
    policy = DurableWaitPolicy(timeout_s=6000)
    builder.register_workflow(
        WorkflowBuilder("chained").wait("first", wait_policy=policy, timeout_to="expired").step("work")
        .wait("second", wait_policy=policy, timeout_to="expired").step("expired").build())
    engine = builder.build()
    first = await engine.run("chained", {})
    assert first.status == "requires_user_input", first
    event = WaitEvent(kind="signal", event_id="go", payload="a")
    with pytest.raises(RuntimeError, match="process died"):
        await engine.deliver_wait_event(first.wait_handle, event)
    now[0] += timedelta(seconds=301)

    again = await engine.deliver_wait_event(first.wait_handle, event)

    assert again.kind == "executed" and again.run_result.status == "requires_user_input", again.run_result.error or again
    done = await engine.deliver_wait_event(
        again.run_result.wait_handle, WaitEvent(kind="signal", event_id="next", payload="b"))
    assert done.kind == "executed" and done.run_result.status == "completed", done
    assert (await coordinator.health()).pending == 0


@pytest.mark.parametrize("lease_seconds, executions", [(None, 2), (900, 1)])
async def test_a_long_continuation_is_not_delivered_twice_inside_its_lease(lease_seconds, executions):
    import asyncio
    from datetime import timedelta

    from ai_workflow_engine import InMemoryWaitCoordinator, WorkflowEngineBuilder

    now, runs, working, release = [_clock()()], [], asyncio.Event(), asyncio.Event()

    async def work(context, payload):
        runs.append(1)
        working.set()
        await release.wait()
        return payload

    coordinator = InMemoryWaitCoordinator(clock=lambda: now[0])
    lease = {} if lease_seconds is None else {"lease_seconds": lease_seconds}
    builder = WorkflowEngineBuilder().with_wait_coordinator(coordinator, clock=lambda: now[0], **lease)
    builder.register_capability("gate", _ask)
    builder.register_capability("work", work, kind="deterministic")
    builder.register_capability("expired", lambda context, payload: payload, kind="deterministic")
    builder.register_workflow(
        WorkflowBuilder("long").wait("gate", wait_policy=DurableWaitPolicy(timeout_s=60), timeout_to="expired")
        .step("work").step("expired").build())
    engine = builder.build()
    first = await engine.run("long", {})
    event = WaitEvent(kind="signal", event_id="go", payload="a")
    running = asyncio.create_task(engine.deliver_wait_event(first.wait_handle, event))
    await asyncio.wait_for(working.wait(), 5)
    now[0] += timedelta(seconds=400)

    assert len(await coordinator.stalled(now[0])) == executions - 1
    second = asyncio.create_task(engine.deliver_wait_event(first.wait_handle, event))
    await asyncio.sleep(0.1)
    release.set()
    outcomes = await asyncio.gather(running, second, return_exceptions=True)

    assert len(runs) == executions, outcomes


@pytest.mark.parametrize("lease_seconds", [0, -1, float("inf"), float("nan")])
async def test_a_lease_must_be_a_positive_finite_duration(lease_seconds):
    from ai_workflow_engine import InMemoryWaitCoordinator, WorkflowEngineBuilder

    with pytest.raises(ValueError, match="lease_seconds"):
        WorkflowEngineBuilder().with_wait_coordinator(
            InMemoryWaitCoordinator(clock=_clock()), lease_seconds=lease_seconds)


@pytest.mark.parametrize("lost_at", ["evaluator_after", "target_before"])
async def test_a_retraced_step_still_knows_it_was_sent_back_after_a_crash(tmp_path, lost_at):
    from datetime import timedelta

    from ai_workflow_engine import (
        CapabilityResult, CapabilitySpec, FileWaitCoordinator, Retrace, WorkflowEngineBuilder)
    from ai_workflow_engine.engine.checkpoints import JsonlCheckpointStore

    now, seen, lose = [_clock()()], [], [True]

    class ProcessLost(BaseException):
        pass

    class LosesProcess(JsonlCheckpointStore):
        def save(self, checkpoint):
            super().save(checkpoint)
            data = checkpoint.data
            wanted = ({"node_id": "review", "position": "after"} if lost_at == "evaluator_after"
                      else {"node_id": "draft", "position": "before"})
            if lose[0] and data.get("cursor") == wanted and "review" in data["machine"]["routes"]:
                lose[0] = False
                raise ProcessLost()

    def draft(context, payload):
        seen.append(context.retrace_provenance)
        return {"draft": len(seen)}

    def review(context, payload):
        value = payload.get("output", payload) if isinstance(payload, dict) else payload
        if value["draft"] == 1:
            return CapabilityResult(status="rejected", error="too short")
        return CapabilityResult(status="accepted", output=value)

    def build():
        coordinator = FileWaitCoordinator(tmp_path, clock=lambda: now[0])
        builder = WorkflowEngineBuilder().with_wait_coordinator(coordinator, clock=lambda: now[0])
        builder.with_checkpoint_store(coordinator.checkpoint_store(LosesProcess(tmp_path / "progress.jsonl")))
        for name, handler in {"gate": _ask, "draft": draft, "review": review,
                              "expired": lambda context, payload: payload}.items():
            builder.register_capability_spec(
                CapabilitySpec(name=name, kind="deterministic", recovery="safe_retry"), handler)
        builder.register_workflow(
            WorkflowBuilder("retraced").wait("gate", wait_policy=DurableWaitPolicy(timeout_s=60), timeout_to="expired")
            .step("draft", input_key="gate").evaluate("review", on_reject=Retrace("draft")).step("expired").build())
        return builder.build()

    first = await build().run("retraced", {})
    event = WaitEvent(kind="signal", event_id="go", payload="a")
    with pytest.raises(ProcessLost):
        await build().deliver_wait_event(first.wait_handle, event)
    now[0] += timedelta(seconds=301)

    done = await build().deliver_wait_event(first.wait_handle, event)

    assert done.kind == "executed" and done.run_result.status == "completed", done
    assert seen[0] is None and seen[-1] is not None
    assert (seen[-1].round, seen[-1].evaluator_node, seen[-1].target_node) == (1, "review", "draft")
    assert seen[-1].criticism.observed == "too short"
