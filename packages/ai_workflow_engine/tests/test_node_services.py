"""H1 boundary tests: node handlers run against a fake NodeExecutionServices (no executor)."""

import asyncio

import pytest

pytestmark = pytest.mark.unit

from ai_workflow_engine import WorkflowBuilder
from ai_workflow_engine.models import (
    CapabilityContext,
    CapabilityResult,
    RuntimeLimits,
    RuntimePlan,
    WorkflowGoal,
    WorkflowRunContext,
)
from ai_workflow_engine.nodes import NODE_HANDLERS, build_branch_node, build_step_node
from ai_workflow_engine.node_services import (
    ExecutorNodeServices,
    NodeExecutionServices,
    NodeSchedulingRuntime,
    SelectedInput,
    build_child_context,
)
from ai_workflow_engine._runtime_state import CONTEXT, RUNNING_PAYLOAD
from ai_workflow_engine.workflow import BranchDecision


class _FakeTraceSink:
    def __init__(self):
        self.events = []

    def record(self, event):
        self.events.append(event)


class _FakeRegistry:
    def get(self, name):
        raise KeyError(name)


class _FakeRuntime:
    def __init__(self):
        self.trace_sink = _FakeTraceSink()
        self.registry = _FakeRegistry()
        self.invocations = []

    async def invoke(self, capability, payload, context, attempt=1):
        self.invocations.append((capability, payload))
        return CapabilityResult(status="accepted", output={"echo": payload})


class FakeNodeServices:
    """Minimal in-memory NodeExecutionServices — proves handlers need no executor."""

    def __init__(self):
        self.runtime = _FakeRuntime()
        self.subworkflows = {}
        self.scheduling = None  # not exercised by these nodes
        self.recorded = []

    # S1 surface: a node selects its accepted input (reference + fresh private value) and
    # records the reference; this in-memory fake uses each value as its own reference.
    def select_input(self, state, node, *, definition=None):
        if node.input_key:
            value = state.get("node_outputs", {}).get(node.input_key)
        else:
            value = state.get(RUNNING_PAYLOAD)
        return SelectedInput(ref=value, value=value)

    # S2 surface: this fake holds no planner/fanout aggregates, so every selection is itself.
    def compose_selected(self, state, node, ref, *, definition=None, before=None):
        return ref

    def compose_slot(self, state, slot, ref, *, definition=None, before=None):
        return ref

    def plan_source_row(self, state):
        return None

    def compose_plan_artifact(self, state):
        return state.get("plan_artifact")

    def resolve(self, ref):
        return ref

    def publish(self, node, value, *, slot):
        return value

    def record(self, state, node, result, *, attempts, input_ref=None, output_ref=None,
               branch_label=None, force_status=None, error=None, fallback_reason=None,
               aggregate=None, definition=None, payload_source=None, plan_summary=None):
        self.recorded.append((node.id, force_status or result.status, result.output))
        return {
            RUNNING_PAYLOAD: result.output,
            "node_outputs": {**state.get("node_outputs", {}), node.id: result.output},
            "node_status": {**state.get("node_status", {}), node.id: force_status or result.status},
        }

    async def invoke_bound(self, node, capability, payload, context, state, *, attempt=1, definition=None):
        return await self.runtime.invoke(capability, payload, context, attempt=attempt)

    def context_for_node(self, node, context, state, *, plan=None, definition=None):
        return context

    def sequential_predecessor(self, definition, node_id):
        return None

    def child_context(self, parent, child_def, ref):
        return parent

    async def run_child(self, definition, payload, context):
        raise AssertionError("not used in these tests")


def _context() -> CapabilityContext:
    return CapabilityContext(
        goal=WorkflowGoal(workflow_type="t", objective="test"),
        run_context=WorkflowRunContext(workflow_id="run-1", workflow_type="t"),
    )


def _state(payload):
    return {
        CONTEXT: _context(),
        RUNNING_PAYLOAD: payload,
        "node_outputs": {"__input__": payload},
        "node_status": {},
        "attempts": {},
        "routes": {},
        "branch_decisions": {},
        "transition_counts": {},
    }


def test_step_handler_runs_on_fake_services_without_executor():
    definition = WorkflowBuilder("fake_flow").step("do_work").build()
    node = definition.node("do_work")
    services = FakeNodeServices()

    update = asyncio.run(build_step_node(services, definition, node)(_state({"x": 1})))

    assert services.recorded and services.recorded[0][0] == "do_work"
    assert update["node_outputs"]["do_work"] == {"echo": {"x": 1}}


def test_branch_handler_routes_on_fake_services_without_executor():
    definition = (
        WorkflowBuilder("fake_branch_flow")
        .step("prepare")
        .branch("route", {"go": "left", "stop": "right"})
        .step("left")
        .step("right")
        .build()
    )
    node = definition.node("route")
    services = FakeNodeServices()

    async def decide(capability, payload, context, attempt=1):
        return CapabilityResult(status="accepted", output=BranchDecision(label="go", rationale="test"))

    services.runtime.invoke = decide

    update = asyncio.run(build_branch_node(services, definition, node)(_state({"x": 1})))

    assert update["routes"]["route"] == "go"
    assert update["branch_decisions"]["route"] == "go"


def test_handler_table_covers_all_known_kinds():
    assert set(NODE_HANDLERS) == {
        "step", "branch", "fanout", "evaluate", "subworkflow", "human", "planner",
    }


async def test_concrete_node_services_uses_only_the_typed_child_run_port():
    calls = []

    async def run_child(definition, payload, context):
        calls.append((definition.workflow_id, payload, context.run_context.workflow_id))
        return "child-result"

    services = ExecutorNodeServices(
        runtime=_FakeRuntime(),
        subworkflows={},
        model_profiles={},
        child_run=run_child,
        node_result_factory=lambda **values: values,
        capability_binding_error=ValueError,
    )
    definition = WorkflowBuilder("child").step("work").build()

    result = await services.run_child(definition, {"x": 1}, _context())

    assert result == "child-result"
    assert calls == [("child", {"x": 1}, "run-1")]
    assert isinstance(services.scheduling, NodeSchedulingRuntime)
    assert not hasattr(services, "_executor")


def test_subworkflow_builder_caps_are_projected_into_child_plan_limits():
    child = WorkflowBuilder("bounded_child").step("work").build()
    parent_definition = (
        WorkflowBuilder("planned_parent")
        .subworkflow(
            "delegate",
            workflow=child,
            budget_usd=0.25,
            max_steps=3,
        )
        .build()
    )
    reference = parent_definition.node("delegate").subworkflow
    parent_limits = RuntimeLimits(
        max_steps=40,
        max_retries=2,
        max_estimated_usd=5.0,
    )
    parent = _context().model_copy(
        update={
            "plan": RuntimePlan(workflow_type="planned_parent", limits=parent_limits),
            "limits": parent_limits,
        }
    )

    child_context = build_child_context(parent, child, reference)

    assert child_context.plan is not None
    assert child_context.plan.limits.max_estimated_usd == 0.25
    assert child_context.plan.limits.max_steps == 3
    assert child_context.plan.limits.max_retries == 2
    assert child_context.limits == child_context.plan.limits
    assert parent.plan is not None
    assert parent.plan.limits.max_estimated_usd == 5.0
    assert parent.plan.limits.max_steps == 40


async def test_parallel_items_that_report_usage_from_threads_share_one_journal_safely(tmp_path):
    """A blocking model client runs in a worker thread and records its usage from there."""
    from datetime import datetime, timezone
    import time

    from ai_workflow_engine import FileWaitCoordinator, JsonlCheckpointStore, WorkflowEngineBuilder, WorkflowUsageEvent
    from ai_workflow_engine.usage_events import record_usage_event

    class SlowStore(JsonlCheckpointStore):
        def save(self, checkpoint):
            time.sleep(0.01)  # a real disk; long enough for two threads to meet
            super().save(checkpoint)

    async def model(_context, payload):
        await asyncio.to_thread(record_usage_event, WorkflowUsageEvent(
            provider="fixture", model="m", operation="chat", node="items", event_id=f"usage-{payload}"))
        return {"item": payload}

    store = FileWaitCoordinator(tmp_path, clock=lambda: datetime.now(timezone.utc)).checkpoint_store(SlowStore(tmp_path / "progress.jsonl"))
    engine = (
        WorkflowEngineBuilder()
        .with_checkpoint_store(store)
        .register_capability("list", lambda _c, _p: list(range(8)), kind="deterministic")
        .register_capability("model", model, kind="llm")
        .register_workflow(
            WorkflowBuilder("parallel").step("list")
            .fanout("items", capability="model", items_key="list", max_parallel=8).build()
        )
        .build()
    )

    result = await engine.run("parallel", {}, goal=WorkflowGoal(
        workflow_type="parallel", objective="o", metadata={"run_id": "threads"}))

    assert result.status == "completed", result.error
    saved = store.latest("threads")
    assert len(saved.data["machine"]["usage"]["event_refs"]) == 8


async def test_a_parallel_item_that_raises_stops_the_others():
    from ai_workflow_engine.engine.capabilities import CapabilityCall, gather_capability_calls

    finished = []

    async def invoke(call, index):
        if index == 0:
            await asyncio.sleep(0)
            raise RuntimeError("the journal refused")
        await asyncio.sleep(0.05)
        finished.append(index)

    with pytest.raises(RuntimeError, match="the journal refused"):
        await gather_capability_calls(
            [CapabilityCall(name="c", payload=i) for i in range(4)], max_parallel=2, invoke_call=invoke)
    await asyncio.sleep(0.2)
    assert finished == []
