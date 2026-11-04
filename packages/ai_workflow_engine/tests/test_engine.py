"""Unit tests for shared workflow engine primitives."""

import asyncio
import os
import json
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from langchain_core.messages import HumanMessage, SystemMessage

from ai_workflow_engine.models import (
    AgentRunRequest,
    AgentStepDecision,
    CapabilitySpec,
    ClarificationOption,
    CriticismEnvelope,
    EvaluationDecision,
    EvidenceRef,
    ExternalWriteRequest,
    ExternalWriteResult,
    HumanClarificationRequest,
    RuntimeLimits,
    SafetyPolicy,
    SchedulingPolicy,
    SessionState,
    WorkflowCheckpoint,
    WorkflowArtifact,
    WorkflowDecision,
    WorkflowGoal,
    WorkflowInstrumentSpec,
    WorkflowProfile,
    WorkflowResult,
    WorkflowStepDecision,
    WorkflowUsageEvent,
    WorkflowUsageSummary,
)
from ai_workflow_engine.usage_contract import NotionalPricingResult
from ai_workflow_engine.engine import (
    AgentCapability,
    CapabilityCall,
    CapabilityRegistry,
    CapabilityRuntime,
    ExternalAdapterCapability,
    EvaluationController,
    ExternalProcessCapability,
    ExternalProcessRequest,
    HumanClarificationCapability,
    InMemoryCheckpointStore,
    InMemoryHumanClarificationChannel,
    InMemoryDetailSink,
    InMemoryTraceSink,
    JsonlCheckpointStore,
    JsonlExternalWriteSink,
    JsonlTraceSink,
    RuntimePlanCompiler,
    StructuredLLMNode,
    WorkflowDecisionPlanner,
    WorkflowInstrumentRegistry,
    WorkflowLoopController,
    WorkflowRunner,
    WorkflowScheduler,
    WorkflowSupervisor,
    assert_checkpoint_payload_safe,
    artifact_result,
    capability_context_for_goal,
    cleanup_artifacts,
    gather_capabilities,
)
from ai_workflow_engine.examples import (
    CalendarBuilderInput,
    CalendarTask,
    InventoryPilotInput,
    SiteAuditInput,
    run_toy_calendar_builder,
    run_toy_inventory_pilot,
    run_toy_site_audit_pilot,
    run_toy_summary,
)
from ai_workflow_engine.budget import WorkflowBudgetExceeded
from ai_workflow_engine.pricing import estimate_cost_usd
from ai_workflow_engine.usage import invoke_metered_chat
from ai_workflow_engine.usage_rendering import format_usage_summary

pytestmark = pytest.mark.unit


class FakeGraph:
    def __init__(self):
        self.received_state = None

    def invoke(self, state):
        self.received_state = state
        return {"ok": True, **state}


class AsyncConfigGraph:
    def __init__(self):
        self.received_config = None

    async def ainvoke(self, state, config=None):
        self.received_config = config
        return {"ok": True, **state}


# Task 1.5: the runner detects recursion exhaustion by TYPE (real langgraph error) — a
# locally-faked same-named class would no longer (and must no longer) trigger the fallback.
from langgraph.errors import GraphRecursionError  # noqa: E402


class RecursingGraph:
    async def ainvoke(self, state, config=None):
        raise GraphRecursionError(
            "Recursion limit reached before END. GRAPH_RECURSION_LIMIT"
        )


async def async_handler(goal, payload):
    return {"goal": goal.objective, "payload": payload}


class FakeDecisionPlanner:
    def __init__(self, decision):
        self.decision = decision
        self.calls = []

    async def plan(self, goal, registry, payload):
        self.calls.append((goal, registry, payload))
        return self.decision


class FakeLLM:
    def __init__(self, responses):
        self.responses = list(responses)
        self.messages = []

    def invoke(self, messages):
        self.messages.append(messages)
        return SimpleNamespace(content=self.responses.pop(0))


class FakeUsageLLM:
    def __init__(self):
        self.calls = 0

    def invoke(self, messages):
        self.calls += 1
        return SimpleNamespace(
            content="ok",
            usage_metadata={"input_tokens": 10, "output_tokens": 5, "total_tokens": 15},
            response_metadata={"model_name": "gpt-5.4-mini", "id": "req-unit"},
        )


class UsageGraph:
    def __init__(self, config=None, calls=1):
        self.config = config
        self.calls = calls
        self.llm = FakeUsageLLM()

    def invoke(self, state):
        for _ in range(self.calls):
            invoke_metered_chat(
                self.llm,
                [HumanMessage(content="hello")],
                node="unit_llm",
                model="gpt-5.4-mini",
            )
        return {"ok": True, **state}


class ToySummaryGraph:
    def invoke(self, state):
        words = state["text"].split()
        return {"summary": words[0] if words else "", "word_count": len(words), **state}


def test_engine_package_imports_without_project_prompt_root(tmp_path):
    """The reusable package must not require TGHandyUtils prompt files at import time."""
    package_root = Path(__file__).resolve().parents[1]
    env = dict(os.environ)
    env["PYTHONPATH"] = os.pathsep.join([str(package_root), env.get("PYTHONPATH", "")])

    result = subprocess.run(
        [
            sys.executable,
            "-c",
            "import ai_workflow_engine; "
            "from ai_workflow_engine import CapabilitySpec, ExternalWriteRequest, StructuredLLMNode, WorkflowSupervisor; "
            "print('ok')",
        ],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "ok"


def test_engine_core_contains_no_media_generation_modules():
    """L0 purity guard: media GENERATION lives in ai_workflow_tools.media (vision INPUT stays —
    it is part of the LLM protocol). Re-adding generation modules here is the L0<-L2 inversion
    this guard exists to block."""
    import importlib.util

    for module in ("ai_workflow_engine.image_generation",
                   "ai_workflow_engine.image_models",
                   "ai_workflow_engine.voice_generation"):
        assert importlib.util.find_spec(module) is None, f"{module} must not exist in L0"


def test_package_import_does_not_load_host_repo_modules(tmp_path):
    """Standalone package import must not drag TGHandyUtils product modules into sys.modules."""
    package_root = Path(__file__).resolve().parents[1]
    env = dict(os.environ)
    env["PYTHONPATH"] = os.pathsep.join([str(package_root), env.get("PYTHONPATH", "")])

    script = """
import sys

import ai_workflow_engine
from ai_workflow_engine import WorkflowBuilder, WorkflowEngineBuilder

forbidden_roots = {
    "config",
    "core",
    "database",
    "handlers",
    "platforms",
    "scheduler",
    "services",
    "telegram_handlers",
}
loaded = sorted(
    name for name in sys.modules
    if name in forbidden_roots or name.split(".", 1)[0] in forbidden_roots
)
assert loaded == [], loaded
print("ok")
"""
    result = subprocess.run(
        [sys.executable, "-c", script],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "ok"


def test_engine_package_has_no_app_imports_or_anki_config_names():
    """The reusable package must not depend on TGHandyUtils product modules or config names."""
    package_root = Path(__file__).resolve().parents[1] / "ai_workflow_engine"
    forbidden = [
        "from core",
        "import core",
        "from services",
        "import services",
        "from config",
        "import config",
        "ANKI_",
    ]

    offenders = []
    for path in package_root.rglob("*.py"):
        text = path.read_text()
        for marker in forbidden:
            if marker in text:
                offenders.append(f"{path.relative_to(package_root)} contains {marker}")

    assert offenders == []


def test_engine_package_has_no_shipped_stub_markers():
    """Done engine primitives must not hide unfinished behavior behind stubs."""
    package_root = Path(__file__).resolve().parents[1] / "ai_workflow_engine"
    forbidden_substrings = [
        "NotImplementedError",
        "TODO",
        "FIXME",
        "simplified",
        "for now",
        "placeholder",
    ]

    offenders = []
    for path in package_root.rglob("*.py"):
        text = path.read_text()
        for marker in forbidden_substrings:
            if marker in text:
                offenders.append(f"{path.relative_to(package_root)} contains {marker}")
        for lineno, line in enumerate(text.splitlines(), start=1):
            if line.strip() == "pass":
                offenders.append(f"{path.relative_to(package_root)}:{lineno} contains pass-only body")

    assert offenders == []


def test_engine_public_contract_has_no_product_specific_names():
    """Public engine names must pass the third-project neutrality test."""
    import ai_workflow_engine
    import ai_workflow_engine.models as models

    forbidden_terms = [
        "anki",
        "cloze",
        "telegram",
        "mageqa",
        "browser",
        "gopro",
        "calendar",
        "inventory",
        "chat_id",
        "message_id",
    ]
    public_names = list(ai_workflow_engine.__all__)
    model_field_names: list[str] = []
    for value in vars(models).values():
        fields = getattr(value, "model_fields", None)
        if fields:
            model_field_names.extend(fields)

    offenders = []
    for name in [*public_names, *model_field_names]:
        lowered = name.lower()
        for term in forbidden_terms:
            if term in lowered:
                offenders.append(name)

    assert offenders == []


async def test_workflow_runner_attaches_goal_and_context():
    goal = WorkflowGoal(
        workflow_type="anki_generation",
        objective="Generate cards",
        constraints={"default_count_policy": "prefer_fewer_cards"},
        delivery_target="telegram_anki_package",
        user_id=10,
        metadata={"telegram_chat_id": 20, "telegram_message_id": 30},
    )
    graph = FakeGraph()

    result = await WorkflowRunner().run(graph, {"source": "content"}, goal=goal)

    assert result["workflow_goal"] == goal
    assert graph.received_state["workflow_context"].goal_id == goal.goal_id
    assert graph.received_state["workflow_context"].workflow_type == "anki_generation"
    assert graph.received_state["workflow_context"].delivery_target == "telegram_anki_package"
    assert graph.received_state["workflow_context"].user_id == 10
    assert graph.received_state["workflow_context"].metadata == {
        "telegram_chat_id": 20,
        "telegram_message_id": 30,
    }


async def test_workflow_runner_forwards_optional_graph_config():
    graph = AsyncConfigGraph()
    goal = WorkflowGoal(workflow_type="bounded_graph", objective="run with explicit limits")

    result = await WorkflowRunner().run(
        graph,
        {},
        goal=goal,
        graph_config={"recursion_limit": 12},
    )

    assert result["ok"] is True
    assert graph.received_config == {"recursion_limit": 12}


async def test_workflow_runner_routes_recursion_exhaustion_to_policy_fallback():
    goal = WorkflowGoal(workflow_type="bounded_graph", objective="prove recursion fallback")
    fallback_calls = []

    def fallback(state, exc):
        fallback_calls.append((state, exc))
        return {
            "ok": True,
            "degraded": "recursion_fallback",
            "error_type": exc.__class__.__name__,
        }

    result = await WorkflowRunner().run(
        RecursingGraph(),
        {"source": "content"},
        goal=goal,
        graph_config={"recursion_limit": 2},
        recursion_fallback=fallback,
    )

    assert result["ok"] is True
    assert result["degraded"] == "recursion_fallback"
    assert result["error_type"] == "GraphRecursionError"
    assert result["workflow_context"].workflow_type == "bounded_graph"
    assert result["usage_summary"].total_tokens == 0
    assert len(fallback_calls) == 1
    assert fallback_calls[0][0]["workflow_goal"] == goal


async def test_workflow_supervisor_selects_different_instruments_for_different_goals():
    registry = WorkflowInstrumentRegistry()
    calls: list[str] = []

    registry.register(
        WorkflowInstrumentSpec(name="summarize", kind="workflow"),
        lambda _goal, payload: calls.append("summarize") or {"summary": payload["text"][:7]},
    )
    registry.register(
        WorkflowInstrumentSpec(name="inventory", kind="workflow"),
        lambda _goal, payload: calls.append("inventory") or {"items": payload["items"]},
    )

    class Planner:
        async def plan(self, goal, _registry, _payload):
            if "inventory" in goal.objective:
                return WorkflowDecision(instrument_name="inventory", rationale="inventory goal")
            return WorkflowDecision(instrument_name="summarize", rationale="summary goal")

    supervisor = WorkflowSupervisor(registry, Planner())

    summary = await supervisor.run(
        WorkflowGoal(workflow_type="auto", objective="summarize this text"),
        {"text": "portable runtime"},
    )
    inventory = await supervisor.run(
        WorkflowGoal(workflow_type="auto", objective="inventory this shelf"),
        {"items": ["glue"]},
    )

    assert summary.decision.instrument_name == "summarize"
    assert summary.result == {"summary": "portabl"}
    assert inventory.decision.instrument_name == "inventory"
    assert inventory.result == {"items": ["glue"]}
    assert calls == ["summarize", "inventory"]


async def test_capability_runtime_validates_input_output_and_records_trace():
    from pydantic import BaseModel

    class AddInput(BaseModel):
        a: int
        b: int

    class AddOutput(BaseModel):
        total: int

    def add(_context, payload: AddInput):
        return {"total": payload.a + payload.b}

    registry = CapabilityRegistry()
    registry.register(
        CapabilitySpec(
            name="add_numbers",
            kind="deterministic",
            input_model=AddInput,
            output_model=AddOutput,
        ),
        add,
    )
    trace = InMemoryTraceSink()
    runtime = CapabilityRuntime(registry, trace)
    goal = WorkflowGoal(workflow_type="math", objective="add numbers")

    result = await runtime.invoke(
        "add_numbers",
        {"a": 2, "b": 3},
        capability_context_for_goal(goal),
    )

    assert result.status == "accepted"
    assert result.output == AddOutput(total=5)
    assert [event.decision for event in trace.events] == ["start", "accepted"]


async def test_capability_runtime_records_tool_payload_and_result_details_when_enabled():
    def echo(_context, payload):
        return {"echo": payload["text"]}

    registry = CapabilityRegistry()
    registry.register(CapabilitySpec(name="echo", kind="tool"), echo)
    trace = InMemoryTraceSink()
    details = InMemoryDetailSink()
    runtime = CapabilityRuntime(registry, trace, detail_sink=details, capture_detail_text=True)
    goal = WorkflowGoal(workflow_type="observe_tools", objective="observe tool io")

    result = await runtime.invoke(
        "echo",
        {"text": "SECRET input"},
        capability_context_for_goal(goal),
    )

    assert result.status == "accepted"
    assert result.output == {"echo": "SECRET input"}
    tool_events = [event for event in trace.events if event.phase in {"tool:request", "tool:result"}]
    assert [event.decision for event in tool_events] == ["start", "accepted"]
    assert [detail.kind for detail in details.details] == ["tool_payload", "tool_result"]
    assert tool_events[0].detail_refs == [details.details[0].detail_id]
    assert tool_events[1].detail_refs == [details.details[1].detail_id]
    assert details.details[0].event_id == tool_events[0].event_id
    assert details.details[1].event_id == tool_events[1].event_id
    assert details.details[0].body.kind == "json"
    assert details.details[0].body.value["payload"]["text"] == "SECRET input"
    trace_blob = json.dumps([event.model_dump() for event in tool_events], default=str)
    detail_blob = json.dumps([detail.model_dump(by_alias=True) for detail in details.details], default=str)
    assert "SECRET input" not in trace_blob
    assert "SECRET input" in detail_blob


async def test_capability_runtime_records_tool_error_detail_when_enabled():
    def fail(_context, _payload):
        raise ValueError("tool exploded")

    registry = CapabilityRegistry()
    registry.register(CapabilitySpec(name="unstable", kind="tool"), fail)
    trace = InMemoryTraceSink()
    details = InMemoryDetailSink()
    runtime = CapabilityRuntime(registry, trace, detail_sink=details, capture_detail_text=True)
    goal = WorkflowGoal(workflow_type="observe_tools", objective="observe tool errors")

    result = await runtime.invoke("unstable", {"text": "ok"}, capability_context_for_goal(goal))

    assert result.status == "failed"
    response_event = next(event for event in trace.events if event.phase == "tool:result")
    response_detail = next(detail for detail in details.details if detail.kind == "tool_result")
    assert response_event.severity == "error"
    assert response_event.error == "tool exploded"
    assert response_event.detail_refs == [response_detail.detail_id]
    assert response_detail.body.kind == "json"
    assert response_detail.body.value["error"] == "tool exploded"


async def test_capability_runtime_records_artifact_preview_details_when_enabled():
    artifact = WorkflowArtifact(
        path="/tmp/engine-observation-report.html",
        kind="file",
        source="unit",
        owner_node="producer",
    )

    def produce(_context, _payload):
        return artifact_result({"created": True}, [artifact])

    registry = CapabilityRegistry()
    registry.register(CapabilitySpec(name="producer", kind="tool"), produce)
    trace = InMemoryTraceSink()
    details = InMemoryDetailSink()
    runtime = CapabilityRuntime(registry, trace, detail_sink=details, capture_detail_text=True)
    goal = WorkflowGoal(workflow_type="observe_artifacts", objective="observe artifacts")

    result = await runtime.invoke("producer", {}, capability_context_for_goal(goal))

    assert result.status == "accepted"
    assert result.artifacts == [artifact]
    assert [detail.kind for detail in details.details] == [
        "tool_payload",
        "tool_result",
        "artifact_preview",
    ]
    artifact_event = next(event for event in trace.events if event.phase == "tool:result")
    artifact_detail = details.details[2]
    assert artifact_event.detail_refs == [details.details[1].detail_id, artifact_detail.detail_id]
    assert artifact_detail.event_id == artifact_event.event_id
    assert artifact_detail.body.kind == "json"
    assert artifact_detail.body.value["artifact"]["path"] == "/tmp/engine-observation-report.html"


async def test_jsonl_trace_sink_records_events(tmp_path):
    from pydantic import BaseModel

    class EchoOutput(BaseModel):
        text: str

    registry = CapabilityRegistry()
    registry.register(
        CapabilitySpec(name="echo", kind="deterministic", output_model=EchoOutput),
        lambda _context, payload: {"text": payload["text"]},
    )
    trace_path = tmp_path / "traces" / "run.jsonl"
    runtime = CapabilityRuntime(registry, JsonlTraceSink(trace_path))
    goal = WorkflowGoal(workflow_type="trace", objective="record trace")

    result = await runtime.invoke("echo", {"text": "ok"}, capability_context_for_goal(goal))

    lines = trace_path.read_text().splitlines()
    assert result.status == "accepted"
    assert len(lines) == 2
    assert '"node":"echo"' in lines[0]
    assert '"decision":"accepted"' in lines[1]


async def test_capability_runtime_returns_failed_result_on_validation_error():
    from pydantic import BaseModel

    class AddInput(BaseModel):
        a: int
        b: int

    registry = CapabilityRegistry()
    registry.register(
        CapabilitySpec(name="add_numbers", kind="deterministic", input_model=AddInput),
        lambda _context, payload: payload,
    )
    runtime = CapabilityRuntime(registry, InMemoryTraceSink())
    goal = WorkflowGoal(workflow_type="math", objective="add numbers")

    result = await runtime.invoke(
        "add_numbers",
        {"a": "bad", "b": 3},
        capability_context_for_goal(goal),
    )

    assert result.status == "failed"
    assert "input validation failed" in result.error


def test_runtime_plan_compiler_warns_on_unknown_constraints_and_capabilities():
    registry = CapabilityRegistry()
    registry.register(
        CapabilitySpec(name="known_tool", kind="deterministic"),
        lambda _context, payload: payload,
    )
    profile = WorkflowProfile(
        workflow_type="portable",
        constraints={"known": True, "unexpected": "x"},
        requested_capabilities=["known_tool", "missing_tool"],
    )

    plan = RuntimePlanCompiler(supported_constraint_keys={"known"}).compile(profile, registry)

    assert plan.capability_names == ["known_tool", "missing_tool"]
    assert "Unsupported constraint key: unexpected" in plan.warnings
    assert "Unknown capability requested: missing_tool" in plan.warnings


def test_runtime_plan_compiler_carries_safety_policy():
    profile = WorkflowProfile(
        workflow_type="safe_runtime",
        safety=SafetyPolicy(allowed_side_effects=["local_write"]),
    )

    plan = RuntimePlanCompiler().compile(profile)

    assert plan.safety.allowed_side_effects == ["local_write"]


async def test_gather_capabilities_isolates_partial_failures():
    registry = CapabilityRegistry()
    registry.register(CapabilitySpec(name="ok", kind="deterministic"), lambda _context, payload: payload)

    def fail(_context, _payload):
        raise RuntimeError("boom")

    registry.register(CapabilitySpec(name="fail", kind="deterministic"), fail)
    runtime = CapabilityRuntime(registry, InMemoryTraceSink())
    goal = WorkflowGoal(workflow_type="fanout", objective="run children")

    results = await gather_capabilities(
        runtime,
        [
            CapabilityCall("ok", {"value": 1}),
            CapabilityCall("fail", {"value": 2}),
            CapabilityCall("ok", {"value": 3}),
        ],
        capability_context_for_goal(goal),
        max_parallel=2,
    )

    assert [result.status for result in results] == ["accepted", "failed", "accepted"]
    assert results[1].error == "boom"


async def test_gather_capabilities_records_timeout_as_partial_failure():
    async def slow(_context, payload):
        await asyncio.sleep(0.2)
        return payload

    registry = CapabilityRegistry()
    registry.register(CapabilitySpec(name="ok", kind="deterministic"), lambda _context, payload: payload)
    registry.register(CapabilitySpec(name="slow", kind="tool", timeout_s=0.01), slow)
    trace = InMemoryTraceSink()
    runtime = CapabilityRuntime(registry, trace)
    goal = WorkflowGoal(workflow_type="fanout", objective="run partial fan-out")

    results = await gather_capabilities(
        runtime,
        [
            CapabilityCall("ok", {"value": 1}),
            CapabilityCall("slow", {"value": 2}),
            CapabilityCall("ok", {"value": 3}),
        ],
        capability_context_for_goal(goal),
        max_parallel=3,
    )

    # v0.10: a timed-out gather item is PARTIAL (bounded), carrying the execution-window reason.
    assert [result.status for result in results] == ["accepted", "partial", "accepted"]
    assert "execution window" in results[1].error
    assert results[1].metadata.get("timeout_reason") == "execution_window_exceeded"
    assert any(event.node == "slow" and event.decision == "partial" for event in trace.events)


async def test_capability_runtime_denies_disallowed_side_effect_before_handler_call():
    called = False

    def write_file(_context, payload):
        nonlocal called
        called = True
        return payload

    registry = CapabilityRegistry()
    registry.register(
        CapabilitySpec(name="write_file", kind="tool", side_effects=["local_write"]),
        write_file,
    )
    trace = InMemoryTraceSink()
    runtime = CapabilityRuntime(registry, trace)
    profile = WorkflowProfile(
        workflow_type="safe_runtime",
        safety=SafetyPolicy(allowed_side_effects=["read_only"]),
    )
    plan = RuntimePlanCompiler().compile(profile, registry)
    goal = WorkflowGoal(workflow_type="safe_runtime", objective="try write")

    result = await runtime.invoke("write_file", {"value": 1}, capability_context_for_goal(goal, plan=plan))

    assert result.status == "rejected"
    assert called is False
    assert result.metadata["denied_side_effects"] == ["local_write"]
    assert any(event.node == "write_file" and event.decision == "rejected" for event in trace.events)


async def test_capability_runtime_allows_declared_side_effect_from_plan():
    registry = CapabilityRegistry()
    registry.register(
        CapabilitySpec(name="write_file", kind="tool", side_effects=["local_write"]),
        lambda _context, payload: {"written": payload["value"]},
    )
    runtime = CapabilityRuntime(registry, InMemoryTraceSink())
    profile = WorkflowProfile(
        workflow_type="safe_runtime",
        safety=SafetyPolicy(allowed_side_effects=["local_write"]),
    )
    plan = RuntimePlanCompiler().compile(profile, registry)
    goal = WorkflowGoal(workflow_type="safe_runtime", objective="write")

    result = await runtime.invoke("write_file", {"value": 1}, capability_context_for_goal(goal, plan=plan))

    assert result.status == "accepted"
    assert result.output == {"written": 1}


async def test_workflow_loop_controller_runs_supervisor_style_steps_to_completion():
    from pydantic import BaseModel

    class NumberInput(BaseModel):
        value: int

    class NumberOutput(BaseModel):
        value: int

    class Planner:
        async def plan(self, _context, history, _decisions):
            if not history:
                return WorkflowStepDecision(
                    action="invoke",
                    capability_name="double",
                    payload={"value": 2},
                    rationale="First transform the input.",
                )
            if len(history) == 1:
                return WorkflowStepDecision(
                    action="invoke",
                    capability_name="increment",
                    payload=history[-1].output,
                    rationale="Then adjust the result.",
                )
            return WorkflowStepDecision(action="finish", rationale="Goal satisfied.")

    registry = CapabilityRegistry()
    registry.register(
        CapabilitySpec(name="double", kind="deterministic", input_model=NumberInput, output_model=NumberOutput),
        lambda _context, payload: NumberOutput(value=payload.value * 2),
    )
    registry.register(
        CapabilitySpec(name="increment", kind="deterministic", input_model=NumberOutput, output_model=NumberOutput),
        lambda _context, payload: NumberOutput(value=payload.value + 1),
    )
    trace = InMemoryTraceSink()
    runtime = CapabilityRuntime(registry, trace)
    goal = WorkflowGoal(workflow_type="calculator", objective="double then increment")

    result = await WorkflowLoopController(runtime, Planner(), max_steps=4).run(capability_context_for_goal(goal))

    assert result.status == "completed"
    assert result.output == NumberOutput(value=5)
    assert [decision.capability_name for decision in result.decisions[:2]] == ["double", "increment"]
    assert any(event.node == "workflow_supervisor_loop" and event.decision == "finish" for event in trace.events)


async def test_workflow_loop_controller_fails_closed_on_step_limit():
    class NeverDonePlanner:
        async def plan(self, _context, _history, _decisions):
            return WorkflowStepDecision(action="invoke", capability_name="noop", payload={})

    registry = CapabilityRegistry()
    registry.register(CapabilitySpec(name="noop", kind="deterministic"), lambda _context, payload: payload)
    runtime = CapabilityRuntime(registry, InMemoryTraceSink())
    goal = WorkflowGoal(workflow_type="loop", objective="prove step cap")

    result = await WorkflowLoopController(runtime, NeverDonePlanner(), max_steps=2).run(
        capability_context_for_goal(goal)
    )

    assert result.status == "failed"
    assert result.error == "Workflow step limit exhausted: 2"
    assert len(result.capability_results) == 2


async def test_workflow_loop_controller_writes_reloadable_checkpoints(tmp_path):
    class Planner:
        async def plan(self, _context, history, _decisions):
            if not history:
                return WorkflowStepDecision(action="invoke", capability_name="echo", payload={"value": 1})
            return WorkflowStepDecision(action="finish", payload={"done": True})

    registry = CapabilityRegistry()
    registry.register(CapabilitySpec(name="echo", kind="deterministic"), lambda _context, payload: payload)
    runtime = CapabilityRuntime(registry, InMemoryTraceSink())
    checkpoint_path = tmp_path / "checkpoints" / "run.jsonl"
    store = JsonlCheckpointStore(checkpoint_path)
    goal = WorkflowGoal(workflow_type="checkpointed", objective="save progress")
    context = capability_context_for_goal(goal, workflow_id="wf-checkpoint")

    result = await WorkflowLoopController(runtime, Planner(), max_steps=3, checkpoint_store=store).run(context)

    reloaded = JsonlCheckpointStore(checkpoint_path)
    checkpoints = reloaded.list("wf-checkpoint")
    assert result.status == "completed"
    assert [checkpoint.status for checkpoint in checkpoints] == ["running", "running", "completed"]
    assert reloaded.latest("wf-checkpoint").data["last_output"] == {"done": True}


def test_jsonl_latest_reads_the_relevant_tail_not_retained_history(tmp_path, monkeypatch):
    """R1: fresh/reopened latest lookups must not read the full accepted history."""
    from pathlib import Path

    path = tmp_path / "history.jsonl"
    store = JsonlCheckpointStore(path)
    for index in range(128):
        store.save(WorkflowCheckpoint(
            workflow_id="first", workflow_type="fixture", session_id="first",
            step_index=index, data={"synthetic": "retained value; " * 1024},
        ))
    for run_id, index in [("first", 128), ("second", 0), ("second", 1)]:
        store.save(WorkflowCheckpoint(
            workflow_id=run_id, workflow_type="fixture", session_id=run_id, step_index=index,
        ))
    original_open = Path.open
    reads = []

    class ObservedRead:
        def __init__(self, handle):
            self.handle = handle

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return self.handle.__exit__(*args)

        def __getattr__(self, name):
            return getattr(self.handle, name)

        def read(self, *args):
            value = self.handle.read(*args)
            reads.append(len(value.encode() if isinstance(value, str) else value))
            return value

        def __iter__(self):
            for value in self.handle:
                reads.append(len(value.encode() if isinstance(value, str) else value))
                yield value

    def observed_open(candidate, *args, **kwargs):
        handle = original_open(candidate, *args, **kwargs)
        return ObservedRead(handle) if candidate == path else handle

    monkeypatch.setattr(Path, "open", observed_open)
    assert JsonlCheckpointStore(path).latest("first").step_index == 128
    assert sum(reads) <= 128 * 1024, f"latest read {sum(reads)}B of {path.stat().st_size}B history"
    reads.clear()
    # Appends by another instance are visible; this cannot be a warm cached result.
    store.save(WorkflowCheckpoint(
        workflow_id="first", workflow_type="fixture", session_id="first", step_index=129,
    ))
    assert JsonlCheckpointStore(path).latest("first").step_index == 129
    assert sum(reads) <= 128 * 1024
    assert len(JsonlCheckpointStore(path).list("first")) == 130


def _native_cpu_fixture(fact_count=256, node_count=6):
    from ai_workflow_engine import MachineSnapshot, WorkflowBuilder
    from ai_workflow_engine.models import WorkflowRunContext
    definition = WorkflowBuilder("native-cpu-fixture").step("accepted").build()
    facts = {"facts": [
        {"index": index, "summary": f"fact-{index}:" + "x" * 256,
         "evidence": {"ref_id": f"ref-{index}", "accepted": True}}
        for index in range(fact_count)
    ]}
    goal = WorkflowGoal(goal_id="cpu-goal", workflow_type=definition.workflow_id,
                        objective="save accepted structured work without repeated conversion")
    snapshot = MachineSnapshot(
        schema_version="v0.11", workflow_id=definition.workflow_id,
        suspended_node="accepted", payload=facts,
        node_outputs={"__input__": facts, **{f"node-{i}": facts for i in range(node_count)}},
        node_inputs={f"node-{i}": facts for i in range(node_count)},
        node_results=[{"node_id": f"node-{i}", "status": "accepted", "output": facts}
                      for i in range(node_count)],
        node_status={"accepted": "accepted"}, usage={"events": []}, goal=goal,
        run_context=WorkflowRunContext(workflow_id="cpu-run", workflow_type=definition.workflow_id,
                                       goal_id=goal.goal_id),
    )
    return definition, snapshot


@pytest.mark.parametrize("shape", ["tree", "snapshot"])
def test_native_isolation_avoids_unused_model_imports(monkeypatch, shape):
    """Plain proof visits must not repeatedly resolve an unused model class."""
    import builtins
    import sys
    from pydantic import BaseModel
    from ai_workflow_engine.engine import checkpoints

    _definition, snapshot = _native_cpu_fixture(3)
    value = snapshot if shape == "snapshot" else snapshot.payload
    helper = checkpoints._isolated_native_projection
    helper_code = helper.__code__
    original_import = builtins.__import__
    calls = {"helper": 0, "control": 0}

    def positive_control():
        from pydantic import BaseModel as ImportedModel
        return ImportedModel

    def observed_import(name, globals=None, locals=None, fromlist=(), level=0):
        if name == "pydantic" and "BaseModel" in (fromlist or ()):
            caller = sys._getframe(1).f_code
            if caller is helper_code:
                calls["helper"] += 1
            elif caller is positive_control.__code__:
                calls["control"] += 1
        return original_import(name, globals, locals, fromlist, level)

    with monkeypatch.context() as observation:
        observation.setattr(builtins, "__import__", observed_import)
        assert positive_control() is BaseModel
        assert helper(value) is True
        assert positive_control() is BaseModel
    assert calls["control"] == 2, "zero helper imports must not come from a dead spy"
    assert calls["helper"] == 0, calls


_NATIVE_RECORD_COMPOSED_PROGRAM = r'''
import asyncio, gc, hashlib, json, os, resource, sys, time
from datetime import datetime, timedelta, timezone
from pathlib import Path
root, count, flavor, proof = Path(sys.argv[1]), int(sys.argv[2]), sys.argv[3], Path(sys.argv[4])
c1 = len(sys.argv) > 5 and sys.argv[5] == "c1"
record_phase = {"name": None}
counts = {"record": 0, "usage": 0, "puts": 0}
if flavor != "candidate":
    sys.path.insert(0, flavor)
from pydantic import BaseModel
import ai_workflow_engine
from ai_workflow_engine import DurableWaitPolicy, FileWaitCoordinator, JsonlCheckpointStore, WaitEvent, WorkflowBuilder, WorkflowEngineBuilder, WorkflowGoal
from ai_workflow_engine._runtime_state import CONTEXT, RUNNING_PAYLOAD, run_session_scope
from ai_workflow_engine.engine.capabilities import capability_context_for_goal
from ai_workflow_engine.engine.checkpoints import CompiledProgressJournal
from ai_workflow_engine.engine import checkpoints
from ai_workflow_engine.executor import NodeResult
from ai_workflow_engine.models import WorkflowUsageEvent, WorkflowUsageSummary
from ai_workflow_engine.run_session import WorkflowRunSession

def emit(**row):
    with proof.open("a") as output:
        output.write(json.dumps({"facts": count, "flavor": flavor, **row}, sort_keys=True) + "\n")
        output.flush()
        os.fsync(output.fileno())

def measured(phase, function):
    emit(phase=phase, edge="begin")
    before = gc.get_stats() if c1 else []
    cpu, wall = time.process_time(), time.perf_counter()
    result = function()
    used_cpu, used_wall = time.process_time()-cpu, time.perf_counter()-wall
    after = gc.get_stats() if c1 else []
    emit(phase=phase, edge="end", cpu_s=used_cpu, wall_s=used_wall,
         record_phase=record_phase["name"],
         gc_delta=[{key: end[key]-start[key] for key in start}
                   for start, end in zip(before, after)],
         maxrss_kib=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss)
    return result

class Answer(BaseModel):
    status: str
    data: object

async def main():
    if count > 32:
        # The normal runner operator applies its exact owned container limits.
        # Wait BEFORE fixture construction, then refuse an unbounded observer.
        until = time.monotonic() + 30
        memory = Path("/sys/fs/cgroup/memory.max")
        cpu = Path("/sys/fs/cgroup/cpu.max")
        while time.monotonic() < until and (not memory.exists() or memory.read_text().strip() == "max"):
            await asyncio.sleep(.1)
        assert memory.exists() and memory.read_text().strip() != "max", "apply owned 8GiB bound before construction"
        assert int(memory.read_text()) <= 8 * 1024**3
        quota, period = cpu.read_text().split()
        assert quota != "max" and int(quota) / int(period) <= 2
    now = lambda: datetime(2026, 10, 18, 12, tzinfo=timezone.utc)
    coordinator = FileWaitCoordinator(root, clock=now)
    raw = JsonlCheckpointStore(root / "progress.jsonl")
    store = coordinator.checkpoint_store(raw)
    builder = WorkflowEngineBuilder().with_wait_coordinator(coordinator, clock=now).with_checkpoint_store(store)
    builder.register_capability("entry", lambda c, p: Answer(status="pending", data=p), kind="human")
    builder.register_capability("identity", lambda c, p: p)
    builder.register_capability("accept", lambda c, p: "accept", kind="deterministic")
    builder.register_capability("expired", lambda c, p: None)
    graph = WorkflowBuilder("composed-record").wait("entry", wait_policy=DurableWaitPolicy(timeout_s=600), timeout_to="expired")
    for index in range(34):
        if index < 3:
            graph.fanout(f"node-{index}", capability="identity", item_gate="accept", items_key="__input__.items", max_parallel=1)
        else:
            graph.step(f"node-{index}", capability="identity")
    definition = graph.step("expired").build()
    builder.register_workflow(definition)
    engine = builder.build()
    # Registration binds capability contracts into the actual definition.
    definition = engine.workflows[definition.workflow_id]
    goal = WorkflowGoal(goal_id="composed-goal", workflow_type=definition.workflow_id,
                        objective="preserve accepted data through the real checkpoint owners", metadata={"run_id": "composed-run"})
    initial = {"items": []}
    waiting = await engine.run(definition.workflow_id, initial, goal=goal)
    assert waiting.status == "requires_user_input", waiting.model_dump(mode="json")
    handle = waiting.wait_handle
    event = WaitEvent(kind="signal", event_id="continue", payload={"continue": True})
    claimed = await coordinator.claim_event(handle.wait_id, event, registration_id=handle.registration_id, lease_until=now()+timedelta(seconds=600))
    assert claimed.kind == "claimed"
    delivery = {"wait_id": handle.wait_id, "event_id": event.event_id, "wait_version": claimed.claim.wait_version}
    registered, small = CompiledProgressJournal(store).load_snapshot(handle.run_id)
    assert registered.data["definition_digest"] == definition.definition_digest()
    context = capability_context_for_goal(small.goal, workflow_id=handle.run_id)
    context = context.model_copy(update={"metadata": {**context.metadata, "wait_delivery": delivery}})
    summary = WorkflowUsageSummary(events=[WorkflowUsageEvent(event_id=f"event-{i}", node="node-33", provider="fixture", model="offline", operation="tool") for i in range(201)])
    session = WorkflowRunSession(workflow_id=definition.workflow_id, context=context, usage_summary=summary, definition=definition)
    session.start_execution_window(run_timeout_s=None)
    emit(phase="setup", edge="end", module=ai_workflow_engine.__file__, run_id=handle.run_id,
         checkpoint_sha256=hashlib.sha256(checkpoints.__loader__.get_data(checkpoints.__file__)).hexdigest(),
         claimed=True, maxrss_kib=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss)

    def fixture():
        facts = [{"index": i, "summary": f"fact-{i}:"+"x"*256,
                  "evidence": {"ref_id": f"ref-{i}", "accepted": True}} for i in range(count)]
        values = {f"node-{i}": {"node": i, "facts": facts} for i in range(34)}
        progress = {}
        for group, width in enumerate((124, 124, 123)):
            items = [{"group": group, "item": i, "facts": facts[:min(count, 1024)]} for i in range(width)]
            values[f"node-{group}"] = items
            progress[f"node-{group}"] = {"input_digest": CompiledProgressJournal._digest(items), "phase": "completed",
                "accepted": {str(i): {"status": "accepted", "output": item} for i, item in enumerate(items)}}
        outputs = {"__input__": initial, "entry": Answer(status="answered", data=initial), **values}
        return {CONTEXT: context, RUNNING_PAYLOAD: values["node-33"], "workflow_goal": small.goal,
            "workflow_context": session.run_context, "usage_summary": summary, "node_outputs": outputs,
            "node_inputs": {name: value for name, value in values.items()},
            "node_results": [NodeResult(node_id=name, kind=definition.node(name).kind, status="accepted", output=value) for name, value in values.items()],
            "node_status": {name: "accepted" for name in values}, "fanout_progress": progress,
            "pending_invocations": {}, "artifacts": []}

    state = measured("fixture", fixture)
    gc.collect()
    original_build = engine.executor._suspension.build_snapshot
    engine.executor._suspension.build_snapshot = lambda *a, **kw: measured("build_snapshot", lambda: original_build(*a, **kw))
    original_pack = CompiledProgressJournal._pack_snapshot
    CompiledProgressJournal._pack_snapshot = lambda self, *a, **kw: measured("snapshot_pack", lambda: original_pack(self, *a, **kw))
    original_record = CompiledProgressJournal.record
    def record(self, *a, **kw):
        counts["record"] += 1
        return measured("record", lambda: original_record(self, *a, **kw))
    CompiledProgressJournal.record = record
    if c1:
        original_isolation = checkpoints._isolated_native_projection
        def isolation(*a, **kw):
            checkpoints._isolated_native_projection = original_isolation
            try:
                return measured("isolation_root", lambda: original_isolation(*a, **kw))
            finally:
                checkpoints._isolated_native_projection = isolation
        checkpoints._isolated_native_projection = isolation
        original_put = JsonlCheckpointStore.put_value
        def put(self, *a, **kw):
            counts["puts"] += 1
            return original_put(self, *a, **kw)
        JsonlCheckpointStore.put_value = put
        original_usage = CompiledProgressJournal.record_usage
        def usage(self, *a, **kw):
            counts["usage"] += 1
            return original_usage(self, *a, **kw)
        CompiledProgressJournal.record_usage = usage
    with run_session_scope(session):
        phases = ("cold", "warm-0") if c1 else ("cold", "warm-0", "warm-1", "warm-2")
        for phase in phases:
            record_phase["name"] = phase
            counts.update(record=0, usage=0, puts=0)
            writer = getattr(session, "_native_progress_journal", None)
            cache_before = len(writer._value_refs) if writer else 0
            measured(phase, lambda: engine.executor._record_progress(definition, definition.node("node-33"), state))
            if c1:
                cache_after = len(session._native_progress_journal._value_refs)
                assert counts["record"] == 1 and counts["usage"] == 0
                if phase == "warm-0":
                    assert cache_after == cache_before > 0 and counts["puts"] == 0
                emit(phase="record_counts", edge="end", record_phase=phase,
                     counts=dict(counts), cache_before=cache_before, cache_after=cache_after)
        prior = raw.latest(handle.run_id).data["machine"]["node_outputs"]["node-33"]
        state["node_outputs"]["node-33"]["changed"] = {"nested": [42]}
        state["fanout_progress"]["node-0"]["accepted"]["124"] = {"status": "accepted", "output": {"extra": "accepted"}}
        record_phase["name"] = "changed"
        measured("changed", lambda: engine.executor._record_progress(definition, definition.node("node-33"), state))
    if c1:
        checkpoints._isolated_native_projection = original_isolation
    record_phase["name"] = None
    # All whole-projection/readback/oracle allocations happen AFTER the cost peak.
    emit(phase="cost_complete", edge="end", maxrss_kib=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss)
    engine.executor._suspension.build_snapshot = original_build
    expected = original_build(definition, "node-33", state, session)
    # Existing native unpacking appends these ENGINE envelope fields. Preserve
    # that baseline order, without sorting or normalizing any user-value keys.
    for result in expected.node_results:
        result["output"] = result.pop("output")
    expected.usage["events"] = expected.usage.pop("events")
    # Compare the COMPLETE ordered wire bytes, but release the original state
    # before cold restoration. Holding two full oracles is not a product cost.
    expected_wire = hashlib.sha256(expected.model_dump_json().encode()).hexdigest()
    expected_progress = CompiledProgressJournal._digest(state["fanout_progress"])
    del expected, state, session, small
    gc.collect()
    saved, restored = measured("cold_recovery", lambda: CompiledProgressJournal(coordinator.checkpoint_store(JsonlCheckpointStore(root / "progress.jsonl"))).load_snapshot(handle.run_id))
    assert hashlib.sha256(restored.model_dump_json().encode()).hexdigest() == expected_wire
    assert CompiledProgressJournal._digest(saved.data["fanout_progress"]) == expected_progress
    current = saved.data["machine"]["node_outputs"]["node-33"]
    assert prior != current and "changed" not in raw.load_value(handle.run_id, prior)
    restored.node_outputs["node-33"]["facts"][0]["index"] = -1
    assert restored.node_inputs["node-33"]["facts"][0]["index"] == 0
    refs = []
    machine = saved.data["machine"]
    for key in ("payload_ref", "goal_ref", "run_context_ref", "plan_artifact_ref"):
        refs.append(machine[key])
    for key in ("node_inputs", "node_outputs"):
        refs.extend(machine[key].values())
    refs.extend(row["output_ref"] for row in machine["node_results"])
    refs.extend(machine["artifacts"])
    refs.extend(machine["usage"]["event_refs"])
    packed_progress = raw.latest(handle.run_id).data["fanout_progress"]
    refs.extend(row["output_ref"] for group in packed_progress.values() for row in group["accepted"].values())
    sizes = {ref: raw._values._path(handle.run_id, ref).stat().st_size for ref in set(refs)}
    emit(phase="verified", edge="end", logical_bytes=sum(sizes[ref] for ref in refs), unique_bytes=sum(sizes.values()),
         references=len(refs), unique_values=len(sizes), accepted=sum(len(g["accepted"]) for g in saved.data["fanout_progress"].values()),
         disk_bytes=sum(p.stat().st_size for p in root.rglob("*") if p.is_file()), equality=True, independent_slots=True)

asyncio.run(main())
'''


@pytest.mark.parametrize("flavor", ["candidate", "baseline"])
@pytest.mark.parametrize("fact_count", [32, 4096, 16384, 32768])
def test_native_record_composed_phase_cost(tmp_path, request, fact_count, flavor):
    """Opt-in nested geometry through real session/snapshot/claimed file-store owners."""
    selected = any("test_native_record_composed_phase_cost" in str(arg) for arg in request.config.invocation_params.args)
    if not selected and (fact_count > 32 or flavor == "baseline"):
        pytest.skip("select the composed cost node explicitly through ./test.sh")
    _native_composed_arm(tmp_path, fact_count, flavor, selected=selected)


def _native_composed_arm(tmp_path, fact_count, flavor, *, selected, sample=None):
    import hashlib
    source = "candidate"
    if flavor == "baseline":
        wheel = Path("infra/test-results/native-record-baseline-v01213.whl").resolve()
        assert wheel.is_file(), "provide the released0.12.13 wheel through the normal test flow"
        assert hashlib.sha256(wheel.read_bytes()).hexdigest() == "0b735cfc568d3720e6455bd29f342c2b9cae1d41a7cb3d15805a610e4f88ed7c"
        source = str(wheel)
    label = f"c1-{sample}-" if sample is not None else ""
    proof = ((Path("infra/test-results") if selected else tmp_path)
             / f"{label}native-record-composed-{fact_count}-{flavor}.jsonl").resolve()
    proof.parent.mkdir(parents=True, exist_ok=True)
    proof.write_text("")
    completed = subprocess.run([sys.executable, "-c", _NATIVE_RECORD_COMPOSED_PROGRAM,
        str(tmp_path / "native"), str(fact_count), source, str(proof),
        "c1" if sample is not None else "default"], text=True,
        capture_output=True, timeout=360)
    assert completed.returncode == 0, completed.stdout + completed.stderr + "\n" + proof.read_text()
    rows = [json.loads(line) for line in proof.read_text().splitlines()]
    assert rows[-1]["equality"] and rows[-1]["independent_slots"]
    if flavor == "baseline":
        assert next(row for row in rows if row["phase"] == "setup")["checkpoint_sha256"] == "c891686dfc799599f360fb174a40887165d3c1753177574d1b91be47d3692d99"
    return rows


def test_native_record_composed_interleaved_c1_cost(tmp_path, request, record_property):
    """Opt-in ABBAAB comparison: one verified released/source subprocess per arm."""
    if not any("test_native_record_composed_interleaved_c1_cost" in str(arg)
               for arg in request.config.invocation_params.args):
        pytest.skip("select the C1 interleaved proof explicitly through ./test.sh")
    samples = []
    order = ("baseline", "candidate", "candidate", "baseline", "baseline", "candidate")
    for index, flavor in enumerate(order):
        rows = _native_composed_arm(tmp_path / str(index), 4096, flavor,
                                    selected=True, sample=index)
        warm = [row for row in rows if row.get("record_phase") == "warm-0" and row.get("edge") == "end"]
        isolation = [row for row in warm if row["phase"] == "isolation_root"]
        outer = [row for row in warm if row["phase"] == "record"]
        assert len(isolation) == len(outer) == 1
        samples.append({"index": index, "arm": flavor, "isolation": isolation[0],
                        "record": outer[0], "verified": rows[-1]})
        print("C1_SAMPLE", json.dumps(samples[-1], sort_keys=True), flush=True)
    baseline = [sample["isolation"]["cpu_s"] for sample in samples if sample["arm"] == "baseline"]
    candidate = [sample["isolation"]["cpu_s"] for sample in samples if sample["arm"] == "candidate"]
    shown = max(candidate) < min(baseline)
    result = {"order": list(order), "samples": samples, "baseline_isolation_cpu_s": baseline,
              "candidate_isolation_cpu_s": candidate,
              "benefit": "SHOWN" if shown else "NOT SHOWN",
              "rule": "every candidate isolation CPU below every baseline; not a USER threshold or significance guarantee"}
    destination = Path("infra/test-results/C1-interleaved-cost.json")
    destination.write_text(json.dumps(result, indent=2, sort_keys=True))
    record_property("C1_interleaved_cost", json.dumps(result, sort_keys=True))
    assert shown, result


@pytest.mark.parametrize("fact_count", [32, 512, 4096])
def test_native_load_and_first_record_phase_cost(tmp_path, monkeypatch, record_property, fact_count, request):
    """Generic nested-state phases survive a failed bound; no application imports/data."""
    import gc
    import hashlib
    import resource
    import shutil
    import time
    from ai_workflow_engine import MachineSnapshot
    from ai_workflow_engine.engine.checkpoints import CompiledProgressJournal

    selected = any("test_native_load_and_first_record_phase_cost" in str(arg)
                   for arg in request.config.invocation_params.args)
    if fact_count > 32 and not selected:
        pytest.skip("select the phase-cost node explicitly through ./test.sh unit -- <node-id>")
    proof = (Path("infra/test-results") if selected else tmp_path) / f"native-load-phases-{fact_count}.jsonl"
    proof.parent.mkdir(parents=True, exist_ok=True)
    metrics = {"value_reads": 0, "value_read_bytes": 0, "snapshot_json_encodes": 0,
               "value_read_cpu_s": 0.0, "value_read_wall_s": 0.0}
    phases = []

    def emit(event):
        with proof.open("a", encoding="utf-8") as output:
            output.write(json.dumps({"fact_count": fact_count, **event}, sort_keys=True) + "\n")
            output.flush()
            os.fsync(output.fileno())

    proof.write_text("")

    def measured(name, operation):
        emit({"phase": name, "edge": "begin", **metrics})
        wall, cpu = time.perf_counter(), time.process_time()
        try:
            result = operation()
        except BaseException as error:
            emit({"phase": name, "edge": "failed", "exception": type(error).__name__, **metrics})
            raise
        sample = {"phase": name, "edge": "end", "wall_s": time.perf_counter() - wall,
                  "cpu_s": time.process_time() - cpu,
                  "maxrss_platform_units": resource.getrusage(resource.RUSAGE_SELF).ru_maxrss,
                  **metrics}
        phases.append(sample)
        emit(sample)
        return result

    class MeasuredStore(JsonlCheckpointStore):
        def load_value(self, run_id, digest):
            metrics["value_reads"] += 1
            metrics["value_read_bytes"] += self._values._path(run_id, digest).stat().st_size
            if metrics["value_reads"] == 1 or metrics["value_reads"] % 64 == 0:
                emit({"phase": "native.value_materialization", "edge": "progress", **metrics})
            wall, cpu = time.perf_counter(), time.process_time()
            try:
                return super().load_value(run_id, digest)
            finally:
                metrics["value_read_cpu_s"] += time.process_time() - cpu
                metrics["value_read_wall_s"] += time.perf_counter() - wall

    original_to_json = MachineSnapshot.to_json

    def observed_to_json(snapshot):
        metrics["snapshot_json_encodes"] += 1
        return measured("native.snapshot_wire_encode", lambda: original_to_json(snapshot))

    monkeypatch.setattr(MachineSnapshot, "to_json", observed_to_json)
    original_validate = MachineSnapshot.model_validate
    monkeypatch.setattr(MachineSnapshot, "model_validate", classmethod(
        lambda cls, value, *args, **kwargs: measured("native.snapshot_model_validation",
            lambda: original_validate(value, *args, **kwargs))))
    original_dump = MachineSnapshot.model_dump
    monkeypatch.setattr(MachineSnapshot, "model_dump", lambda self, *args, **kwargs:
        measured("native.snapshot_projection_" + kwargs.get("mode", "python"),
                 lambda: original_dump(self, *args, **kwargs)))
    original_pack = CompiledProgressJournal._pack_snapshot
    monkeypatch.setattr(CompiledProgressJournal, "_pack_snapshot", lambda self, run_id, snapshot, **kwargs:
        measured("native.snapshot_pack", lambda: original_pack(self, run_id, snapshot, **kwargs)))

    def seed():
        definition, snapshot = _native_cpu_fixture(fact_count, node_count=34)
        snapshot.usage["events"] = [
            {"event_id": f"event-{index}", "provider": "fixture", "model": "offline",
             "operation": "tool", "input_tokens": index, "output_tokens": 1}
            for index in range(201)
        ]
        accepted = {str(index): {"node_id": "fanout", "status": "accepted",
                    "output": {"item": index, "facts": snapshot.payload["facts"][:min(512, fact_count)]}}
                    for index in range(124)}
        progress = {"fanout": {"accepted": accepted}}
        store = JsonlCheckpointStore(tmp_path / "source" / "journal.jsonl")
        CompiledProgressJournal(store).record(definition, snapshot, fanout_progress=progress)
        return definition

    definition = measured("fixture.seed_publication", seed)
    gc.collect()
    measured("harness.copy", lambda: shutil.copytree(tmp_path / "source", tmp_path / "captured"))

    def inventory():
        files = [path for path in (tmp_path / "captured").rglob("*") if path.is_file()]
        total = 0
        for path in files:
            body = path.read_bytes()
            hashlib.sha256(body).hexdigest()
            total += len(body)
        return total

    captured_bytes = measured("harness.hash_inventory", inventory)
    source = MeasuredStore(tmp_path / "captured" / "journal.jsonl")
    loaded = measured("native.load_snapshot", lambda: CompiledProgressJournal(source).load_snapshot("cpu-run"))
    saved, snapshot = loaded
    measured("harness.definition_validation", lambda: type(definition).model_validate_json(definition.model_dump_json()))
    journal = CompiledProgressJournal(JsonlCheckpointStore(tmp_path / "destination" / "journal.jsonl"))
    progress = saved.data["fanout_progress"]
    del loaded, saved
    gc.collect()
    measured("native.first_record", lambda: journal.record(definition, snapshot, fanout_progress=progress))
    measured("native.warm_record", lambda: journal.record(definition, snapshot, fanout_progress=progress))
    latest = journal.store.latest("cpu-run")
    assert latest.step_index == 1
    assert len(latest.data["machine"]["node_outputs"]) == 35
    assert len(latest.data["machine"]["usage"]["event_refs"]) == 201
    assert len(latest.data["fanout_progress"]["fanout"]["accepted"]) == 124
    assert latest.data == source.latest("cpu-run").data
    summary = {"captured_bytes": captured_bytes, "phases": phases, **metrics}
    record_property("native_load_phase_cost", json.dumps(summary, sort_keys=True))
    print("NATIVE_LOAD_PHASE_COST", json.dumps(summary, sort_keys=True), flush=True)


def test_native_recovery_does_not_materialize_the_same_revision_twice(tmp_path, monkeypatch):
    """Binding revalidation needs fresh authority, not a second full state body."""
    from ai_workflow_engine.engine.checkpoints import CompiledProgressJournal
    from ai_workflow_engine import MachineSnapshot

    definition, snapshot = _native_cpu_fixture(2)
    delivery = {"wait_id": "wait", "event_id": "event", "registration_id": "registration", "wait_version": 1}
    snapshot.durable_wait_id = "wait"
    journal = CompiledProgressJournal(JsonlCheckpointStore(tmp_path / "journal.jsonl"))
    journal.record(definition, snapshot, delivery=delivery)
    calls = []
    original = MachineSnapshot.model_validate
    wire_encodes = []
    original_wire = MachineSnapshot.to_json

    def observed_validate(cls, value, *args, **kwargs):
        calls.append(True)
        return original(value, *args, **kwargs)

    def observed_wire(self):
        wire_encodes.append(True)
        return original_wire(self)

    monkeypatch.setattr(MachineSnapshot, "model_validate", classmethod(observed_validate))
    monkeypatch.setattr(MachineSnapshot, "to_json", observed_wire)
    restored = journal.recovery_snapshot(definition, snapshot, delivery)
    assert restored.model_dump(mode="json") == snapshot.model_dump(mode="json")
    assert len(calls) == 1, f"same recovery materialized full state {len(calls)} times"
    assert not wire_encodes, "native recovery must not serialize an internal wire snapshot"


@pytest.mark.parametrize("adapter", ["memory", "file"])
def test_native_typed_load_has_wire_equivalence_and_no_shared_mutable_slots(tmp_path, adapter):
    from ai_workflow_engine import MachineSnapshot
    from ai_workflow_engine.engine.checkpoints import CompiledProgressJournal

    definition, snapshot = _native_cpu_fixture(2)
    snapshot.node_results[0]["metadata"] = {"tags": ["original"]}
    snapshot.node_outputs["tuple"] = {"sequence": (1, 2)}
    store = InMemoryCheckpointStore() if adapter == "memory" else JsonlCheckpointStore(tmp_path / "journal.jsonl")
    writer = CompiledProgressJournal(store)
    writer.record(definition, snapshot)
    manifest_before = json.dumps(store.latest("cpu-run").model_dump(mode="json"), sort_keys=True)
    saved, warm = writer.load_snapshot("cpu-run")
    _, cold = CompiledProgressJournal(store).load_snapshot("cpu-run")
    wire = MachineSnapshot.model_validate_json(CompiledProgressJournal(store).load("cpu-run").data["snapshot_json"])
    expected = snapshot.model_dump(mode="json")
    assert warm.model_dump(mode="json") == cold.model_dump(mode="json") == wire.model_dump(mode="json") == expected
    warm.node_outputs["node-0"]["facts"][0]["index"] = 999
    warm.node_results[0]["metadata"]["tags"].append("changed")
    assert warm.node_outputs["node-1"]["facts"][0]["index"] == 0
    assert warm.node_inputs["node-0"]["facts"][0]["index"] == 0
    assert warm.node_results[0]["output"]["facts"][0]["index"] == 0
    assert saved.data["machine"]["node_results"][0]["metadata"] == {"tags": ["original"]}
    assert cold.model_dump(mode="json") == expected
    assert writer.load_snapshot("cpu-run")[1].model_dump(mode="json") == expected
    assert json.dumps(store.latest("cpu-run").model_dump(mode="json"), sort_keys=True) == manifest_before


def test_native_materialization_refuses_a_newer_revision_before_binding(tmp_path, monkeypatch):
    from ai_workflow_engine.engine.checkpoints import CompiledProgressJournal, NativeProgressError

    definition, snapshot = _native_cpu_fixture(2)
    store = JsonlCheckpointStore(tmp_path / "journal.jsonl")
    writer = CompiledProgressJournal(store)
    writer.record(definition, snapshot)
    reader = CompiledProgressJournal(store)
    original = reader.load_snapshot

    def advance_after_read(run_id):
        result = original(run_id)
        snapshot.active_elapsed_s = 1.0
        writer.record(definition, snapshot)
        return result

    monkeypatch.setattr(reader, "load_snapshot", advance_after_read)
    with pytest.raises(NativeProgressError, match="revision changed"):
        reader.validate_snapshot(definition, snapshot)
    assert store.latest("cpu-run").step_index == 1


@pytest.mark.asyncio
async def test_native_registration_recovery_materializes_once_without_wire_round_trip(tmp_path, monkeypatch):
    from unittest.mock import AsyncMock
    from ai_workflow_engine import MachineSnapshot
    from ai_workflow_engine.engine.checkpoints import CompiledProgressJournal
    from ai_workflow_engine.suspension import SuspensionCoordinator

    definition, snapshot = _native_cpu_fixture(2)
    snapshot.node_status["accepted"] = "requires_user_input"
    snapshot.durable_wait_id = "pending-wait"
    store = JsonlCheckpointStore(tmp_path / "journal.jsonl")
    CompiledProgressJournal(store).record(definition, snapshot)
    coordinator = SimpleNamespace(get=AsyncMock(return_value=SimpleNamespace(status="pending")))
    owner = SuspensionCoordinator(None, wait_runtime=SimpleNamespace(coordinator=coordinator))
    owner.checkpoint_store = store
    calls = []
    original_validate = MachineSnapshot.model_validate

    def observed_validate(cls, value, *args, **kwargs):
        calls.append(True)
        return original_validate(value, *args, **kwargs)

    def unexpected_wire(self):
        pytest.fail("native registration recovery serialized an internal wire snapshot")

    monkeypatch.setattr(MachineSnapshot, "model_validate", classmethod(observed_validate))
    monkeypatch.setattr(MachineSnapshot, "to_json", unexpected_wire)
    recovered = await owner.recover_registration(definition, snapshot.payload, SimpleNamespace(
        goal=snapshot.goal, run_context=snapshot.run_context,
    ))
    assert recovered.model_dump(mode="json") == snapshot.model_dump(mode="json")
    assert len(calls) == 1
    coordinator.get.assert_awaited_once_with("pending-wait")


@pytest.mark.parametrize("mixed", [False, True])
def test_native_record_projects_and_guards_each_slot_without_a_whole_dump(tmp_path, monkeypatch, mixed):
    """A standard typed wait answer must not force every plain slot through the guard."""
    from copy import deepcopy
    from pydantic import BaseModel
    from ai_workflow_engine import MachineSnapshot
    from ai_workflow_engine.engine.checkpoints import CompiledProgressJournal

    class Answer(BaseModel):
        status: str = "answered"
        data: object

    definition, snapshot = _native_cpu_fixture(3)
    snapshot.node_outputs["ordered"] = {"second": (1, 2), "first": float("nan")}
    if mixed:
        snapshot.node_outputs["wait"] = Answer(data={"items": [{"value": 4}]})
    expected = snapshot.model_dump(mode="json")
    expected_wire = json.loads(snapshot.model_dump_json())
    expected_python = snapshot.model_dump(mode="python")
    calls = []
    dump = MachineSnapshot.model_dump

    def measured(self, *args, **kwargs):
        result = dump(self, *args, **kwargs)
        # The packer owns/mutates its returned control dictionary; retain the
        # projection AT the boundary, not a later packed-ref view of that object.
        calls.append((kwargs.get("mode", "python"), kwargs.get("include"), deepcopy(result)))
        return result

    monkeypatch.setattr(MachineSnapshot, "model_dump", measured)
    path = tmp_path / "progress.jsonl"
    CompiledProgressJournal(JsonlCheckpointStore(path)).record(definition, snapshot)
    assert calls and all(include is not None for _mode, include, _value in calls), [
        (mode, include) for mode, include, _value in calls
    ]
    python_projections = [value for mode, _include, value in calls if mode == "python"]
    if mixed:
        assert python_projections == [{"node_outputs": {"wait": expected_python["node_outputs"]["wait"]}}]
    else:
        assert python_projections == []
    # Every include projector must preserve the selected subtree, including order.
    for mode, include, value in calls:
        source = expected if mode == "json" else expected_python
        for field, selected in value.items():
            if isinstance(include, dict) and isinstance(include.get(field), dict):
                selection = include[field]
                if isinstance(selected, dict):
                    assert list(selected) == [key for key in source[field] if key in selection]
                    assert selected == {key: source[field][key] for key in selected}
                else:
                    assert selected == [source[field][index] for index in sorted(selection)]
            else:
                assert selected == source[field]
    recovered = CompiledProgressJournal(JsonlCheckpointStore(path)).load_snapshot("cpu-run")[1]
    assert recovered.model_dump(mode="json") == expected_wire
    assert list(recovered.node_outputs["ordered"]) == ["second", "first"]


@pytest.mark.parametrize("field", ["node_inputs", "node_outputs"])
def test_native_record_preserves_literal_all_key_in_ordered_cold_wire(tmp_path, field):
    """Pydantic's include wildcard is a legal literal native slot name."""
    from ai_workflow_engine import WorkflowBuilder
    from ai_workflow_engine.engine.checkpoints import CompiledProgressJournal

    definition, snapshot = _native_cpu_fixture(2)
    definition = WorkflowBuilder(definition.workflow_id).step("__all__", output_key="__all__").build()
    snapshot.suspended_node = "__all__"
    snapshot.node_status["__all__"] = snapshot.node_status.pop("accepted")
    values = getattr(snapshot, field)
    values["__all__"] = {"second": (1, 2), "first": [3, 4]}
    expected = snapshot.model_dump(mode="json")
    # Existing native unpacking appends these ENGINE envelope fields. Do not
    # reorder any user dictionary, including the literal wildcard-named slot.
    for result in expected["node_results"]:
        result["output"] = result.pop("output")
    expected["usage"]["events"] = expected["usage"].pop("events")
    expected_wire = json.dumps(expected, separators=(",", ":"))
    path = tmp_path / "progress.jsonl"
    CompiledProgressJournal(JsonlCheckpointStore(path)).record(definition, snapshot)
    restored = CompiledProgressJournal(JsonlCheckpointStore(path)).load_snapshot("cpu-run")[1]
    assert "__all__" in getattr(restored, field)
    assert list(getattr(restored, field)) == list(values)
    assert json.dumps(restored.model_dump(mode="json"), separators=(",", ":")) == expected_wire


def test_native_slot_proof_failure_cannot_make_a_later_alias_byte_safe(tmp_path):
    from ai_workflow_engine.engine.checkpoints import CompiledProgressJournal

    definition, snapshot = _native_cpu_fixture(2)
    unsafe = {"nested": [b"must-not-be-laundered"]}
    snapshot.node_outputs.update(first=unsafe, second=unsafe)
    path = tmp_path / "progress.jsonl"
    with pytest.raises(ValueError, match="raw bytes"):
        CompiledProgressJournal(JsonlCheckpointStore(path)).record(definition, snapshot)
    assert not path.exists()


def test_native_slot_proof_failure_guards_each_later_model_alias(tmp_path, monkeypatch):
    from pydantic import BaseModel
    from ai_workflow_engine import MachineSnapshot
    from ai_workflow_engine.engine.checkpoints import CompiledProgressJournal

    class Answer(BaseModel):
        data: object

    definition, snapshot = _native_cpu_fixture(2)
    shared = [Answer(data={"value": 4})]
    snapshot.node_outputs.update(first=shared, second=shared)
    calls = []
    dump = MachineSnapshot.model_dump

    def observed(self, *args, **kwargs):
        if kwargs.get("mode", "python") == "python":
            calls.append(kwargs.get("include"))
        return dump(self, *args, **kwargs)

    monkeypatch.setattr(MachineSnapshot, "model_dump", observed)
    CompiledProgressJournal(JsonlCheckpointStore(tmp_path / "progress.jsonl")).record(definition, snapshot)
    assert calls == [{"node_outputs": {"first": True}}, {"node_outputs": {"second": True}}]


@pytest.mark.parametrize("opaque", ["serializer", "snapshot_subclass", "snapshot_lookalike", "model_override", "field_descriptor", "metaclass", "instance_getter", "dump_descriptor", "mapping_subclass"])
def test_native_slot_isolation_keeps_opaque_projection_order(tmp_path, monkeypatch, opaque):
    from pydantic import BaseModel, create_model, field_serializer
    from ai_workflow_engine import MachineSnapshot
    from ai_workflow_engine.engine.checkpoints import CompiledProgressJournal

    reads = []

    class InstrumentedMeta(type(BaseModel)):
        def __getattribute__(cls, name):
            if name == "__bases__":
                reads.append("metaclass getter")
            return super().__getattribute__(name)

    class MetaOutput(BaseModel, metaclass=InstrumentedMeta):
        data: object

    class AccessOutput(BaseModel):
        data: object

        def __getattribute__(self, name):
            if name == "__pydantic_decorators__":
                reads.append("instance getter")
            return super().__getattribute__(name)

    class DumpOutput(BaseModel):
        data: object

    class DumpDescriptor:
        def __get__(self, instance, owner):
            reads.append("dump descriptor")
            return BaseModel.model_dump.__get__(instance, owner)

    class MappingSubclass(dict):
        def __getattr__(self, name):
            if name == "__pydantic_decorators__":
                reads.append("mapping getter")
            raise AttributeError(name)

    class Serialized(BaseModel):
        data: object

        @field_serializer("data")
        def dump_data(self, value, info):
            assert info.include is None  # Never partially select the custom slot.
            return value

    class Overridden(BaseModel):
        data: object

        def model_dump(self, **kwargs):
            raise AssertionError("nested model_dump override is not the Pydantic projector")

    class Described(BaseModel):
        data: object

    class SnapshotSubclass(MachineSnapshot):
        pass

    definition, snapshot = _native_cpu_fixture(2)
    if opaque == "snapshot_subclass":
        snapshot = SnapshotSubclass.model_validate(snapshot.model_dump())
    elif opaque == "snapshot_lookalike":
        from copy import deepcopy

        alternate = create_model("AlternateSnapshot", **{
            name: (field.annotation, deepcopy(field)) for name, field in MachineSnapshot.model_fields.items()
        })
        snapshot = alternate(**{name: getattr(snapshot, name) for name in MachineSnapshot.model_fields})
    elif opaque == "field_descriptor":
        value = Described(data={"actual": [1, 2]})
        Described.data = property(lambda self: reads.append("getter") or self.__dict__["data"])
        snapshot.node_outputs["opaque"] = value
    elif opaque == "metaclass":
        snapshot.node_outputs["opaque"] = MetaOutput(data={"actual": [1, 2]})
    elif opaque == "instance_getter":
        snapshot.node_outputs["opaque"] = AccessOutput(data={"actual": [1, 2]})
    elif opaque == "dump_descriptor":
        value = DumpOutput(data={"actual": [1, 2]})
        DumpOutput.model_dump = DumpDescriptor()
        snapshot.node_outputs["opaque"] = value
    elif opaque == "mapping_subclass":
        snapshot.node_outputs["opaque"] = MappingSubclass(actual=[1, 2])
    else:
        snapshot.node_outputs["opaque"] = (Serialized if opaque == "serializer" else Overridden)(data={"actual": [1, 2]})
    expected = snapshot.model_dump(mode="json")
    reads.clear()  # Exclude class construction, not calls made by eligibility.
    calls = []
    dump = BaseModel.model_dump

    def observed(self, *args, **kwargs):
        if self is snapshot:
            calls.append((kwargs.get("mode", "python"), kwargs.get("include")))
        return dump(self, *args, **kwargs)

    monkeypatch.setattr(BaseModel, "model_dump", observed)
    path = tmp_path / "progress.jsonl"
    CompiledProgressJournal(JsonlCheckpointStore(path)).record(definition, snapshot)
    assert not reads, "eligibility must not invoke a user field descriptor"
    assert calls == [("python", None), ("json", None)]
    loaded = CompiledProgressJournal(JsonlCheckpointStore(path)).load_snapshot("cpu-run")[1]
    assert loaded.model_dump(mode="json") == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("local_items,portfolio_items", [(0, 0), (2, 0), (3, 2)])
async def test_native_successful_tail_record_geometry(tmp_path, local_items, portfolio_items):
    """Validate the completion-envelope fixed write count, not application report quality."""
    from datetime import datetime, timezone
    from pydantic import BaseModel
    from ai_workflow_engine import (
        DurableWaitPolicy, FileWaitCoordinator, ObservationConfig, WaitEvent,
        WorkflowBuilder, WorkflowEngineBuilder,
    )

    class Answer(BaseModel):
        status: str
        data: object

    now = lambda: datetime(2026, 10, 18, 12, tzinfo=timezone.utc)
    coordinator = FileWaitCoordinator(tmp_path / "native", clock=now)
    raw = JsonlCheckpointStore(tmp_path / "native" / "progress.jsonl")
    builder = WorkflowEngineBuilder().with_wait_coordinator(coordinator, clock=now)
    builder.with_checkpoint_store(coordinator.checkpoint_store(raw))
    builder.with_observation(ObservationConfig(enabled=True, bundle_dir=str(tmp_path / "observations"),
                                             capture="full", artifacts="copy"))
    builder.register_capability("admission", lambda c, p: Answer(
        status="answered" if c.metadata.get("resume_event") else "pending", data=p,
    ), kind="human")
    published = []
    callbacks = {
        "prepare": lambda c, p: {"units": [{"context": True}, *({"local": i} for i in range(local_items))]},
        "identity": lambda c, p: p,
        "accept": lambda c, p: "accept",
        "ready": lambda c, p: "ready",
        "continue": lambda c, p: "continue",
        "portfolio-input": lambda c, p: {"units": [{"context": True}, *({"portfolio": i} for i in range(portfolio_items))]},
        "merge": lambda c, p: {"accepted": p},
        "report-input": lambda c, p: {"jobs": [{"data": p}]},
        "publish": lambda c, p: published.append(p) or {"published": p},
        "complete": lambda c, p: p[0],
        "expired": lambda c, p: pytest.fail("no timeout in this successful path"),
    }
    for name, callback in callbacks.items():
        builder.register_capability(name, callback, kind="deterministic")
    policy = DurableWaitPolicy(timeout_s=600)
    graph = WorkflowBuilder("tail-write-geometry").wait("admission", wait_policy=policy, timeout_to="expired").step("prepare")

    def group(name, *, items, capability, ready_to):
        graph.fanout(name, capability=capability, item_gate="accept", items_key=items, max_parallel=1)
        graph.branch(name+"-route", {"pending": name+"-wait", "ready": ready_to}, decider="ready")
        graph.wait(name+"-wait", capability="admission", wait_policy=policy, timeout_to="expired")
        graph.branch(name+"-continue", {"continue": name}, decider="continue", bounds={"continue": 1})

    group("locals", items="prepare.units", capability="identity", ready_to="portfolio-input")
    graph.step("portfolio-input", input_key="locals")
    group("portfolio", items="portfolio-input.units", capability="identity", ready_to="merge")
    graph.step("merge", input_key="portfolio").step("truth", capability="identity")
    graph.step("report-input")
    group("reports", items="report-input.jobs", capability="publish", ready_to="complete")
    graph.step("complete", input_key="reports").step("expired")
    definition = graph.build()
    builder.register_workflow(definition)
    engine = builder.build()
    waiting = await engine.run(definition.workflow_id, {}, goal=WorkflowGoal(
        goal_id="geometry-goal", workflow_type=definition.workflow_id,
        objective="count successful control and accepted-item checkpoints", metadata={"run_id": "geometry-run"},
    ))
    assert waiting.status == "requires_user_input", waiting.error
    delivered = await engine.deliver_wait_event(waiting.wait_handle, WaitEvent(kind="signal", event_id="continue", payload={"continue": True}))
    assert delivered.kind == "executed" and delivered.run_result.status == "completed", delivered
    assert len(published) == 1
    rows = raw.list("geometry-run")
    start = next(i for i, row in enumerate(rows) if row.data["cursor"] == {"node_id": "prepare", "position": "after"})
    assert len(rows) - start == 37 + 2*local_items + 2*portfolio_items


@pytest.mark.parametrize("cost", ["snapshot_dumps", "unchanged_puts"])
def test_native_record_cpu_reuses_only_unchanged_content(tmp_path, monkeypatch, record_property, cost):
    """Content-free native-owner cost witness; cold readback must remain exact."""
    import time
    from ai_workflow_engine import MachineSnapshot
    from ai_workflow_engine.engine.checkpoints import CompiledProgressJournal

    measurements = {"put_calls": 0, "snapshot_dump_modes": []}

    class MeasuredStore(JsonlCheckpointStore):
        def put_value(self, workflow_id, value):
            measurements["put_calls"] += 1
            return super().put_value(workflow_id, value)

    original_dump = MachineSnapshot.model_dump

    def measured_dump(self, *args, **kwargs):
        measurements["snapshot_dump_modes"].append(kwargs.get("mode", "python"))
        return original_dump(self, *args, **kwargs)

    monkeypatch.setattr(MachineSnapshot, "model_dump", measured_dump)
    definition, snapshot = _native_cpu_fixture()
    path = tmp_path / "progress.jsonl"
    journal = CompiledProgressJournal(MeasuredStore(path))
    journal.record(definition, snapshot)
    measurements["put_calls"] = 0
    measurements["snapshot_dump_modes"].clear()
    started_wall, started_cpu = time.perf_counter(), time.process_time()
    journal.record(definition, snapshot)
    measured = {
        **measurements,
        "snapshot_dump_modes": list(measurements["snapshot_dump_modes"]),
        "warm_wall_s": time.perf_counter() - started_wall,
        "warm_cpu_s": time.process_time() - started_cpu,
        "unique_fact_bytes": len(json.dumps(snapshot.payload).encode()),
    }
    print("native_record_cpu_stats", json.dumps(measured, sort_keys=True))
    record_property("native_record_cpu_stats", json.dumps(measured, sort_keys=True))
    # The cache may reduce construction work, never become recovery authority.
    cold = CompiledProgressJournal(JsonlCheckpointStore(path)).load("cpu-run")
    assert cold.step_index == 1
    assert json.loads(cold.data["snapshot_json"]) == snapshot.model_dump(mode="json")
    if cost == "snapshot_dumps":
        assert len(measured["snapshot_dump_modes"]) > 1, measured
        assert set(measured["snapshot_dump_modes"]) == {"json"}, measured
    else:
        assert measured["put_calls"] == 0, measured


@pytest.mark.parametrize("shape", ["excluded", "private", "field_serializer", "annotated_serializer", "model_serializer"])
def test_native_record_cpu_preserves_python_projection_byte_refusals(tmp_path, shape):
    from typing import Annotated
    from pydantic import BaseModel, Field, PlainSerializer, PrivateAttr, field_serializer, model_serializer
    from ai_workflow_engine.engine.checkpoints import CompiledProgressJournal

    class Excluded(BaseModel):
        value: str = "safe"
        hidden: bytes = Field(default=b"not-persisted", exclude=True)

    class Private(BaseModel):
        value: str = "safe"
        _hidden: bytes = PrivateAttr(default=b"not-persisted")

    class FieldSerialized(BaseModel):
        value: str = "safe"

        @field_serializer("value")
        def serialize_value(self, value):
            return b"serializer-bytes"

    class AnnotatedSerialized(BaseModel):
        value: Annotated[str, PlainSerializer(lambda value: b"serializer-bytes")] = "safe"

    class ModelSerialized(BaseModel):
        value: str = "safe"

        @model_serializer
        def serialize_model(self):
            return {"value": b"serializer-bytes"}

    outputs = {"excluded": Excluded, "private": Private, "field_serializer": FieldSerialized,
               "annotated_serializer": AnnotatedSerialized, "model_serializer": ModelSerialized}
    definition, snapshot = _native_cpu_fixture(2)
    snapshot.node_outputs["custom"] = outputs[shape]()
    path = tmp_path / "progress.jsonl"
    journal = CompiledProgressJournal(JsonlCheckpointStore(path))
    if shape in {"excluded", "private"}:
        journal.record(definition, snapshot)
        saved = CompiledProgressJournal(JsonlCheckpointStore(path)).load("cpu-run")
        assert json.loads(saved.data["snapshot_json"])["node_outputs"]["custom"] == {"value": "safe"}
    else:
        with pytest.raises(ValueError, match="raw bytes"):
            journal.record(definition, snapshot)
        assert not path.exists()


def test_native_record_cpu_reuse_observes_in_place_changes_and_cold_integrity(tmp_path):
    from ai_workflow_engine.engine.checkpoints import CompiledProgressJournal

    definition, snapshot = _native_cpu_fixture(2)
    snapshot.node_outputs["isolated"] = {"nested": [{"count": 1}]}
    path = tmp_path / "progress.jsonl"
    store = JsonlCheckpointStore(path)
    journal = CompiledProgressJournal(store)
    journal.record(definition, snapshot)
    prior = store.latest("cpu-run").data["machine"]["node_outputs"]["isolated"]
    snapshot.node_outputs["isolated"]["nested"][0]["count"] = 2
    journal.record(definition, snapshot)
    saved = CompiledProgressJournal(JsonlCheckpointStore(path)).load("cpu-run")
    assert json.loads(saved.data["snapshot_json"])["node_outputs"]["isolated"] == {"nested": [{"count": 2}]}
    assert store.load_value("cpu-run", prior) == {"nested": [{"count": 1}]}
    # Actual cold reads still authenticate content, regardless of a warm writer cache.
    current = store.latest("cpu-run").data["machine"]["node_outputs"]["isolated"]
    body = next(path.with_name(path.name + ".values").rglob(current))
    body.write_bytes(b"{}")
    with pytest.raises(ValueError, match="integrity"):
        CompiledProgressJournal(JsonlCheckpointStore(path)).load("cpu-run")


@pytest.mark.parametrize("change", ["input", "goal", "definition", "bytes", "bytearray", "memoryview"])
def test_native_record_cpu_reuse_retains_bindings_and_refuses_unsafe_changes(tmp_path, change):
    from ai_workflow_engine.engine.checkpoints import CompiledProgressJournal

    definition, snapshot = _native_cpu_fixture(2)
    snapshot.node_outputs["isolated"] = {"nested": [{"count": 1}]}
    path = tmp_path / "progress.jsonl"
    journal = CompiledProgressJournal(JsonlCheckpointStore(path))
    journal.record(definition, snapshot)
    before = path.read_bytes()
    if change == "input":
        snapshot.node_outputs["__input__"]["facts"][0]["index"] = 999
    elif change == "goal":
        snapshot.goal.objective = "changed goal"
    elif change == "definition":
        definition = definition.model_copy(update={"workflow_id": "different-definition"})
    else:
        values = {"bytes": b"unsafe", "bytearray": bytearray(b"unsafe"),
                  "memoryview": memoryview(b"unsafe")}
        snapshot.node_outputs["isolated"]["nested"][0]["count"] = values[change]
    with pytest.raises(ValueError):
        journal.record(definition, snapshot)
    assert path.read_bytes() == before


def test_native_record_cpu_reuse_is_run_scoped_and_requires_successful_matching_put(tmp_path):
    from ai_workflow_engine.engine.checkpoints import CompiledProgressJournal

    class Port(InMemoryCheckpointStore):
        calls = 0
        fail = False
        different = False

        def put_value(self, run_id, value):
            self.calls += 1
            if self.fail:
                raise OSError("publication failed")
            digest = super().put_value(run_id, value)
            return "different-encoding" if self.different else digest

    port = Port()
    journal = CompiledProgressJournal(port)
    value = {"nested": [1, 2]}
    first = journal._put("run-a", value)
    assert journal._put("run-a", {"nested": [1, 2]}) == first
    assert port.calls == 1
    journal._put("run-b", value)
    journal._put("run-a", value)  # Switching run drops the previous run's construction cache.
    assert port.calls == 3
    port.fail = True
    with pytest.raises(OSError, match="publication failed"):
        journal._put("run-c", value)
    port.fail = False
    journal._put("run-c", value)
    assert port.calls == 5
    port.different = True
    assert journal._put("custom", value) == "different-encoding"
    assert journal._put("custom", value) == "different-encoding"
    assert port.calls == 7


@pytest.mark.asyncio
@pytest.mark.parametrize("cost", ["retained_bytes", "latest_reads", "coordinator_usage_read_bytes"])
@pytest.mark.parametrize("events_per_item", [6, 18])
async def test_native_usage_persistence_cost_does_not_repeat_unchanged_structured_state(tmp_path, monkeypatch, record_property, cost, events_per_item):
    """Scaled scalar-shape witness, real public claim/fanout/publication; no customer data."""
    import resource
    import time
    import weakref
    from datetime import datetime, timezone
    from pydantic import BaseModel
    from ai_workflow_engine import (
        DurableWaitPolicy, FileWaitCoordinator, WaitEvent, WorkflowBuilder, WorkflowEngineBuilder,
    )
    from ai_workflow_engine.usage_events import record_usage_event
    from ai_workflow_engine.engine.checkpoints import CompiledProgressJournal
    from ai_workflow_engine.executor import WorkflowExecutor

    stats = {
        "latest_reads": 0, "progress_writes": 0, "read_bytes": 0,
        "fresh_binding_reads": 0,
        "logical_write_bytes": 0, "fsync_calls": 0, "fsync_elapsed_s": 0.0,
        "peak_retained_and_temp_bytes": 0, "coordinator_read_bytes": 0,
        "coordinator_write_bytes": 0, "coordinator_usage_read_bytes": 0,
        "coordinator_usage_write_bytes": 0,
        "immutable_wait_body_bytes": 0,
        "committed_outcome_body_bytes": 0, "committed_outcome_count": 0,
    }
    private = tmp_path / "native"
    path = private / "progress.jsonl"
    run_id = "native-cost-witness"
    binding_depth = 0
    discarded_validation_snapshots = []
    progress_restorations = []
    original_binding_check = CompiledProgressJournal._validate_bindings
    original_snapshot_check = CompiledProgressJournal.validate_snapshot
    original_progress_restore = CompiledProgressJournal.restore_progress

    def measured_snapshot_check(self, *args, **kwargs):
        result = original_snapshot_check(self, *args, **kwargs)
        if sys._getframe(1).f_code is WorkflowExecutor.resume.__code__:
            discarded_validation_snapshots.append(weakref.ref(result[1]))
        return result

    def measured_binding_check(self, *args, **kwargs):
        nonlocal binding_depth
        binding_depth += 1
        try:
            return original_binding_check(self, *args, **kwargs)
        finally:
            binding_depth -= 1

    def measured_progress_restore(self, *args, **kwargs):
        result = original_progress_restore(self, *args, **kwargs)
        progress_restorations.append(True)
        return result

    monkeypatch.setattr(CompiledProgressJournal, "_validate_bindings", measured_binding_check)
    monkeypatch.setattr(CompiledProgressJournal, "validate_snapshot", measured_snapshot_check)
    monkeypatch.setattr(CompiledProgressJournal, "restore_progress", measured_progress_restore)

    class MeasuredStore(JsonlCheckpointStore):
        def latest(self, workflow_id):
            stats["latest_reads"] += 1
            if binding_depth:
                stats["fresh_binding_reads"] += 1
            return super().latest(workflow_id)

        def save(self, checkpoint):
            super().save(checkpoint)
            if checkpoint.workflow_id == run_id:
                stats["progress_writes"] += 1

    original_open = Path.open
    original_os_open, original_os_write = os.open, os.write
    original_fdopen, original_fsync, original_close = os.fdopen, os.fsync, os.close
    owned_fds = {}

    def observe_disk():
        stats["peak_retained_and_temp_bytes"] = max(
            stats["peak_retained_and_temp_bytes"],
            sum(p.stat().st_size for p in private.rglob("*") if p.is_file()),
        )

    class ObservedHandle:
        def __init__(self, handle, candidate):
            self.handle = handle
            self.coordinator = Path(candidate).name.startswith("coordinator")

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return self.handle.__exit__(*args)

        def __getattr__(self, name):
            return getattr(self.handle, name)

        def read(self, *args):
            value = self.handle.read(*args)
            size = len(value.encode() if isinstance(value, str) else value)
            stats["read_bytes"] += size
            if self.coordinator:
                stats["coordinator_read_bytes"] += size
            return value

        def __iter__(self):
            for value in self.handle:
                size = len(value.encode() if isinstance(value, str) else value)
                stats["read_bytes"] += size
                if self.coordinator:
                    stats["coordinator_read_bytes"] += size
                yield value

        def write(self, value):
            written = self.handle.write(value)
            size = len(value[:written].encode() if isinstance(value, str) else value[:written])
            stats["logical_write_bytes"] += size
            if self.coordinator:
                stats["coordinator_write_bytes"] += size
            return written

        def flush(self):
            self.handle.flush()
            observe_disk()

    def observed_open(candidate, *args, **kwargs):
        handle = original_open(candidate, *args, **kwargs)
        return ObservedHandle(handle, candidate) if candidate.is_relative_to(private) else handle

    def observed_os_open(candidate, *args, **kwargs):
        fd = original_os_open(candidate, *args, **kwargs)
        if isinstance(candidate, (str, bytes, os.PathLike)) and Path(os.fsdecode(candidate)).is_relative_to(private):
            owned_fds[fd] = candidate
        else:
            owned_fds.pop(fd, None)
        return fd

    def observed_os_write(fd, value):
        written = original_os_write(fd, value)
        if fd in owned_fds:
            stats["logical_write_bytes"] += written
            if Path(owned_fds[fd]).name.startswith("coordinator"):
                stats["coordinator_write_bytes"] += written
        return written

    def observed_fdopen(fd, *args, **kwargs):
        handle = original_fdopen(fd, *args, **kwargs)
        return ObservedHandle(handle, owned_fds[fd]) if fd in owned_fds else handle

    def observed_fsync(fd):
        started = time.perf_counter()
        result = original_fsync(fd)
        if fd in owned_fds:
            stats["fsync_calls"] += 1
            stats["fsync_elapsed_s"] += time.perf_counter() - started
            observe_disk()
        return result

    def observed_close(fd):
        owned_fds.pop(fd, None)
        return original_close(fd)

    monkeypatch.setattr(Path, "open", observed_open)
    monkeypatch.setattr(os, "open", observed_os_open)
    monkeypatch.setattr(os, "write", observed_os_write)
    monkeypatch.setattr(os, "fdopen", observed_fdopen)
    monkeypatch.setattr(os, "fsync", observed_fsync)
    monkeypatch.setattr(os, "close", observed_close)
    now = lambda: datetime(2026, 10, 17, 12, tzinfo=timezone.utc)
    coordinator = FileWaitCoordinator(private, clock=now)
    original_register = coordinator.register
    registrations = set()

    async def measured_register(record, snapshot_json, definition_json):
        receipt = await original_register(record, snapshot_json, definition_json)
        if receipt.registration_id not in registrations:
            registrations.add(receipt.registration_id)
            # The agreed exact-byte public contract retains these bodies ONCE.
            # Bound this mandatory storage from API inputs, not files discovered
            # afterward (which could hide repeated copies or crash orphans).
            stats["immutable_wait_body_bytes"] += sum(
                len(json.dumps(value, separators=(",", ":")).encode())
                for value in (snapshot_json, definition_json)
            )
        return receipt

    monkeypatch.setattr(coordinator, "register", measured_register)
    original_complete = coordinator.complete
    committed_waits = set()

    async def measured_complete(wait_id, claim, *, resolution_kind, outcome=None):
        result = await original_complete(wait_id, claim, resolution_kind=resolution_kind, outcome=outcome)
        if outcome is not None and wait_id not in committed_waits:
            committed_waits.add(wait_id)
            # Bound ONE mandatory public outcome from the accepted PORT INPUT,
            # not discovered files: repeated copies/orphans remain in retained_bytes.
            stats["committed_outcome_body_bytes"] += len(json.dumps(
                outcome.model_dump(mode="json"), separators=(",", ":"), allow_nan=False).encode())
            stats["committed_outcome_count"] += 1
        return result

    monkeypatch.setattr(coordinator, "complete", measured_complete)
    raw = MeasuredStore(path)
    builder = WorkflowEngineBuilder().with_wait_coordinator(coordinator, clock=now)
    builder.with_checkpoint_store(coordinator.checkpoint_store(raw))

    class Gate(BaseModel):
        status: str
        data: dict

    source = "synthetic structured input; " * 4096
    prepared = source + "synthetic prepared result; " * 2048
    published = []
    builder.register_capability("admission", lambda c, p: Gate(
        status="answered" if c.metadata.get("resume_event") else "pending", data=p,
    ), kind="human")
    builder.register_capability("prepare", lambda c, p: {"prepared": prepared, "items": ["A", "B", "C"]})
    builder.register_capability("midrun_admission", lambda c, p: Gate(
        status="answered" if (c.metadata.get("resume_event") or {}).get("continue_midrun") else "pending", data=p,
    ), kind="human")

    def assess(context, identity):
        assert len(progress_restorations) == 2, "both waits must restore native execution progress"
        assert not discarded_validation_snapshots, (
            "executor rebuilt an unused full validation snapshot instead of progress-only restoration"
        )
        before_read = stats["coordinator_read_bytes"]
        before_write = stats["coordinator_write_bytes"]
        for index in range(events_per_item):
            record_usage_event(WorkflowUsageEvent(
                event_id=f"{identity}-{index}", node="assess", provider="deterministic-fixture",
                model="fixture", operation="chat", total_tokens=1, estimated_usd=0.001,
            ))
        stats["coordinator_usage_read_bytes"] += stats["coordinator_read_bytes"] - before_read
        stats["coordinator_usage_write_bytes"] += stats["coordinator_write_bytes"] - before_write
        return {"id": identity, "proof": identity * 4096}

    builder.register_capability_spec(CapabilitySpec(
        name="assess", kind="external", recovery="safe_retry", metered=True,
    ), assess)
    builder.register_capability("accept_item", lambda c, p: "accept", kind="deterministic")
    builder.register_capability("publish", lambda c, p: published.append(p) or {"ids": [x["id"] for x in p]})
    builder.register_capability("expired", lambda c, p: {"expired": True})
    builder.register_workflow(WorkflowBuilder("native-cost").wait(
        "admission", wait_policy=DurableWaitPolicy(timeout_s=600), timeout_to="expired",
    ).step("prepare").wait(
        "midrun_admission", wait_policy=DurableWaitPolicy(timeout_s=600), timeout_to="expired",
    ).fanout(
        "reviews", capability="assess", item_gate="accept_item", items_key="prepare.items", max_parallel=1,
    ).step("publish").step("expired").build())
    engine = builder.build()
    started = time.perf_counter()
    waiting = await engine.run("native-cost", {"source": source}, goal=WorkflowGoal(
        goal_id="same-goal", workflow_type="native-cost", objective="bounded native cost witness",
        metadata={"run_id": run_id},
    ))
    outcome = await engine.deliver_wait_event(waiting.wait_handle, WaitEvent(
        kind="signal", event_id="continue", payload={"continue": True},
    ))
    assert outcome.kind == "executed" and outcome.run_result.status == "requires_user_input"
    assert not published
    outcome = await engine.deliver_wait_event(outcome.run_result.wait_handle, WaitEvent(
        kind="signal", event_id="continue-midrun", payload={"continue_midrun": True},
    ))
    assert outcome.kind == "executed" and outcome.run_result.status == "completed", outcome.run_result.error
    assert len(published) == 1 and [row["id"] for row in published[0]] == ["A", "B", "C"]
    assert [row["proof"] for row in published[0]] == [identity * 4096 for identity in "ABC"]
    event_count = 3 * events_per_item
    assert len(outcome.run_result.usage.events) == event_count
    assert stats["committed_outcome_count"] == 2
    stats.update(
        retained_bytes=sum(p.stat().st_size for p in private.rglob("*") if p.is_file()),
        journal_bytes=path.stat().st_size, elapsed_s=round(time.perf_counter() - started, 4),
        process_peak_rss_kib=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss,
        unique_structured_bytes=len(source.encode()) + len(prepared.encode()) + 3 * 4096,
        usage_event_count=event_count,
    )
    # Structural regression budgets, NOT product/spend/observer limits. Every
    # actual fact/output stays checked above; no smaller useful workload is used.
    budget = {
        "retained_bytes": stats["immutable_wait_body_bytes"] + stats["committed_outcome_body_bytes"] + 8 * stats["unique_structured_bytes"] + event_count * 8192,
        "latest_reads": stats["progress_writes"] + 24,
        "coordinator_usage_read_bytes": event_count * 16384,
    }[cost]
    # Two waits each cross capture, pre-claim preflight, post-claim recovery and
    # executor restoration. Keep all raw reads/bytes above, bound those eight
    # required fresh-revision reads at their shared binding owner. Slot-based
    # registration/recovery no longer passes through validate_loaded_snapshot.
    # separately, and retain the old construction/write budget unchanged. This
    # cannot hide a repeated read inside validation: either extra or missing
    # checks fail the exact freshness count.
    assert stats["fresh_binding_reads"] == 2 * 4, stats
    checked_cost = stats[cost] - stats["fresh_binding_reads"] if cost == "latest_reads" else stats[cost]
    measured = {"cost": cost, "budget": budget, "checked_cost": checked_cost, **stats}
    print("native_cost_stats", json.dumps(measured, sort_keys=True))
    record_property("native_cost_stats", json.dumps(measured, sort_keys=True))
    assert checked_cost <= budget, json.dumps(measured, sort_keys=True)


@pytest.mark.parametrize("kind", ["memory", "file"])
def test_checkpoint_immutable_values_are_lossless_namespaced_and_byte_free(tmp_path, kind):
    store = InMemoryCheckpointStore() if kind == "memory" else JsonlCheckpointStore(tmp_path / "history.jsonl")
    value = {"__ref__": {"digest": "ordinary user data"}, "unicode": "Тест €", "nested": [None, 4, True]}
    digest = store.put_value("run-one", value)
    assert store.put_value("run-one", value) == digest
    assert store.load_value("run-one", digest) == value
    assert list(store.load_value("run-one", digest)) == list(value)
    with pytest.raises((KeyError, OSError, ValueError)):
        store.load_value("run-two", digest)
    with pytest.raises(ValueError, match="raw bytes"):
        store.put_value("run-one", {"raw": b"not durable JSON"})
    restored = store.load_value("run-one", digest)
    restored["nested"].append("caller mutation")
    assert store.load_value("run-one", digest) == value
    if kind == "file":
        assert not (tmp_path / "history.jsonl").exists(), "orphan facts alone are not accepted progress"
        assert JsonlCheckpointStore(tmp_path / "history.jsonl").load_value("run-one", digest) == value
        assert len(list((tmp_path / "history.jsonl.values").rglob(digest))) == 1


def test_jsonl_latest_reads_large_utf8_rows_and_interleaved_runs_in_a_fresh_process(tmp_path):
    import json
    import subprocess
    import sys

    path = tmp_path / "history.jsonl"
    store = JsonlCheckpointStore(path)
    for run_id, index in [("one", 0), ("two", 0), ("one", 1), ("two", 1)]:
        store.save(WorkflowCheckpoint(
            workflow_id=run_id, workflow_type="fixture", session_id=run_id,
            step_index=index, data={"unicode": "synthetic €; " * 12000},
        ))
    script = (
        "import json,sys; from ai_workflow_engine import JsonlCheckpointStore; "
        "s=JsonlCheckpointStore(sys.argv[1]); "
        "print(json.dumps([s.latest('one').step_index, s.latest('two').step_index, "
        "s.latest('missing'), len(s.list('one')), len(s.latest('one').data['unicode'])]))"
    )
    result = json.loads(subprocess.check_output([sys.executable, "-c", script, str(path)], text=True))
    assert result == [1, 1, None, 2, len("synthetic €; " * 12000)]


@pytest.mark.parametrize("bad_tail", [b'{"workflow_id":', b"{}\n", b"\xff\n"])
def test_jsonl_latest_never_falls_back_past_a_corrupt_newer_row(tmp_path, bad_tail):
    path = tmp_path / "history.jsonl"
    store = JsonlCheckpointStore(path)
    store.save(WorkflowCheckpoint(workflow_id="one", workflow_type="fixture", session_id="one"))
    with path.open("ab") as output:
        output.write(bad_tail)
    with pytest.raises(ValueError):
        JsonlCheckpointStore(path).latest("one")
    with pytest.raises(ValueError):
        JsonlCheckpointStore(path).list("one")


def test_jsonl_latest_validates_current_state_while_list_still_validates_history(tmp_path):
    path = tmp_path / "history.jsonl"
    path.write_bytes(b"invalid older history\n")
    store = JsonlCheckpointStore(path)
    checkpoint = WorkflowCheckpoint(workflow_id="one", workflow_type="fixture", session_id="one")
    store.save(checkpoint)
    assert JsonlCheckpointStore(path).latest("one") == checkpoint
    with pytest.raises(ValueError):
        JsonlCheckpointStore(path).list("one")


def test_checkpoint_stores_reject_raw_bytes_and_keep_latest():
    store = InMemoryCheckpointStore()
    first = WorkflowCheckpoint(
        workflow_id="wf-1",
        workflow_type="inventory",
        session_id=SessionState().session_id,
        step_index=1,
        data={"evidence_ref": "file:///frame.jpg"},
    )
    second = first.model_copy(update={"step_index": 2, "status": "completed"})

    store.save(first)
    store.save(second)

    assert store.latest("wf-1").step_index == 2
    assert [checkpoint.step_index for checkpoint in store.list("wf-1")] == [1, 2]
    with pytest.raises(ValueError, match="raw bytes"):
        assert_checkpoint_payload_safe({"frame": b"not-state"})


def test_checkpoint_guard_rejects_nested_transport_payload_shapes():
    from dataclasses import dataclass

    from ai_workflow_engine.transport_models import ImageInput

    @dataclass
    class DataclassState:
        raw: bytes

    class TaggedDict(dict):
        pass

    tagged = TaggedDict({"safe": True})
    tagged.raw = b"hidden"

    class TaggedInt(int):
        pass

    number = TaggedInt(7)
    number.raw = b"hidden"

    class Opaque:
        pass

    unsafe_payloads = [
        {b"raw-key": "value"},
        {"state": DataclassState(b"raw")},
        {"state": tagged},
        {"state": number},
        {"state": ImageInput(source="base64", data="aGk=", media_type="image/png")},
        {"state": Opaque()},
    ]

    for payload in unsafe_payloads:
        with pytest.raises(ValueError, match="checkpoint data"):
            assert_checkpoint_payload_safe(payload)

    assert_checkpoint_payload_safe(
        {
            "state": {
                "evidence": EvidenceRef(ref_id="frame-1", role="frame", uri="evidence://frame-1"),
                "status": "ok",
                "items": [1, 2, 3],
            }
        }
    )


async def test_human_clarification_capability_pauses_supervisor_loop_until_answer():
    clarification_id = "location-choice"

    class Planner:
        async def plan(self, _context, history, _decisions):
            if not history:
                return WorkflowStepDecision(
                    action="invoke",
                    capability_name="ask_user",
                    payload=HumanClarificationRequest(
                        clarification_id=clarification_id,
                        question="Which cabinet is this?",
                        options=[
                            ClarificationOption(label="Living room", value="living_room"),
                            ClarificationOption(label="Kitchen", value="kitchen"),
                        ],
                    ),
                    rationale="Need location before writing inventory.",
                )
            return WorkflowStepDecision(action="finish", payload=history[-1].output)

    channel = InMemoryHumanClarificationChannel()
    registry = CapabilityRegistry()
    ask_user = HumanClarificationCapability(channel)
    registry.register(ask_user.spec, ask_user)
    trace = InMemoryTraceSink()
    runtime = CapabilityRuntime(registry, trace)
    profile = WorkflowProfile(
        workflow_type="inventory",
        safety=SafetyPolicy(allowed_side_effects=["notification"]),
    )
    plan = RuntimePlanCompiler().compile(profile, registry)
    goal = WorkflowGoal(workflow_type="inventory", objective="identify object location")

    waiting = await WorkflowLoopController(runtime, Planner(), max_steps=3).run(
        capability_context_for_goal(goal, plan=plan)
    )

    assert waiting.status == "waiting"
    assert channel.pending[clarification_id].question == "Which cabinet is this?"
    assert waiting.output.status == "pending"
    assert any(event.node == "ask_user" and event.decision == "partial" for event in trace.events)

    channel.submit_answer(clarification_id, "living_room", answer_text="Living room")
    answered = await runtime.invoke(
        "ask_user",
        HumanClarificationRequest(clarification_id=clarification_id, question="Which cabinet is this?"),
        capability_context_for_goal(goal, plan=plan),
        attempt=2,
    )

    assert answered.status == "accepted"
    assert answered.output.status == "answered"
    assert answered.output.value == "living_room"


async def test_human_clarification_capability_can_continue_with_provisional_value():
    channel = InMemoryHumanClarificationChannel()
    registry = CapabilityRegistry()
    ask_user = HumanClarificationCapability(channel)
    registry.register(ask_user.spec, ask_user)
    runtime = CapabilityRuntime(registry, InMemoryTraceSink())
    profile = WorkflowProfile(
        workflow_type="calendar",
        safety=SafetyPolicy(allowed_side_effects=["notification"]),
    )
    plan = RuntimePlanCompiler().compile(profile, registry)
    goal = WorkflowGoal(workflow_type="calendar", objective="build schedule")

    result = await runtime.invoke(
        "ask_user",
        {
            "question": "What is today's energy level?",
            "clarification_id": "energy",
            "default_value": "medium",
            "continue_without_answer": True,
        },
        capability_context_for_goal(goal, plan=plan),
    )

    assert result.status == "accepted"
    assert result.output.status == "provisional"
    assert result.output.value == "medium"
    assert result.metadata["provisional"] is True
    assert channel.pending == {}


async def test_human_clarification_capability_respects_notification_safety_gate():
    channel = InMemoryHumanClarificationChannel()
    registry = CapabilityRegistry()
    ask_user = HumanClarificationCapability(channel)
    registry.register(ask_user.spec, ask_user)
    runtime = CapabilityRuntime(registry, InMemoryTraceSink())
    profile = WorkflowProfile(
        workflow_type="restricted",
        safety=SafetyPolicy(allowed_side_effects=["read_only"]),
    )
    plan = RuntimePlanCompiler().compile(profile, registry)
    goal = WorkflowGoal(workflow_type="restricted", objective="no outbound messages")

    result = await runtime.invoke(
        "ask_user",
        {"question": "Can I send a message?", "clarification_id": "policy"},
        capability_context_for_goal(goal, plan=plan),
    )

    assert result.status == "rejected"
    assert result.metadata["denied_side_effects"] == ["notification"]
    assert channel.pending == {}


async def test_agent_capability_runs_allowed_tool_and_finishes_with_structured_result():
    class Planner:
        async def next_step(self, _context, _request, history):
            if not history:
                return AgentStepDecision(
                    action="tool",
                    tool_name="inspect_page",
                    payload={"url": "https://example.test"},
                    rationale="Gather page evidence.",
                )
            return AgentStepDecision(
                action="finish",
                output={"finding_count": 1, "url": history[-1].output["url"]},
                rationale="Evidence collected.",
            )

    registry = CapabilityRegistry()
    registry.register(
        CapabilitySpec(name="inspect_page", kind="tool", side_effects=["read_only"]),
        lambda _context, payload: {"url": payload["url"], "evidence": "screenshot-ref"},
    )
    trace = InMemoryTraceSink()
    runtime = CapabilityRuntime(registry, trace)
    agent = AgentCapability(Planner(), runtime, name="browser_agent")
    registry.register(agent.spec, agent)
    profile = WorkflowProfile(
        workflow_type="qa",
        limits=RuntimeLimits(max_steps=4),
        safety=SafetyPolicy(allowed_side_effects=["read_only"]),
    )
    plan = RuntimePlanCompiler().compile(profile, registry)
    goal = WorkflowGoal(workflow_type="qa", objective="audit page")

    result = await runtime.invoke(
        "browser_agent",
        AgentRunRequest(
            prompt="Check page accessibility",
            allowed_tools=["inspect_page"],
            max_steps=3,
            subscription_mode=True,
        ),
        capability_context_for_goal(goal, plan=plan),
    )

    assert result.status == "accepted"
    assert result.output.status == "completed"
    assert result.output.subscription_call is True
    assert result.output.estimated_metered_usd == 0.0
    assert result.output.steps[0].call.tool_name == "inspect_page"
    assert result.output.output == {"finding_count": 1, "url": "https://example.test"}
    assert any(event.node == "browser_agent" and event.decision == "tool" for event in trace.events)


async def test_agent_capability_denies_unlisted_tool_before_handler_call():
    called = False

    class Planner:
        async def next_step(self, _context, _request, _history):
            return AgentStepDecision(action="tool", tool_name="delete_data", payload={})

    def destructive_tool(_context, payload):
        nonlocal called
        called = True
        return payload

    registry = CapabilityRegistry()
    registry.register(
        CapabilitySpec(name="delete_data", kind="tool", side_effects=["destructive"]),
        destructive_tool,
    )
    trace = InMemoryTraceSink()
    runtime = CapabilityRuntime(registry, trace)
    agent = AgentCapability(Planner(), runtime, name="guarded_agent")
    registry.register(agent.spec, agent)
    profile = WorkflowProfile(
        workflow_type="safe_agent",
        safety=SafetyPolicy(allowed_side_effects=["destructive"]),
    )
    plan = RuntimePlanCompiler().compile(profile, registry)
    goal = WorkflowGoal(workflow_type="safe_agent", objective="prove tool allow-list")

    result = await runtime.invoke(
        "guarded_agent",
        {"prompt": "Try a forbidden tool", "allowed_tools": ["inspect_page"]},
        capability_context_for_goal(goal, plan=plan),
    )

    assert result.status == "rejected"
    assert called is False
    assert result.metadata["denied_tool"] == "delete_data"
    assert any(event.node == "guarded_agent" and event.decision == "rejected" for event in trace.events)


async def test_agent_capability_truncates_on_step_limit_and_keeps_tool_history():
    class Planner:
        async def next_step(self, _context, _request, history):
            return AgentStepDecision(
                action="tool",
                tool_name="sample_frame",
                payload={"index": len(history)},
            )

    registry = CapabilityRegistry()
    registry.register(
        CapabilitySpec(name="sample_frame", kind="tool", side_effects=["read_only"]),
        lambda _context, payload: {"sampled": payload["index"]},
    )
    runtime = CapabilityRuntime(registry, InMemoryTraceSink())
    agent = AgentCapability(Planner(), runtime, name="video_agent")
    registry.register(agent.spec, agent)
    profile = WorkflowProfile(
        workflow_type="video",
        limits=RuntimeLimits(max_steps=1),
        safety=SafetyPolicy(allowed_side_effects=["read_only"]),
    )
    plan = RuntimePlanCompiler().compile(profile, registry)
    goal = WorkflowGoal(workflow_type="video", objective="inventory drawer")

    result = await runtime.invoke(
        "video_agent",
        {"prompt": "Sample useful frames", "allowed_tools": ["sample_frame"], "max_steps": 5},
        capability_context_for_goal(goal, plan=plan),
    )

    assert result.status == "partial"
    assert result.output.status == "truncated"
    assert result.output.steps[0].output == {"sampled": 0}
    assert "step limit exhausted" in result.error


async def test_external_process_capability_salvages_timeout_output():
    registry = CapabilityRegistry()
    registry.register(
        CapabilitySpec(name="external_worker", kind="external"),
        ExternalProcessCapability(),
    )
    runtime = CapabilityRuntime(registry, InMemoryTraceSink())
    goal = WorkflowGoal(workflow_type="external", objective="run worker")

    result = await runtime.invoke(
        "external_worker",
        ExternalProcessRequest(
            command=[
                sys.executable,
                "-c",
                "import time; print('started', flush=True); time.sleep(2)",
            ],
            timeout_s=0.2,
        ),
        capability_context_for_goal(goal),
    )

    assert result.status == "partial"
    assert "timed out" in result.error
    assert "started" in result.output["stdout"]


async def test_external_process_capability_delivers_stdin_data():
    result = await ExternalProcessCapability()(
        capability_context_for_goal(WorkflowGoal(workflow_type="external", objective="pipe stdin")),
        ExternalProcessRequest(
            command=[
                sys.executable,
                "-c",
                "import sys; print(sys.stdin.read().upper(), end='')",
            ],
            stdin_data="hello stdin",
        ),
    )

    assert result.status == "accepted"
    assert result.output["stdout"] == "HELLO STDIN"
    assert result.output["result"] == "HELLO STDIN"


async def test_external_process_capability_reads_result_file_when_present(tmp_path):
    result_file = tmp_path / "last-message.txt"
    result = await ExternalProcessCapability()(
        capability_context_for_goal(WorkflowGoal(workflow_type="external", objective="read result file")),
        ExternalProcessRequest(
            command=[
                sys.executable,
                "-c",
                "from pathlib import Path; Path('last-message.txt').write_text('from file'); print('stdout fallback')",
            ],
            cwd=str(tmp_path),
            result_file="last-message.txt",
        ),
    )

    assert result.status == "accepted"
    assert result.output["stdout"].strip() == "stdout fallback"
    assert result.output["result"] == "from file"
    assert result_file.read_text() == "from file"


async def test_external_process_capability_terminates_then_grace_kills_stubborn_child(tmp_path):
    term_marker = tmp_path / "terminated.txt"
    script = (
        "import signal, sys, time\n"
        "from pathlib import Path\n"
        "marker = Path(sys.argv[1])\n"
        "def on_term(_signum, _frame):\n"
        "    marker.write_text('terminated')\n"
        "    time.sleep(5)\n"
        "signal.signal(signal.SIGTERM, on_term)\n"
        "print('ready', flush=True)\n"
        "time.sleep(10)\n"
    )

    result = await ExternalProcessCapability()(
        capability_context_for_goal(WorkflowGoal(workflow_type="external", objective="grace kill")),
        ExternalProcessRequest(
            command=[sys.executable, "-c", script, str(term_marker)],
            timeout_s=0.3,
            kill_grace_s=0.1,
        ),
    )

    assert result.status == "partial"
    assert result.metadata["killed_after_grace"] is True
    assert term_marker.read_text() == "terminated"
    assert "ready" in result.output["stdout"]


@pytest.mark.skipif(os.name != "posix", reason="process-group ownership is POSIX-specific")
async def test_external_process_timeout_stops_the_owned_descendant_tree(tmp_path):
    marker = tmp_path / "descendant-survived.txt"
    child = (
        "import sys,time; from pathlib import Path; "
        "time.sleep(0.5); Path(sys.argv[1]).write_text('survived')"
    )
    parent = (
        "import subprocess,sys,time; "
        "subprocess.Popen([sys.executable, '-c', sys.argv[1], sys.argv[2]]); "
        "print('spawned', flush=True); time.sleep(30)"
    )

    result = await ExternalProcessCapability()(
        capability_context_for_goal(
            WorkflowGoal(workflow_type="external", objective="own process tree")
        ),
        ExternalProcessRequest(
            command=[sys.executable, "-c", parent, child, str(marker)],
            timeout_s=0.1,
            kill_grace_s=0.05,
        ),
    )
    await asyncio.sleep(0.6)

    assert result.status == "partial"
    assert "spawned" in result.output["stdout"]
    assert not marker.exists(), "a descendant escaped the process-backed execution window"


async def test_external_process_timeout_also_bounds_stdin_delivery():
    """A child that never reads stdin must not strand the process owner in pipe drain."""

    operation = ExternalProcessCapability()(
        capability_context_for_goal(
            WorkflowGoal(workflow_type="external", objective="bound stdin")
        ),
        ExternalProcessRequest(
            command=[sys.executable, "-c", "import time; time.sleep(30)"],
            stdin_data="x" * 2_000_000,
            timeout_s=0.1,
            kill_grace_s=0.05,
        ),
    )
    result = await asyncio.wait_for(operation, timeout=1.0)

    assert result.status == "partial"
    assert "timed out" in result.error


async def test_external_process_early_exit_during_large_stdin_preserves_child_settlement():
    """A child may reject its request before consuming a pipe-sized stdin payload.

    Closing the writer can then raise ``BrokenPipeError`` from ``wait_closed()`` even when
    ``drain()`` was already guarded. That transport detail must not replace the process's real
    exit status and bounded stderr diagnostics.
    """

    script = (
        "import sys; "
        "sys.stderr.write('request rejected before stdin\\n'); "
        "sys.stderr.flush(); "
        "raise SystemExit(2)"
    )
    result = await ExternalProcessCapability()(
        capability_context_for_goal(
            WorkflowGoal(workflow_type="external", objective="preserve early exit truth")
        ),
        ExternalProcessRequest(
            command=[sys.executable, "-c", script],
            stdin_data="x" * 2_000_000,
            timeout_s=5,
        ),
    )

    assert result.status == "failed"
    assert result.error == "external process exited 2"
    assert result.output["returncode"] == 2
    assert result.output["stderr"] == "request rejected before stdin\n"


async def test_external_process_stdin_close_suppresses_a_late_broken_pipe():
    """macOS may raise from wait_closed after drain already succeeded; Linux often does not."""

    class BrokenOnClose:
        def __init__(self) -> None:
            self.payload = b""
            self.closed = False

        def write(self, payload: bytes) -> None:
            self.payload = payload

        async def drain(self) -> None:
            return None

        def close(self) -> None:
            self.closed = True

        async def wait_closed(self) -> None:
            raise BrokenPipeError("child exited before stdin settlement")

    stdin = BrokenOnClose()
    await ExternalProcessCapability._write_stdin(SimpleNamespace(stdin=stdin), "payload")

    assert stdin.payload == b"payload"
    assert stdin.closed is True


async def test_external_process_capability_handles_long_single_line_stdout_and_stderr():
    # Regression (G-0.1): readline() raised LimitOverrunError -> ValueError on any single
    # line beyond asyncio's 64KiB stream limit — CLI workers emit huge one-line JSON.
    payload_len = 200_000
    script = (
        "import sys\n"
        f"sys.stdout.write('o' * {payload_len})\n"
        f"sys.stderr.write('e' * {payload_len})\n"
    )

    result = await ExternalProcessCapability()(
        capability_context_for_goal(WorkflowGoal(workflow_type="external", objective="long single lines")),
        ExternalProcessRequest(command=[sys.executable, "-c", script], timeout_s=30),
    )

    assert result.status == "accepted"
    assert len(result.output["stdout"]) == payload_len
    assert set(result.output["stdout"]) == {"o"}
    assert len(result.output["stderr"]) == payload_len
    assert set(result.output["stderr"]) == {"e"}


async def test_external_process_timeout_salvage_survives_long_single_line():
    # Regression (G-0.1): the timeout-salvage path must also survive a giant no-newline
    # payload — pre-fix the reader task crashed before the timeout branch could salvage.
    payload_len = 150_000
    script = (
        "import sys, time\n"
        f"sys.stdout.write('x' * {payload_len})\n"
        "sys.stdout.flush()\n"
        "time.sleep(5)\n"
    )

    result = await ExternalProcessCapability()(
        capability_context_for_goal(WorkflowGoal(workflow_type="external", objective="salvage long line")),
        ExternalProcessRequest(command=[sys.executable, "-c", script], timeout_s=0.5),
    )

    assert result.status == "partial"
    assert "timed out" in result.error
    assert len(result.output["stdout"]) == payload_len
    assert set(result.output["stdout"]) == {"x"}


async def test_external_adapter_capability_writes_idempotently():
    registry = CapabilityRegistry()
    registry.register(
        CapabilitySpec(
            name="write_inventory",
            kind="external",
            input_model=ExternalWriteRequest,
            output_model=ExternalWriteResult,
            side_effects=["domain_write"],
        ),
        ExternalAdapterCapability(),
    )
    runtime = CapabilityRuntime(registry, InMemoryTraceSink())
    goal = WorkflowGoal(workflow_type="inventory", objective="write observation")
    payload = ExternalWriteRequest(
        target="home_inventory",
        operation="upsert_item",
        idempotency_key="cabinet-1-glue",
        payload={"item": "glue", "location": "living room closet"},
        evidence_refs=[
            EvidenceRef(role="contents_frame", uri="file:///frame.jpg", media_type="image/jpeg")
        ],
        privacy_level="internal",
    )

    first = await runtime.invoke("write_inventory", payload, capability_context_for_goal(goal))
    second = await runtime.invoke("write_inventory", payload, capability_context_for_goal(goal), attempt=2)

    assert first.status == "accepted"
    assert first.output.status == "created"
    assert first.output.metadata["evidence_count"] == 1
    assert second.status == "accepted"
    assert second.output.status == "duplicate"
    assert second.output.external_id == first.output.external_id


async def test_external_adapter_capability_rejects_secret_payload_without_secure_sink():
    registry = CapabilityRegistry()
    registry.register(
        CapabilitySpec(name="write_sensitive", kind="external", input_model=ExternalWriteRequest),
        ExternalAdapterCapability(),
    )
    runtime = CapabilityRuntime(registry, InMemoryTraceSink())
    goal = WorkflowGoal(workflow_type="security", objective="write secret")

    result = await runtime.invoke(
        "write_sensitive",
        {
            "target": "crm",
            "operation": "upsert",
            "idempotency_key": "secret-1",
            "payload": {"token": "should-not-enter-default-sink"},
            "privacy_level": "secret",
        },
        capability_context_for_goal(goal),
    )

    assert result.status == "rejected"
    assert "secure adapter" in result.error


async def test_jsonl_external_write_sink_records_machine_readable_audit(tmp_path):
    trace_path = tmp_path / "external" / "writes.jsonl"
    registry = CapabilityRegistry()
    registry.register(
        CapabilitySpec(
            name="write_report",
            kind="external",
            input_model=ExternalWriteRequest,
            output_model=ExternalWriteResult,
        ),
        ExternalAdapterCapability(JsonlExternalWriteSink(trace_path)),
    )
    runtime = CapabilityRuntime(registry, InMemoryTraceSink())
    goal = WorkflowGoal(workflow_type="qa", objective="write report")

    result = await runtime.invoke(
        "write_report",
        {
            "target": "mageqa_report_store",
            "operation": "append_finding",
            "idempotency_key": "finding-1",
            "payload": {"severity": "high"},
            "privacy_level": "confidential",
        },
        capability_context_for_goal(goal),
    )

    line = json.loads(trace_path.read_text().splitlines()[0])
    assert result.status == "accepted"
    assert line["request"]["target"] == "mageqa_report_store"
    assert line["result"]["status"] == "created"


def test_workflow_scheduler_drop_stale_and_single_flight_cancel():
    scheduler = WorkflowScheduler(clock=lambda: 100.0)

    stale = scheduler.submit(
        key="camera-1",
        run_id="old",
        payload={},
        policy=SchedulingPolicy(mode="drop_stale", stale_after_s=10),
        created_at=80.0,
    )
    first = scheduler.submit(
        key="camera-1",
        run_id="r1",
        payload={},
        policy=SchedulingPolicy(mode="single_flight_cancel"),
    )
    second = scheduler.submit(
        key="camera-1",
        run_id="r2",
        payload={},
        policy=SchedulingPolicy(mode="single_flight_cancel"),
    )

    assert stale.action == "drop"
    assert stale.reason == "stale"
    assert first.action == "accept"
    assert second.action == "cancel_previous"
    assert "r1" in second.reason
    assert scheduler.active_run_id("camera-1") == "r1"
    promoted = scheduler.complete(key="camera-1", run_id="r1")
    assert promoted.action == "promote"
    assert promoted.run_id == "r2"


def test_workflow_scheduler_modes_priority_coalesce_and_backend_caps():
    scheduler = WorkflowScheduler(clock=lambda: 100.0)

    fanout = scheduler.submit(
        key="audit",
        run_id="child-1",
        payload={},
        policy=SchedulingPolicy(mode="fan_out_gather"),
    )
    replay_low = scheduler.submit(
        key="replay",
        run_id="low",
        payload={},
        policy=SchedulingPolicy(mode="replay_process_all", max_queue_size=3, priority=1),
    )
    replay_high = scheduler.submit(
        key="replay",
        run_id="high",
        payload={},
        policy=SchedulingPolicy(mode="replay_process_all", max_queue_size=3, priority=10),
    )
    first_coalesce = scheduler.submit(
        key="background",
        run_id="bg-1",
        payload={"version": 1},
        policy=SchedulingPolicy(mode="coalesce"),
    )
    second_coalesce = scheduler.submit(
        key="background",
        run_id="bg-2",
        payload={"version": 2},
        policy=SchedulingPolicy(mode="coalesce"),
    )
    latest = scheduler.submit(
        key="camera-live",
        run_id="latest-1",
        payload={},
        policy=SchedulingPolicy(mode="live_latest_only"),
    )
    active = scheduler.submit(
        key="same-camera",
        run_id="active",
        payload={},
        policy=SchedulingPolicy(mode="drop_not_queue"),
    )
    dropped = scheduler.submit(
        key="same-camera",
        run_id="dropped",
        payload={},
        policy=SchedulingPolicy(mode="drop_not_queue"),
    )
    backend_first = scheduler.submit(
        key="backend-a",
        run_id="b1",
        payload={},
        policy=SchedulingPolicy(
            mode="run_immediately",
            backend_key="vision",
            max_backend_concurrency=1,
        ),
    )
    backend_second = scheduler.submit(
        key="backend-b",
        run_id="b2",
        payload={},
        policy=SchedulingPolicy(
            mode="run_immediately",
            backend_key="vision",
            max_backend_concurrency=1,
        ),
    )

    assert fanout.action == "accept"
    assert replay_low.action == "queue"
    assert replay_high.action == "queue"
    assert scheduler.queued_run_ids("replay") == ["high", "low"]
    assert first_coalesce.action == "queue"
    assert second_coalesce.action == "coalesce"
    assert scheduler.queued_run_ids("background") == ["bg-2"]
    assert latest.action == "queue_latest"
    assert scheduler.queued_run_ids("camera-live") == ["latest-1"]
    assert active.action == "accept"
    assert dropped.action == "drop"
    assert backend_first.action == "accept"
    assert backend_second.action == "drop"
    assert "concurrency limit" in backend_second.reason


def test_workflow_result_exposes_all_uncertainty_states():
    statuses = [
        "unknown",
        "uncertain",
        "partial",
        "low_confidence",
        "insufficient_evidence",
        "requires_user_input",
        "external_tool_unavailable",
    ]

    results = [
        WorkflowResult(status=status, uncertainty_reason=f"{status} reason", confidence=0.4)
        for status in statuses
    ]

    assert [result.status for result in results] == statuses
    assert all(result.uncertainty_reason for result in results)


async def test_evaluation_controller_retries_one_capability_with_criticism_then_accepts():
    class Evaluator:
        async def evaluate(self, _context, latest, _history):
            if latest.output["quality"] == "good":
                return EvaluationDecision(action="accept", rationale="quality fixed")
            return EvaluationDecision(
                action="retry_capability",
                target_capability="draft_answer",
                rationale="answer omitted important facts",
                criticism=CriticismEnvelope(
                    observed="single fact",
                    expected="all facts",
                    severity="high",
                    target_capability="draft_answer",
                    user_visible_effect="would miss study coverage",
                ),
            )

    def draft_answer(_context, payload):
        return {
            "quality": "good" if "_criticism" in payload else "bad",
            "criticism_seen": "_criticism" in payload,
        }

    registry = CapabilityRegistry()
    registry.register(CapabilitySpec(name="draft_answer", kind="deterministic"), draft_answer)
    trace = InMemoryTraceSink()
    runtime = CapabilityRuntime(registry, trace)
    profile = WorkflowProfile(
        workflow_type="quality_retry",
        limits=RuntimeLimits(max_retries=1, max_retrace=0),
    )
    plan = RuntimePlanCompiler().compile(profile, registry)
    goal = WorkflowGoal(workflow_type="quality_retry", objective="produce complete answer")

    result = await EvaluationController(runtime, Evaluator()).run(
        "draft_answer",
        {"source": "facts"},
        capability_context_for_goal(goal, plan=plan),
    )

    assert result.status == "completed"
    assert result.output["quality"] == "good"
    assert result.output["criticism_seen"] is True
    assert [item.status for item in result.capability_results] == ["accepted", "accepted"]
    assert any(
        event.node == "workflow_evaluator"
        and event.decision == "retry_capability"
        and event.metadata["criticism"]["expected"] == "all facts"
        for event in trace.events
    )


async def test_evaluation_controller_retraces_to_earlier_capability_with_criticism():
    class Evaluator:
        async def evaluate(self, _context, latest, history):
            if latest.output["coverage"] == "complete":
                return EvaluationDecision(action="accept", rationale="coverage complete")
            return EvaluationDecision(
                action="retrace_to",
                retrace_to="plan_scope",
                rationale="scenario was too narrow",
                criticism=CriticismEnvelope(
                    observed="sampled one item",
                    expected="cover every annex",
                    severity="blocking",
                    target_capability="plan_scope",
                    user_visible_effect="would omit source material",
                ),
            )

    def plan_scope(_context, payload):
        return {
            "coverage": "complete" if "_criticism" in payload else "partial",
            "source": payload["source"],
        }

    registry = CapabilityRegistry()
    registry.register(CapabilitySpec(name="plan_scope", kind="deterministic"), plan_scope)
    trace = InMemoryTraceSink()
    runtime = CapabilityRuntime(registry, trace)
    profile = WorkflowProfile(
        workflow_type="quality_retrace",
        limits=RuntimeLimits(max_retries=0, max_retrace=1),
    )
    plan = RuntimePlanCompiler().compile(profile, registry)
    goal = WorkflowGoal(workflow_type="quality_retrace", objective="cover source material")

    result = await EvaluationController(runtime, Evaluator()).run(
        "plan_scope",
        {"source": "annexes"},
        capability_context_for_goal(goal, plan=plan),
        retrace_payloads={"plan_scope": {"source": "annexes"}},
    )

    assert result.status == "completed"
    assert result.output["coverage"] == "complete"
    assert len(result.capability_results) == 2
    assert any(event.node == "workflow_evaluator" and event.decision == "retrace_to" for event in trace.events)


async def test_evaluation_controller_falls_back_or_fails_when_policy_exhausts():
    class AlwaysFallback:
        async def evaluate(self, _context, _latest, _history):
            return EvaluationDecision(
                action="fallback",
                target_capability="fallback_answer",
                rationale="primary output unusable",
                criticism=CriticismEnvelope(
                    observed="broken output",
                    expected="safe fallback",
                    target_capability="fallback_answer",
                    user_visible_effect="fallback visible to user",
                ),
            )

    class AlwaysRetry:
        async def evaluate(self, _context, _latest, _history):
            return EvaluationDecision(
                action="retry_capability",
                target_capability="primary_answer",
                rationale="retry cap reached",
            )

    registry = CapabilityRegistry()
    registry.register(CapabilitySpec(name="primary_answer", kind="deterministic"), lambda _context, payload: {"primary": payload})
    registry.register(CapabilitySpec(name="fallback_answer", kind="deterministic"), lambda _context, payload: {"fallback": payload})
    runtime = CapabilityRuntime(registry, InMemoryTraceSink())
    profile = WorkflowProfile(
        workflow_type="quality_fallback",
        limits=RuntimeLimits(max_retries=0, max_retrace=0),
    )
    plan = RuntimePlanCompiler().compile(profile, registry)
    goal = WorkflowGoal(workflow_type="quality_fallback", objective="fallback safely")
    context = capability_context_for_goal(goal, plan=plan)

    fallback = await EvaluationController(runtime, AlwaysFallback()).run(
        "primary_answer",
        {"source": "bad"},
        context,
    )
    failed = await EvaluationController(runtime, AlwaysRetry()).run(
        "primary_answer",
        {"source": "bad"},
        context,
    )

    assert fallback.status == "completed"
    assert "fallback" in fallback.output
    assert fallback.capability_results[-1].output["fallback"]["_criticism"]["expected"] == "safe fallback"
    assert failed.status == "failed"
    assert failed.error == "retry cap reached"


async def test_toy_summary_example_runs_through_public_capability_runtime():
    output, trace = await run_toy_summary("portable workflow engine")

    assert output.summary == "portable"
    assert output.word_count == 3
    assert any(event.node == "toy_summary" and event.decision == "accepted" for event in trace.events)


async def test_toy_calendar_builder_rejects_overbooked_plan_and_retraces():
    payload = CalendarBuilderInput(
        available_hours=4,
        energy_level="medium",
        focus_projects=["ppla", "health"],
        tasks=[
            CalendarTask(name="PPLA air law", hours=2, priority=5, focus_project="ppla"),
            CalendarTask(name="Workout", hours=1.5, priority=4, focus_project="health"),
            CalendarTask(name="Email cleanup", hours=2, priority=2),
            CalendarTask(name="Deep work", hours=2, priority=5, focus_project="ppla"),
        ],
    )

    plan, trace, retraced = await run_toy_calendar_builder(payload)

    assert retraced is True
    assert plan.total_hours <= payload.available_hours
    assert {"PPLA air law", "Deep work"}.issubset({task.name for task in plan.scheduled})
    assert "Email cleanup" in plan.deferred
    assert any(event.node == "evaluate_calendar" and event.decision == "rejected" for event in trace.events)


async def test_toy_site_audit_pilot_fans_out_adjudicates_and_writes_report():
    report, trace = await run_toy_site_audit_pilot(
        SiteAuditInput(
            url="https://example.test",
            rubric=["critical flows", "accessibility"],
            scenarios=["checkout form", "navigation smoke"],
        )
    )

    assert report.write_status == "created"
    assert {finding.title for finding in report.accepted_findings} == {
        "Primary form lacks visible error state",
        "Hero image has empty alt text",
    }
    assert all(finding.evidence_ref_id for finding in report.accepted_findings)
    assert any(event.node == "run_site_scenario" and event.decision == "accepted" for event in trace.events)
    assert any(event.node == "write_audit_report" and event.decision == "accepted" for event in trace.events)


async def test_toy_inventory_pilot_uses_evidence_refs_and_external_write():
    contents = EvidenceRef(
        role="contents",
        uri="frame://camera-1/latest",
        media_type="image/jpeg",
        summary="Open closet shelf with small supplies",
    )

    result, trace = await run_toy_inventory_pilot(
        InventoryPilotInput(location_hint=None, evidence_refs=[contents])
    )

    assert result.used_provisional_location is True
    assert result.write_status == "created"
    assert {observation.item for observation in result.observations} == {"glue", "USB-C cable"}
    assert all(observation.location == "unknown location" for observation in result.observations)
    assert all(observation.evidence_ref_ids == [contents.ref_id] for observation in result.observations)
    # Evidence is carried as refs, never raw bytes, all the way to the external write.
    assert "image_data" not in result.model_dump_json()
    assert any(event.node == "extract_inventory_items" and event.decision == "accepted" for event in trace.events)
    assert any(event.node == "write_inventory_observations" for event in trace.events)


async def test_workflow_runner_collects_usage_summary():
    goal = WorkflowGoal(workflow_type="test_workflow", objective="Track usage")

    result = await WorkflowRunner().run(UsageGraph(), {}, goal=goal)

    summary = result["usage_summary"]
    assert summary.text_call_count == 1
    assert summary.input_tokens == 10
    assert summary.output_tokens == 5
    assert summary.estimated_usd == 0.00003
    assert summary.events[0].request_id == "req-unit"


async def test_workflow_runner_blocks_text_calls_over_budget():
    # v0.9 clean contract: ceilings come from typed limits (engine_context), never from
    # host-config attributes; config remains a pricing/model source only.
    goal = WorkflowGoal(workflow_type="test_workflow", objective="Track usage")
    engine_context = SimpleNamespace(limits=RuntimeLimits(max_text_calls=1))

    with pytest.raises(WorkflowBudgetExceeded):
        await WorkflowRunner().run(
            UsageGraph(calls=2), {"engine_context": engine_context}, goal=goal
        )


async def test_workflow_runner_aborts_after_estimated_usd_cap_before_second_paid_call():
    goal = WorkflowGoal(workflow_type="test_workflow", objective="Prove live-spend cap")
    graph = UsageGraph(calls=2)
    engine_context = SimpleNamespace(
        limits=RuntimeLimits(
            max_text_calls=16,
            max_image_calls=1,
            max_estimated_usd=0.00002,
        )
    )

    with pytest.raises(
        WorkflowBudgetExceeded,
        match=r"\$0\.000030 > \$0\.000020",
    ):
        await WorkflowRunner().run(
            graph, {"engine_context": engine_context}, goal=goal
        )

    assert graph.llm.calls == 1


def test_default_price_table_covers_current_anki_text_model_snapshot():
    assert estimate_cost_usd(
        "gpt-5.4-mini-2026-03-17",
        "chat",
        input_tokens=1_000,
        output_tokens=100,
    ) == 0.0012


def test_estimate_cost_uses_cached_text_input_price():
    assert estimate_cost_usd(
        "gpt-5.4-mini",
        "chat",
        input_tokens=1_000,
        output_tokens=100,
        input_details={"cache_read": 800},
    ) == 0.00066


def test_estimate_cost_uses_cached_image_input_prices():
    assert estimate_cost_usd(
        "gpt-image-2",
        "image",
        input_tokens=1_200,
        output_tokens=100,
        input_details={
            "text_tokens": 200,
            "text_cached_tokens": 100,
            "image_tokens": 1_000,
            "image_cached_tokens": 600,
        },
        output_details={"image_tokens": 100},
    ) == 0.008025


def test_usage_summary_displays_cached_input_tokens():
    summary = WorkflowUsageSummary(
        events=[
            WorkflowUsageEvent(
                node="type_gate",
                operation="chat",
                input_tokens=1_000,
                output_tokens=100,
                total_tokens=1_100,
                input_token_details={"cache_read": 800},
                estimated_usd=0.00066,
            ),
            WorkflowUsageEvent(
                node="image_generation",
                operation="image",
                input_tokens=2_000,
                output_tokens=300,
                total_tokens=2_300,
                input_token_details={"text_cached_tokens": 100, "image_cached_tokens": 600},
                estimated_usd=0.0141,
            ),
        ]
    )

    text = format_usage_summary(summary)

    assert "AI usage:" in text
    assert "node" in text
    assert "cache" in text
    assert "type_gate" in text
    assert "image_generation" in text
    assert "txt" in text
    assert "img" in text
    assert "800" in text
    assert "700" in text
    assert "$0.0007" in text
    assert "$0.0141" in text
    assert "total: 1 text, 1 image, 3k in, 1.5k cached, 400 out" in text
    assert "billed (API): $0.0148" in text
    assert "subscription" not in text  # pure-metered run: absent is not unknown


def test_usage_summary_separates_metered_and_subscription_notional_costs():
    summary = WorkflowUsageSummary(
        events=[
            WorkflowUsageEvent(
                node="metered_call",
                operation="chat",
                input_tokens=10,
                output_tokens=5,
                total_tokens=15,
                estimated_usd=0.25,
            ),
            WorkflowUsageEvent(
                node="subscription_call",
                operation="chat",
                cost_class="subscription_notional",
                input_tokens=20,
                output_tokens=10,
                total_tokens=30,
                notional_usd=0.42,
                provider_reported_notional_usd=0.42,
                notional_pricing=NotionalPricingResult(
                    source="provider_reported",
                    amount_usd=0.42,
                    catalog_version="provider-reported",
                ),
            ),
        ]
    )

    text = format_usage_summary(summary)

    assert summary.metered_usd == 0.25
    assert summary.estimated_usd == 0.25
    assert summary.notional_usd == 0.42
    assert "billed (API): $0.2500" in text
    assert "subscription: ~$0.4200 plan value, no extra charge" in text


def test_usage_summary_displays_tool_character_count_when_present():
    summary = WorkflowUsageSummary(
        events=[
            WorkflowUsageEvent(
                provider="elevenlabs",
                node="generate_voice",
                operation="tool",
                model="eleven_multilingual_v2",
                input_token_details={"characters": 42},
            )
        ]
    )

    text = format_usage_summary(summary)

    assert "generate_voice" in text
    assert "tool" in text
    assert "42ch" in text
    assert "total: 0 text, 0 image, 1 tool, 0 in, 0 cached, 0 out, 42 chars" in text
    assert "billed (API): ?" in text  # metered calls happened, price unknown — honestly unknown
    assert "subscription" not in text  # no subscription events -> no plan-value segment


async def test_structured_llm_node_splits_static_prefix_and_dynamic_tail():
    llm = FakeLLM(
        [
            """{
  "instrument_name": "anki_generation",
  "rationale": "The goal asks for cards.",
  "confidence": 0.88
}"""
        ]
    )
    node = StructuredLLMNode(
        name="unit_structured_node",
        config=object(),
        output_model=WorkflowDecision,
        static_prompt_template="Stable rules.\n{format_instructions}",
        dynamic_prompt_template="Dynamic goal: {goal}",
        dynamic_input_variables=["goal"],
        model_attr="UNIT_MODEL",
        llm=llm,
    )

    decision = await node.run({"goal": "make cards"})

    assert decision.instrument_name == "anki_generation"
    assert isinstance(llm.messages[0][0], SystemMessage)
    assert isinstance(llm.messages[0][1], HumanMessage)
    assert "Stable rules" in llm.messages[0][0].content
    assert "instrument_name" in llm.messages[0][0].content
    assert "make cards" not in llm.messages[0][0].content
    assert llm.messages[0][1].content == "Dynamic goal: make cards"


def test_structured_llm_node_rejects_mixed_prompt_modes():
    with pytest.raises(ValueError, match="prompt_template cannot be combined"):
        StructuredLLMNode(
            name="unit_structured_node",
            config=object(),
            output_model=WorkflowDecision,
            prompt_template="Full prompt {goal}",
            input_variables=["goal"],
            static_prompt_template="Stable rules.\n{format_instructions}",
            dynamic_prompt_template="Dynamic goal: {goal}",
            dynamic_input_variables=["goal"],
            model_attr="UNIT_MODEL",
            llm=FakeLLM([]),
        )


def test_structured_llm_node_requires_injected_llm_or_factory():
    node = StructuredLLMNode(
        name="unit_structured_node",
        config=object(),
        output_model=WorkflowDecision,
        static_prompt_template="Stable rules.\n{format_instructions}",
        dynamic_prompt_template="Dynamic goal: {goal}",
        dynamic_input_variables=["goal"],
        model_attr="UNIT_MODEL",
    )

    with pytest.raises(ValueError, match="llm or llm_factory"):
        _ = node.llm


async def test_workflow_instrument_registry_runs_registered_async_handler():
    registry = WorkflowInstrumentRegistry()
    spec = WorkflowInstrumentSpec(
        name="anki_generation",
        kind="workflow",
        description="Generate Anki cards",
    )
    registry.register(spec, async_handler)
    goal = WorkflowGoal(workflow_type="anki_generation", objective="Generate cards")

    result = await registry.get("anki_generation").run(goal, {"count": 1})

    assert registry.list_specs() == [spec]
    assert result == {"goal": "Generate cards", "payload": {"count": 1}}


def test_workflow_instrument_registry_rejects_duplicate_names():
    registry = WorkflowInstrumentRegistry()
    spec = WorkflowInstrumentSpec(name="image_generation", kind="tool")
    registry.register(spec, lambda goal, payload: payload)

    with pytest.raises(ValueError, match="already registered"):
        registry.register(spec, lambda goal, payload: payload)


def test_workflow_artifact_cleanup_respects_cleanup_flag(tmp_path):
    remove_me = tmp_path / "remove.png"
    keep_me = tmp_path / "keep.png"
    remove_me.write_bytes(b"generated")
    keep_me.write_bytes(b"owned")

    removed = cleanup_artifacts(
        [
            WorkflowArtifact(path=str(remove_me), kind="media", cleanup_on_failure=True),
            WorkflowArtifact(path=str(keep_me), kind="media", cleanup_on_failure=False),
        ]
    )

    assert removed == [str(remove_me)]
    assert not remove_me.exists()
    assert keep_me.exists()


async def test_workflow_supervisor_routes_by_workflow_type_without_planner():
    registry = WorkflowInstrumentRegistry()
    registry.register(WorkflowInstrumentSpec(name="anki_generation", kind="workflow"), async_handler)
    goal = WorkflowGoal(workflow_type="anki_generation", objective="Generate cards")

    result = await WorkflowSupervisor(registry).run(goal, {"count": 1})

    assert result.decision.instrument_name == "anki_generation"
    assert result.result == {"goal": "Generate cards", "payload": {"count": 1}}


async def test_engine_runs_toy_non_anki_workflow_through_supervisor_and_runner():
    async def toy_workflow(goal, payload):
        return await WorkflowRunner().run(
            ToySummaryGraph(),
            {"text": payload["text"]},
            goal=goal,
        )

    registry = WorkflowInstrumentRegistry()
    registry.register(
        WorkflowInstrumentSpec(
            name="toy_summary",
            kind="workflow",
            description="Summarize text without Anki-specific schemas",
        ),
        toy_workflow,
    )
    goal = WorkflowGoal(workflow_type="toy_summary", objective="summarize arbitrary text")

    result = await WorkflowSupervisor(registry).run(goal, {"text": "portable workflow engine"})

    assert result.decision.instrument_name == "toy_summary"
    assert result.result["workflow_context"].workflow_type == "toy_summary"
    assert result.result["summary"] == "portable"
    assert result.result["word_count"] == 3


async def test_workflow_supervisor_uses_decision_planner():
    registry = WorkflowInstrumentRegistry()
    registry.register(WorkflowInstrumentSpec(name="anki_generation", kind="workflow"), async_handler)
    planner = FakeDecisionPlanner(WorkflowDecision(instrument_name="anki_generation", rationale="best match"))
    goal = WorkflowGoal(workflow_type="auto", objective="Generate cards")

    result = await WorkflowSupervisor(registry, decision_planner=planner).run(goal, {"count": 1})

    assert result.decision.rationale == "best match"
    assert len(planner.calls) == 1
    assert result.result["goal"] == "Generate cards"


async def test_workflow_decision_planner_repairs_bad_json_once():
    registry = WorkflowInstrumentRegistry()
    registry.register(WorkflowInstrumentSpec(name="anki_generation", kind="workflow"), async_handler)
    llm = FakeLLM(
        [
            "not json",
            """{
  "instrument_name": "anki_generation",
  "rationale": "The goal asks for cards.",
  "confidence": 0.88
}""",
        ]
    )
    planner = WorkflowDecisionPlanner(config=object(), llm=llm)
    goal = WorkflowGoal(workflow_type="auto", objective="make Anki cards from this")

    decision = await planner.plan(goal, registry, {"content": "Paris is in France"})

    assert decision.instrument_name == "anki_generation"
    assert len(llm.messages) == 2
    assert "previous workflow-supervisor output was invalid" in llm.messages[1][0].content


# ======================================================================================
# Executable workflow engine — P1: WorkflowDefinition + WorkflowBuilder (AC-1)
# ======================================================================================

from ai_workflow_engine import (
    LocalWaitPolicy,  # noqa: E402
    END,
    Fallback,
    Replan,
    Retrace,
    Retry,
    SubworkflowRef,
    WorkflowBuilder,
    WorkflowDefinition,
    Transition,
    WorkflowNode,
    WorkflowValidationError,
)


def _home_inventory_builder() -> WorkflowBuilder:
    """The canonical builder example from the engine contract (all branch targets defined)."""

    return (
        WorkflowBuilder("home_inventory", description="GoPro inventory toy")
        .step("select_evidence")
        .branch(
            "evidence_quality_gate",
            {
                "enough": "extract_items",
                "ambiguous": "ask_location",
                "bad": "fallback_or_fail",
            },
        )
        .step("extract_items")
        .evaluate("quality_gate", on_reject=Retrace("select_evidence"))
        .step("write_inventory")
        .human("ask_location", wait_policy=LocalWaitPolicy())
        .step("fallback_or_fail")
    )


def test_control_directives_accept_positional_args():
    assert Retry(3).max_attempts == 3
    assert Retrace("select_evidence").target == "select_evidence"
    assert Fallback("fallback_cap").capability == "fallback_cap"
    assert SubworkflowRef("child_flow").workflow_id == "child_flow"


def test_workflow_builder_builds_valid_definition():
    definition = _home_inventory_builder().build()

    assert isinstance(definition, WorkflowDefinition)
    assert definition.workflow_id == "home_inventory"
    assert definition.entry == "select_evidence"
    assert set(definition.node_ids()) == {
        "select_evidence",
        "evidence_quality_gate",
        "extract_items",
        "quality_gate",
        "write_inventory",
        "ask_location",
        "fallback_or_fail",
    }
    assert definition.node("select_evidence").capability == "select_evidence"
    assert definition.node("quality_gate").target_capability == "extract_items"
    assert isinstance(definition.node("quality_gate").on_reject, Retrace)


def test_workflow_builder_wires_sequential_and_branch_edges():
    definition = _home_inventory_builder().build()
    transitions = {(t.source, t.target, t.label, t.policy) for t in definition.transitions}

    assert ("select_evidence", "evidence_quality_gate", None, "always") in transitions
    assert ("evidence_quality_gate", "extract_items", "enough", "decision") in transitions
    assert ("evidence_quality_gate", "ask_location", "ambiguous", "decision") in transitions
    assert ("evidence_quality_gate", "fallback_or_fail", "bad", "decision") in transitions
    assert not any(
        t.source == "evidence_quality_gate" and t.policy == "always" for t in definition.transitions
    )
    assert ("extract_items", "quality_gate", None, "always") in transitions
    assert ("quality_gate", "write_inventory", None, "always") in transitions
    assert ("write_inventory", END, None, "always") in transitions
    assert ("ask_location", END, None, "always") in transitions
    assert ("fallback_or_fail", END, None, "always") in transitions
    # the machine is complete data: evaluator control routes are materialized transitions
    assert ("quality_gate", "write_inventory", "accept", "on_accept") in transitions
    assert ("quality_gate", "select_evidence", "retrace", "on_reject") in transitions


def test_workflow_builder_rejects_unknown_branch_target():
    with pytest.raises(WorkflowValidationError) as exc:
        (
            WorkflowBuilder("bad_branch")
            .step("a")
            .branch("gate", {"ok": "missing_node"})
            .build()
        )
    assert any("unknown node: missing_node" in e for e in exc.value.errors)


def test_workflow_builder_rejects_duplicate_node_ids():
    with pytest.raises(WorkflowValidationError) as exc:
        WorkflowBuilder("dupe").step("a").step("a").build()
    assert any("duplicate node id: a" in e for e in exc.value.errors)


def test_workflow_builder_rejects_empty_workflow():
    with pytest.raises(WorkflowValidationError):
        WorkflowBuilder("empty").build()


def test_workflow_definition_flags_unsupported_node_kind():
    definition = WorkflowDefinition(
        workflow_id="bogus",
        nodes=[WorkflowNode(id="a", kind="teleport")],  # type: ignore[arg-type]
        transitions=[Transition(source="a", target=END)],
        entry="a",
    )
    errors = definition.validate_graph()
    assert any("unsupported kind: teleport" in e for e in errors)


def test_workflow_evaluate_retrace_target_must_exist():
    with pytest.raises(WorkflowValidationError) as exc:
        (
            WorkflowBuilder("bad_retrace")
            .step("extract")
            .evaluate("gate", on_reject=Retrace("does_not_exist"))
            .build()
        )
    assert any("retrace target unknown: does_not_exist" in e for e in exc.value.errors)


def test_workflow_definition_flags_node_shape_validation_concerns():
    definition = WorkflowDefinition(
        workflow_id="bad_node_shapes",
        nodes=[
            WorkflowNode(id="empty_branch", kind="branch"),
            WorkflowNode(id="branch", kind="branch", branches={"missing": "ghost"}),
            WorkflowNode(id="fan", kind="fanout"),
            WorkflowNode(id="eval", kind="evaluate", on_reject=Retrace("ghost")),
            WorkflowNode(id="sub", kind="subworkflow"),
            WorkflowNode(
                id="plan",
                kind="planner",
                max_tasks=0,
                max_replans=-1,
                max_plan_depth=0,
                max_total_planned_tasks=0,
            ),
            WorkflowNode(id="plan_recursive", kind="planner", max_plan_depth=2, execution="fanout"),
            WorkflowNode(id="not_planner"),
            WorkflowNode(
                id="eval_replan",
                kind="evaluate",
                evaluator="gate",
                target_capability="target",
                on_reject=Replan("not_planner"),
            ),
        ],
        transitions=[],
        entry="empty_branch",
    )

    errors = definition.validate_graph()

    assert any("branch node 'empty_branch' has no branches" in e for e in errors)
    assert any("branch node 'branch' label 'missing' -> unknown node: ghost" in e for e in errors)
    assert any("fanout node 'fan' missing fan_items_key" in e for e in errors)
    assert any("fanout node 'fan' missing item_capability" in e for e in errors)
    assert any("evaluate node 'eval' missing evaluator" in e for e in errors)
    assert any("evaluate node 'eval' missing target_capability" in e for e in errors)
    assert any("evaluate node 'eval' retrace target unknown: ghost" in e for e in errors)
    assert any("subworkflow node 'sub' missing subworkflow ref" in e for e in errors)
    assert any("planner node 'plan' max_tasks must be >= 1" in e for e in errors)
    assert any("planner node 'plan' max_replans must be >= 0" in e for e in errors)
    assert any("planner node 'plan' max_plan_depth must be >= 1" in e for e in errors)
    assert any("planner node 'plan' max_total_planned_tasks must be >= 1" in e for e in errors)
    assert any(
        "planner node 'plan_recursive' recursive planning requires execution='sequential'" in e
        for e in errors
    )
    assert any("evaluate node 'eval_replan' replan target is not a planner: not_planner" in e for e in errors)


def test_workflow_definition_flags_transition_validation_concerns():
    definition = WorkflowDefinition(
        workflow_id="bad_transitions",
        nodes=[
            WorkflowNode(id="gate", kind="branch", branches={"again": "done", "done": END}),
            WorkflowNode(id="done"),
        ],
        transitions=[
            Transition(source="ghost", target="done"),
            Transition(source="gate", target="ghost"),
            Transition(source="gate", target="done", label="again", policy="decision", max_traversals=0),
            Transition(source="gate", target="done", policy="always", max_traversals=1),
            Transition(source="gate", target="done", policy="always", on_exhausted="done"),
            Transition(source="gate", target="done", label="again", policy="decision", on_exhausted="missing"),
            Transition(source="gate", target="done", label="again", policy="decision", on_exhausted="again"),
        ],
        entry="gate",
    )

    errors = definition.validate_graph()

    assert any("transition from unknown node: ghost" in e for e in errors)
    assert any("transition to unknown node: ghost" in e for e in errors)
    assert any("transition 'gate' -> 'done' max_traversals must be >= 1" in e for e in errors)
    assert any("pre-set gates are enforced on decision transitions only" in e for e in errors)
    assert any("escape labels exist only on decision transitions" in e for e in errors)
    assert any("on_exhausted 'missing' is not a declared label of that branch" in e for e in errors)
    assert any("on_exhausted must differ from its own label" in e for e in errors)


def test_workflow_definition_flags_cycle_gate_validation_concern():
    definition = WorkflowDefinition(
        workflow_id="bad_cycle",
        nodes=[WorkflowNode(id="a"), WorkflowNode(id="b")],
        transitions=[
            Transition(source="a", target="b"),
            Transition(source="b", target="a"),
        ],
        entry="a",
    )
    errors = definition.validate_graph()
    assert any("unbounded cycle" in e for e in errors)

    bounded = WorkflowDefinition(
        workflow_id="bounded_cycle",
        nodes=[
            WorkflowNode(id="draft"),
            WorkflowNode(id="gate", kind="branch", branches={"again": "draft", "done": END}),
        ],
        transitions=[
            Transition(source="draft", target="gate"),
            Transition(source="gate", target="draft", label="again", policy="decision", max_traversals=1),
            Transition(source="gate", target=END, label="done", policy="decision"),
        ],
        entry="draft",
    )
    assert bounded.validate_graph() == []


# ======================================================================================
# Executable workflow engine — P2: WorkflowExecutor + WorkflowEngine + DI (AC-2, AC-3, AC-4)
# ======================================================================================

from pydantic import BaseModel as _BaseModel  # noqa: E402
from ai_workflow_engine import (  # noqa: E402
    BranchDecision,
    NodeResult,
    StructuredLLMNode,
    WorkflowConfigBundle,
    WorkflowEngine,
    WorkflowEngineBuilder,
    WorkflowExecutor,
    WorkflowRunResult,
)
from ai_workflow_engine.workflow import Transition as _Edge  # noqa: E402


def _shout_engine() -> WorkflowEngine:
    builder = WorkflowEngineBuilder()
    builder.register_capability("upper", lambda ctx, p: p.upper(), kind="deterministic")
    builder.register_capability("exclaim", lambda ctx, p: p + "!", kind="deterministic")
    builder.register_workflow(WorkflowBuilder("shout").step("upper").step("exclaim").build())
    return builder.build()


async def test_executor_runs_deterministic_sequential_workflow():
    engine = _shout_engine()
    result = await engine.run("shout", "hi")

    assert isinstance(result, WorkflowRunResult)
    assert result.status == "completed"
    assert result.output == "HI!"
    # Result envelope carries status, output, node records, usage summary, and trace.
    assert [r.node_id for r in result.node_results] == ["upper", "exclaim"]
    assert all(r.status == "accepted" for r in result.node_results)
    assert result.usage is not None
    assert any(e.node == "upper" for e in result.trace)


async def test_executor_runs_structured_llm_step_with_fake_llm():
    class Greeting(_BaseModel):
        greeting: str

    node = StructuredLLMNode(
        name="greet",
        config=object(),
        output_model=Greeting,
        prompt_template="Greet {name}.",
        input_variables=["name"],
        llm=FakeLLM(['{"greeting": "hello world"}']),
    )

    async def greet(ctx, payload):
        return await node.run({"name": payload["name"]})

    engine = (
        WorkflowEngineBuilder()
        .register_capability("greet", greet, kind="llm")
        .register_workflow(WorkflowBuilder("greeter").step("greet").build())
        .build()
    )
    result = await engine.run("greeter", {"name": "Ada"})

    assert result.status == "completed"
    assert isinstance(result.output, Greeting)
    assert result.output.greeting == "hello world"


async def test_executor_fails_loudly_on_unsupported_node_kind():
    engine = WorkflowEngineBuilder().build()
    bogus = WorkflowDefinition(
        workflow_id="bogus",
        nodes=[WorkflowNode(id="a", kind="teleport")],  # type: ignore[arg-type]
        transitions=[_Edge(source="a", target=END)],
        entry="a",
    )
    result = await engine.run(bogus, {})

    assert result.status == "failed"
    assert "unsupported kind: teleport" in (result.error or "")
    # Loud: a trace event records the rejection; no node ran.
    assert any(e.decision == "rejected" for e in result.trace)
    assert result.node_results == []


async def test_executor_fails_loudly_on_missing_capability():
    engine = WorkflowEngineBuilder().build()
    engine.register_workflow(WorkflowBuilder("ghosted").step("ghost").build())
    result = await engine.run("ghosted", {})

    assert result.status == "failed"
    assert "unregistered capability: ghost" in (result.error or "")


async def test_engine_builder_register_pack_runs():
    class DoublerPack:
        def register(self, builder):
            builder.register_capability("double", lambda ctx, p: p * 2, kind="deterministic")
            builder.register_workflow(WorkflowBuilder("doubler").step("double").build())

    engine = WorkflowEngineBuilder().register_pack(DoublerPack()).build()
    result = await engine.run("doubler", 21)

    assert result.status == "completed"
    assert result.output == 42


def test_engine_from_config_swaps_profile_without_touching_workflow():
    # The SAME workflow definition gets different limits purely from config/profile.
    workflow = WorkflowBuilder("cfg_demo").step("noop").build()

    def make(limits) -> WorkflowEngine:
        bundle = WorkflowConfigBundle(
            profile=WorkflowProfile(workflow_type="cfg_demo", limits=limits)
        )
        engine = WorkflowEngine.from_config(bundle)
        engine.register_capability("noop", lambda ctx, p: p, kind="deterministic")
        engine.register_workflow(workflow)
        return engine

    tight = make(RuntimeLimits(max_steps=3, max_estimated_usd=0.10))
    loose = make(RuntimeLimits(max_steps=50, max_estimated_usd=5.0))

    assert tight._plan_for(workflow).limits.max_steps == 3
    assert tight._plan_for(workflow).limits.max_estimated_usd == 0.10
    assert loose._plan_for(workflow).limits.max_steps == 50
    assert loose._plan_for(workflow).limits.max_estimated_usd == 5.0


def _router_engine() -> WorkflowEngine:
    builder = WorkflowEngineBuilder()
    builder.register_capability(
        "route",
        lambda ctx, p: BranchDecision(label="big" if p["n"] > 10 else "small"),
        kind="deterministic",
    )
    builder.register_capability("big", lambda ctx, p: f"BIG:{p['n']}", kind="deterministic")
    builder.register_capability("small", lambda ctx, p: f"SMALL:{p['n']}", kind="deterministic")
    workflow = (
        WorkflowBuilder("router")
        .branch("route", {"big": "big_step", "small": "small_step"})
        .step("big_step", capability="big")
        .step("small_step", capability="small")
        .build()
    )
    builder.register_workflow(workflow)
    return builder.build()


async def test_executor_branch_routes_two_inputs_two_ways():
    engine = _router_engine()

    big = await engine.run("router", {"n": 20})
    assert big.status == "completed"
    assert big.output == "BIG:20"
    assert big.node("route").branch_label == "big"
    # Branch decision is traced.
    assert any(e.node == "route" and e.decision == "branch" for e in big.trace)

    small = await engine.run("router", {"n": 5})
    assert small.output == "SMALL:5"
    assert small.node("route").branch_label == "small"


async def test_executor_branch_invalid_label_fails_loudly():
    engine = (
        WorkflowEngineBuilder()
        .register_capability("route", lambda ctx, p: BranchDecision(label="nonsense"), kind="deterministic")
        .register_capability("ok", lambda ctx, p: "ok", kind="deterministic")
        .register_workflow(
            WorkflowBuilder("bad_router").branch("route", {"good": "ok_step"}).step("ok_step", capability="ok").build()
        )
        .build()
    )
    result = await engine.run("bad_router", {})

    assert result.status == "failed"
    assert "invalid label" in (result.error or "")
    assert any(e.node == "route" and e.metadata.get("valid") is False for e in result.trace)


def test_recursion_exhaustion_detected_by_type_not_lookalikes():
    """Task 1.5: langgraph is a declared dependency — detect its recursion error by TYPE.
    A lookalike (same class name, same magic string, foreign module) must NOT be swallowed
    into the consumer's recursion fallback."""

    from langgraph.errors import GraphRecursionError

    from ai_workflow_engine.engine.runner import WorkflowRunner

    assert WorkflowRunner._is_recursion_exhaustion(
        GraphRecursionError("hit GRAPH_RECURSION_LIMIT")
    )

    lookalike_cls = type("GraphRecursionError", (RuntimeError,), {})
    assert not WorkflowRunner._is_recursion_exhaustion(
        lookalike_cls("GRAPH_RECURSION_LIMIT reached")
    )


# --- task 1.2: input_key validation — build-time + run-time fail-loud -------------------


def test_workflow_definition_flags_unknown_input_key():
    with pytest.raises(WorkflowValidationError, match="input_key 'tpyo'"):
        WorkflowBuilder("ik_typo").step("a").step("b", input_key="tpyo").build()


def test_input_key_accepts_node_ids_output_aliases_and_original_input():
    definition = (
        WorkflowBuilder("ik_ok")
        .step("a", output_key="alias")
        .step("b", input_key="a")
        .step("c", input_key="alias")
        .step("d", input_key="__input__")
        .build()
    )

    assert definition.validate_graph() == []


async def test_input_key_of_node_skipped_by_branch_fails_loudly():
    """Declared-but-not-run on this path: pre-1.2 this silently fed None as the payload."""

    engine = (
        WorkflowEngineBuilder()
        .register_capability(
            "route", lambda ctx, p: BranchDecision(label="fast"), kind="deterministic"
        )
        .register_capability("slow_cap", lambda ctx, p: "slow-result", kind="deterministic")
        .register_capability("fast_cap", lambda ctx, p: f"fast:{p}", kind="deterministic")
        .register_workflow(
            WorkflowBuilder("ik_skip")
            .branch("route", {"fast": "fast_step", "slow": "slow_step"})
            .step("slow_step", capability="slow_cap")
            .step("fast_step", capability="fast_cap", input_key="slow_step")
            .build()
        )
        .build()
    )

    with pytest.raises(KeyError, match="has no recorded output"):
        await engine.run("ik_skip", {"x": 1})


async def test_input_key_with_present_none_output_stays_valid():
    """A recorded None output is legitimate data — only a MISSING key is a wiring error."""

    saw = {}

    def _reader(ctx, payload):
        saw["payload"] = payload
        return "read-none-ok"

    engine = (
        WorkflowEngineBuilder()
        .register_capability(
            "none_cap", lambda ctx, p: _CapabilityResult(output=None), kind="deterministic"
        )
        .register_capability("reader", _reader, kind="deterministic")
        .register_workflow(
            WorkflowBuilder("ik_none")
            .step("a", capability="none_cap")
            .step("b", capability="reader", input_key="a")
            .build()
        )
        .build()
    )

    result = await engine.run("ik_none", {"x": 1})

    assert result.status == "completed"
    assert saw["payload"] is None
    assert result.output == "read-none-ok"


# ======================================================================================
# Executable workflow engine — P3: evaluate (retry/retrace/fallback) + fanout (AC-5, AC-6)
# ======================================================================================

from ai_workflow_engine.models import CapabilityResult as _CapabilityResult  # noqa: E402


def _count(result, node_id) -> int:
    return sum(1 for r in result.node_results if r.node_id == node_id)


async def test_evaluate_retry_with_criticism_then_accepts():
    # draft returns "bad" until the engine re-feeds it with evaluator criticism, then "good".
    def draft(ctx, payload):
        return {"value": "good"} if isinstance(payload, dict) and payload.get("_criticism") else {"value": "bad"}

    def gate(ctx, payload):
        if payload.get("value") == "good":
            return _CapabilityResult(status="accepted", output=payload)
        return _CapabilityResult(status="rejected", output=payload, error="bad value",
                                 metadata={"criticism": "make it good"})

    engine = (
        WorkflowEngineBuilder()
        .register_capability("draft", draft, kind="deterministic")
        .register_capability("gate", gate, kind="deterministic")
        .register_workflow(WorkflowBuilder("retry_demo").step("draft").evaluate("gate", on_reject=Retry()).build())
        .build()
    )
    result = await engine.run("retry_demo", {"value": "seed"})

    assert result.status == "completed"
    assert result.output == {"value": "good"}
    assert _count(result, "draft") == 2  # engine re-ran the upstream step (no product loop)


async def test_evaluate_retrace_to_earlier_node_then_accepts():
    def ingest(ctx, payload):
        return {"seed": "rich"} if isinstance(payload, dict) and payload.get("_criticism") else {"seed": "poor"}

    def transform(ctx, payload):
        return {"result": f"{payload['seed']}-T"}

    def gate(ctx, payload):
        if "rich" in payload.get("result", ""):
            return _CapabilityResult(status="accepted", output=payload)
        return _CapabilityResult(status="rejected", output=payload, metadata={"criticism": "need richer seed"})

    workflow = (
        WorkflowBuilder("retrace_demo")
        .step("ingest")
        .step("transform")
        .evaluate("gate", on_reject=Retrace("ingest"))
        .build()
    )
    engine = (
        WorkflowEngineBuilder()
        .register_capability("ingest", ingest, kind="deterministic")
        .register_capability("transform", transform, kind="deterministic")
        .register_capability("gate", gate, kind="deterministic")
        .register_workflow(workflow)
        .build()
    )
    result = await engine.run("retrace_demo", {})

    assert result.status == "completed"
    assert result.output == {"result": "rich-T"}
    assert _count(result, "ingest") == 2  # retraced to the earlier node and re-ran forward


async def test_evaluate_fallback_capability_on_reject():
    engine = (
        WorkflowEngineBuilder()
        .register_capability("draft", lambda ctx, p: {"value": "bad"}, kind="deterministic")
        .register_capability(
            "gate",
            lambda ctx, p: _CapabilityResult(status="rejected", output=p, metadata={"criticism": "fix"}),
            kind="deterministic",
        )
        .register_capability("repair", lambda ctx, p: {"value": "repaired"}, kind="deterministic")
        .register_workflow(
            WorkflowBuilder("fallback_demo").step("draft").evaluate("gate", on_reject=Fallback("repair")).build()
        )
        .build()
    )
    result = await engine.run("fallback_demo", {})

    assert result.status == "completed"
    assert result.output == {"value": "repaired"}
    assert result.node("gate").fallback_reason is not None


async def test_evaluate_exhaustion_fails_without_infinite_loop():
    calls = {"draft": 0}

    def draft(ctx, payload):
        calls["draft"] += 1
        return {"value": "bad"}  # never good -> evaluator always rejects

    engine = (
        WorkflowEngineBuilder()
        .register_capability("draft", draft, kind="deterministic")
        .register_capability(
            "gate",
            lambda ctx, p: _CapabilityResult(status="rejected", output=p, metadata={"criticism": "nope"}),
            kind="deterministic",
        )
        .register_workflow(WorkflowBuilder("exhaust_demo").step("draft").evaluate("gate", on_reject=Retry()).build())
        .build()
    )
    result = await engine.run("exhaust_demo", {})

    assert result.status == "failed"
    assert "exhausted" in (result.error or "")
    # Bounded by limits (default max_retries=1 -> initial + 2 retries), never an infinite loop.
    assert calls["draft"] == 3


async def test_fanout_gather_isolates_partial_failure():
    def plan(ctx, payload):
        return [1, 2, 3]

    async def worker(ctx, item):
        if item == 2:
            await asyncio.sleep(0.2)  # exceeds the capability timeout -> isolated failure
        return item * 10

    workflow = (
        WorkflowBuilder("fanout_demo")
        .step("plan")
        .fanout("process", capability="worker", items_key="plan")
        .build()
    )
    engine = (
        WorkflowEngineBuilder()
        .register_capability("plan", plan, kind="deterministic")
        .register_capability("worker", worker, kind="tool", timeout_s=0.05)
        .register_workflow(workflow)
        .build()
    )
    result = await engine.run("fanout_demo", None)

    # Parent receives partial results; the timed-out child is isolated as PARTIAL (v0.10:
    # a capability timeout is bounded/partial, not a hard failure).
    assert result.status == "partial"
    assert sorted(result.output) == [10, 30]
    fan_event = next(e for e in result.trace if e.decision == "fanout")
    assert fan_event.metadata["succeeded"] == 2
    assert fan_event.metadata["partial"] == 1
    assert fan_event.metadata["failed"] == 0
    # Per-child trace: each worker invocation recorded a start event.
    assert sum(1 for e in result.trace if e.node == "worker" and e.decision == "start") == 3


# ======================================================================================
# Executable workflow engine — P4: subworkflow-as-capability + human clarification (AC-7, AC-8)
# ======================================================================================

from ai_workflow_engine import (  # noqa: E402
    HumanClarificationCapability,
    InMemoryHumanClarificationChannel,
)


def _enrichment_engine() -> WorkflowEngine:
    child = WorkflowBuilder("enrich").step("enrich_step").build()
    parent = (
        WorkflowBuilder("main")
        .step("prep")
        .subworkflow("call_enrich", workflow=child)
        .step("finish")
        .build()
    )
    return (
        WorkflowEngineBuilder()
        .register_capability("prep", lambda ctx, p: {"x": p["x"] + 1}, kind="deterministic")
        .register_capability("enrich_step", lambda ctx, p: {"x": p["x"] * 10}, kind="deterministic")
        .register_capability("finish", lambda ctx, p: {"x": p["x"] + 100}, kind="deterministic")
        .register_workflow(child)
        .register_workflow(parent)
        .build()
    )


async def test_subworkflow_runs_as_capability_on_same_executor():
    engine = _enrichment_engine()
    result = await engine.run("main", {"x": 1})

    assert result.status == "completed"
    assert result.output == {"x": 120}  # prep(+1) -> enrich(*10) -> finish(+100)
    assert result.node("call_enrich").output == {"x": 20}
    # Trace shows the parent/child relationship and the child's own nodes.
    sub_event = next(e for e in result.trace if e.decision == "subworkflow")
    assert sub_event.metadata["parent_workflow"] == "main"
    assert sub_event.metadata["child_workflow"] == "enrich"
    assert any(e.node == "enrich_step" for e in result.trace)


async def test_subworkflow_failure_boundary_halts_parent():
    def boom(ctx, payload):
        raise ValueError("child exploded")

    child = WorkflowBuilder("enrich").step("enrich_step", capability="boom").build()
    parent = WorkflowBuilder("main").step("prep").subworkflow("call_enrich", workflow=child).step("finish").build()
    engine = (
        WorkflowEngineBuilder()
        .register_capability("prep", lambda ctx, p: p, kind="deterministic")
        .register_capability("boom", boom, kind="deterministic")
        .register_capability("finish", lambda ctx, p: {"reached": True}, kind="deterministic")
        .register_workflow(child)
        .register_workflow(parent)
        .build()
    )
    result = await engine.run("main", {"x": 1})

    assert result.status == "failed"
    assert result.node("finish") is None  # parent halted at the failed child boundary
    sub_event = next(e for e in result.trace if e.decision == "subworkflow")
    assert sub_event.metadata["child_status"] == "failed"


async def test_subworkflow_partial_boundary_never_turns_parent_green():
    finish_calls = 0

    async def slow(_ctx, payload):
        await asyncio.sleep(0.1)
        return payload

    def finish(_ctx, payload):
        nonlocal finish_calls
        finish_calls += 1
        return payload

    child = WorkflowBuilder("bounded_child").step("slow").build()
    parent = (
        WorkflowBuilder("partial_parent")
        .subworkflow("child", workflow=child)
        .step("finish")
        .build()
    )
    engine = (
        WorkflowEngineBuilder()
        .register_capability("slow", slow, kind="deterministic", timeout_s=0.01)
        .register_capability("finish", finish, kind="deterministic")
        .register_workflow(child)
        .register_workflow(parent)
        .build()
    )

    result = await engine.run("partial_parent", {})

    assert finish_calls == 1, "partial preserves salvageable flow rather than acting as failure"
    assert result.status == "partial"
    assert result.node("child").status == "partial"
    assert result.node("child").error
    sub_event = next(event for event in result.trace if event.decision == "subworkflow")
    assert sub_event.metadata["child_status"] == "partial"
    assert sub_event.error


def _clarify_engine(channel: InMemoryHumanClarificationChannel) -> WorkflowEngine:
    human_cap = HumanClarificationCapability(channel, name="ask")
    workflow = WorkflowBuilder("clarify").human("ask", wait_policy=LocalWaitPolicy()).step("use_answer").build()
    builder = WorkflowEngineBuilder()
    builder.register_capability("ask", human_cap)
    builder.register_capability(
        "use_answer", lambda ctx, p: {"answer": getattr(p, "value", None)}, kind="deterministic"
    )
    builder.register_workflow(
        workflow,
        profile=WorkflowProfile(
            workflow_type="clarify",
            safety=SafetyPolicy(allowed_side_effects=["notification"]),
        ),
    )
    return builder.build()


async def test_human_clarification_pauses_when_no_answer():
    channel = InMemoryHumanClarificationChannel()
    engine = _clarify_engine(channel)
    result = await engine.run(
        "clarify",
        HumanClarificationRequest(question="Which room?", continue_without_answer=False),
    )

    assert result.status == "requires_user_input"
    assert result.node("use_answer") is None  # paused before downstream work
    assert any(e.decision == "pending" for e in result.trace)


async def test_human_clarification_resumes_from_submitted_answer():
    channel = InMemoryHumanClarificationChannel()
    engine = _clarify_engine(channel)
    request = HumanClarificationRequest(question="Which room?", continue_without_answer=False)
    channel.submit_answer(request.clarification_id, "living room")

    result = await engine.run("clarify", request)

    assert result.status == "completed"
    assert result.output == {"answer": "living room"}
    assert any(e.decision == "answered" for e in result.trace)


async def test_human_clarification_provisional_value_continues():
    channel = InMemoryHumanClarificationChannel()
    engine = _clarify_engine(channel)
    result = await engine.run(
        "clarify",
        HumanClarificationRequest(
            question="Which room?",
            continue_without_answer=True,
            default_value="unknown room",
        ),
    )

    assert result.status in ("completed", "partial")
    assert result.output == {"answer": "unknown room"}
    assert any(e.decision == "provisional" for e in result.trace)


# ======================================================================================
# Executable workflow engine — P5: scheduling + side-effect/privacy/budget gates (AC-9, AC-10)
# ======================================================================================


async def test_forbidden_side_effect_denied_before_handler_runs():
    called = {"n": 0}

    def writer(ctx, p):
        called["n"] += 1
        return "wrote"

    engine = (
        WorkflowEngineBuilder()
        .register_capability("writer", writer, kind="external", side_effects=["external_write"])
        .register_workflow(
            WorkflowBuilder("wf").step("writer").build(),
            profile=WorkflowProfile(workflow_type="wf", safety=SafetyPolicy(allowed_side_effects=[])),
        )
        .build()
    )
    result = await engine.run("wf", {})

    assert result.status == "failed"
    assert called["n"] == 0  # handler never invoked
    assert "external_write" in (result.error or "")
    assert any(e.decision == "denied" for e in result.trace)


async def test_raw_media_export_denied_then_allowed_by_node_flag():
    called = {"n": 0}

    def export_bytes(ctx, p):
        called["n"] += 1
        return "exported"

    # Denied: profile forbids raw media (the node flag can never override the deployment ceiling).
    denied_engine = (
        WorkflowEngineBuilder()
        .register_capability("export", export_bytes, kind="media", side_effects=["raw_media_export"])
        .register_workflow(
            WorkflowBuilder("noexp").step("export", allow_raw_media_export=True).build(),
            profile=WorkflowProfile(workflow_type="noexp", safety=SafetyPolicy(allowed_side_effects=[])),
        )
        .build()
    )
    denied = await denied_engine.run("noexp", {})
    assert denied.status == "failed"
    assert called["n"] == 0

    # Denied: profile permits raw media but the node did not opt in (double consent required).
    no_optin_engine = (
        WorkflowEngineBuilder()
        .register_capability("export", export_bytes, kind="media", side_effects=["raw_media_export"])
        .register_workflow(
            WorkflowBuilder("exp").step("export").build(),
            profile=WorkflowProfile(workflow_type="exp", safety=SafetyPolicy(allowed_side_effects=["raw_media_export"])),
        )
        .build()
    )
    no_optin = await no_optin_engine.run("exp", {})
    assert no_optin.status == "failed"
    assert called["n"] == 0

    # Allowed: profile permits raw media AND the node explicitly opts in.
    allowed_engine = (
        WorkflowEngineBuilder()
        .register_capability("export", export_bytes, kind="media", side_effects=["raw_media_export"])
        .register_workflow(
            WorkflowBuilder("exp2").step("export", allow_raw_media_export=True).build(),
            profile=WorkflowProfile(workflow_type="exp2", safety=SafetyPolicy(allowed_side_effects=["raw_media_export"])),
        )
        .build()
    )
    allowed = await allowed_engine.run("exp2", {})
    assert allowed.status == "completed"
    assert allowed.output == "exported"
    assert called["n"] == 1


async def test_budget_exhaustion_denies_metered_capability():
    called = {"n": 0}

    def paid(ctx, p):
        called["n"] += 1
        return "paid-result"

    engine = (
        WorkflowEngineBuilder()
        .register_capability("paid", paid, kind="llm", metered=True)
        .register_workflow(
            WorkflowBuilder("budget").step("paid").build(),
            profile=WorkflowProfile(workflow_type="budget", limits=RuntimeLimits(max_estimated_usd=0.0)),
        )
        .build()
    )
    result = await engine.run("budget", {})

    assert result.status == "failed"
    assert called["n"] == 0  # no paid call once the budget is exhausted
    assert "budget" in (result.error or "")


# ======================================================================================
# Executable workflow engine — P6: same-executor proof + guards (AC-11, AC-12, AC-13)
# ======================================================================================

import ast as _ast  # noqa: E402
import inspect as _inspect  # noqa: E402

from ai_workflow_engine.examples import (  # noqa: E402
    ToySummaryInput,
    build_demo_engine,
    run_toy_card_generation,
)


async def test_same_executor_runs_all_example_workflows():
    # ONE engine -> ONE WorkflowExecutor runs every example workflow (no per-workflow engine).
    engine = build_demo_engine()
    executor = engine.executor

    summary = await engine.run("toy_summary", ToySummaryInput(text="one two three"))
    calendar = await engine.run(
        "calendar_builder",
        CalendarBuilderInput(
            available_hours=4,
            energy_level="medium",
            tasks=[
                CalendarTask(name="A", hours=2, priority=5),
                CalendarTask(name="B", hours=3, priority=4),
            ],
        ),
        constraints={"available_hours": 4, "energy_level": "medium", "focus_projects": []},
    )
    audit = await engine.run("site_audit", SiteAuditInput(url="https://x.test", scenarios=["checkout form"]))
    inventory = await engine.run(
        "inventory_observation",
        InventoryPilotInput(location_hint="shelf", evidence_refs=[EvidenceRef(role="contents", uri="frame://x")]),
    )
    card = await engine.run("card_generation", "make an image card")

    assert summary.status == "completed"
    assert calendar.status == "completed"
    assert audit.status == "completed"
    assert inventory.status == "completed"
    assert card.status == "completed"
    # Proof: the SAME executor compiled and ran all of them.
    assert engine.executor is executor
    assert {
        "toy_summary",
        "calendar_builder",
        "site_audit",
        "inventory_observation",
        "card_generation",
    } <= {key[0] for key in engine.executor._compiler.compiled}


_FORBIDDEN_PRODUCT_ORCHESTRATION = [
    "runtime.invoke",
    "StateGraph",
    "add_conditional_edges",
    "gather_capabilities(",
    "WorkflowScheduler(",
    "EvaluationController(",
    ".submit(",
]


def test_examples_contain_no_product_orchestration_loops():
    # AC-12: package examples must run through the engine, never hand-roll orchestration.
    import ai_workflow_engine.examples as examples_module

    source = _inspect.getsource(examples_module)
    offenders = [pattern for pattern in _FORBIDDEN_PRODUCT_ORCHESTRATION if pattern in source]
    assert not offenders, f"examples.py hand-rolls engine mechanics: {offenders}"
    # Positive: examples DO go through the engine.
    assert "engine.run(" in source
    # No manual loops around capability calls in example functions.
    tree = _ast.parse(source)
    for node in _ast.walk(tree):
        if isinstance(node, (_ast.While,)):
            raise AssertionError("examples.py must not contain manual while-loops over capabilities")


def test_manual_loop_guard_would_flag_a_product_mini_engine():
    # A hand-written runtime.invoke retry/branch loop must trip the guard.
    bad_source = """
async def bad_flow(runtime, ctx):
    result = await runtime.invoke("draft", {}, ctx)
    while result.status == "failed":
        result = await runtime.invoke("draft", {}, ctx)
    return result
"""
    offenders = [pattern for pattern in _FORBIDDEN_PRODUCT_ORCHESTRATION if pattern in bad_source]
    assert offenders, "guard failed to detect a hand-written product mini-engine"


def test_engine_public_api_is_product_neutral():
    # AC-13: engine public names may not leak product concepts (only examples/docs/workflow ids may).
    import ai_workflow_engine as engine_pkg

    product_terms = ["anki", "gopro", "mageqa", "telegram", "cloze", "browser", "flashcard"]
    offenders = [
        name
        for name in engine_pkg.__all__
        for term in product_terms
        if term in name.lower()
    ]
    assert not offenders, f"product-specific names in engine public API: {offenders}"
    # Public workflow models also stay neutral in their field names.
    for model in (WorkflowNode, WorkflowDefinition, Transition, NodeResult, WorkflowRunResult):
        fields = getattr(model, "model_fields", {})
        leaked = [f for f in fields for term in product_terms if term in f.lower()]
        assert not leaked, f"{model.__name__} leaks product field names: {leaked}"


def test_format_trace_events_renders_flow_decisions_and_usage():
    from ai_workflow_engine import format_trace_events
    from ai_workflow_engine.models import WorkflowTraceEvent

    events = [
        WorkflowTraceEvent(
            node="plan_card_type", decision="basic", elapsed_ms=1700,
            metadata={"card_kind": "basic", "study_goal": "recall the Bernoulli relationship"},
        ),
        WorkflowTraceEvent(node="render", decision="accepted", elapsed_ms=900),
        WorkflowTraceEvent(node="evaluate", decision="rejected", attempt=2, error="overload"),
    ]
    usage = WorkflowUsageSummary(
        events=[WorkflowUsageEvent(node="x", operation="chat", total_tokens=100, estimated_usd=0.01)]
    )

    text = format_trace_events(events, usage=usage, title="Trace")

    assert "Trace" in text
    assert "plan_card_type → basic" in text
    assert "card_kind: basic" in text  # key info / LLM output surfaced from metadata
    assert "study_goal: recall the Bernoulli relationship" in text
    assert "(attempt 2)" in text
    assert "overload" in text
    assert "billed (API): $0.0100" in text  # usage/cost footer — real money only
    assert "subscription" not in text  # pure-metered run: absent is not unknown


def test_format_trace_events_preserves_usage_footer_when_trace_is_truncated():
    from ai_workflow_engine import format_trace_events
    from ai_workflow_engine.models import WorkflowTraceEvent

    events = [
        WorkflowTraceEvent(
            node=f"noisy_{index}",
            decision="accepted",
            metadata={"payload": "x" * 600},
        )
        for index in range(12)
    ]
    usage = WorkflowUsageSummary(
        events=[
            WorkflowUsageEvent(node="metered", operation="chat", total_tokens=100, estimated_usd=0.01),
            WorkflowUsageEvent(
                node="notional",
                operation="chat",
                total_tokens=50,
                cost_class="subscription_notional",
                notional_usd=0.02,
                provider_reported_notional_usd=0.02,
                notional_pricing=NotionalPricingResult(
                    source="provider_reported",
                    amount_usd=0.02,
                    catalog_version="provider-reported",
                ),
            ),
        ]
    )

    text = format_trace_events(events, usage=usage, title="Trace", max_total_len=600)

    assert "…(trace truncated)" in text
    assert "billed (API): $0.0100" in text
    assert "subscription: ~$0.0200 plan value" in text


def test_format_trace_events_omits_observation_noise_to_keep_domain_decisions_visible():
    from ai_workflow_engine import format_trace_events
    from ai_workflow_engine.models import WorkflowTraceEvent

    events = [
        WorkflowTraceEvent(
            node=f"llm_{index}",
            decision="llm:request",
            metadata={
                "detail_kind": "rendered_prompt",
                "detail_digest": "x" * 64,
                "prompt_digest": "x" * 64,
                "workflow_id": "wf-hidden",
                "output_model": "UsefulModel",
            },
        )
        for index in range(4)
    ]
    events.append(
        WorkflowTraceEvent(
            node="collect_axis",
            decision="artifacts_salvaged",
            metadata={"new_artifact_count": 1},
        )
    )

    text = format_trace_events(events, title="Trace", max_total_len=900)

    assert "artifacts_salvaged" in text
    assert "new_artifact_count: 1" in text
    assert "detail_digest" not in text
    assert "prompt_digest" not in text
    assert "wf-hidden" not in text


async def test_executor_runs_external_process_step():
    # §4 node type: external process/script/tool — a step bound to ExternalProcessCapability,
    # executed by the engine (side-effect gated by the profile).
    from ai_workflow_engine import ExternalProcessCapability
    from ai_workflow_engine.engine.external import ExternalProcessRequest

    engine = (
        WorkflowEngineBuilder()
        .register_capability(
            "run_process",
            ExternalProcessCapability(name="run_process", side_effects=["external_call"]),
        )
        .register_workflow(
            WorkflowBuilder("proc_demo").step("run_process").build(),
            profile=WorkflowProfile(
                workflow_type="proc_demo", safety=SafetyPolicy(allowed_side_effects=["external_call"])
            ),
        )
        .build()
    )
    result = await engine.run(
        "proc_demo",
        ExternalProcessRequest(command=["python", "-c", "print('engine-process-ok')"]),
    )

    assert result.status == "completed"
    assert result.output["returncode"] == 0
    assert "engine-process-ok" in result.output["stdout"]


async def test_executor_external_process_step_denied_without_side_effect_allowance():
    # Same external-process step is blocked before invocation when the profile forbids external_call.
    from ai_workflow_engine import ExternalProcessCapability
    from ai_workflow_engine.engine.external import ExternalProcessRequest

    engine = (
        WorkflowEngineBuilder()
        .register_capability(
            "run_process",
            ExternalProcessCapability(name="run_process", side_effects=["external_call"]),
        )
        .register_workflow(WorkflowBuilder("proc_denied").step("run_process").build())  # default profile forbids it
        .build()
    )
    result = await engine.run("proc_denied", ExternalProcessRequest(command=["python", "-c", "print('should-not-run')"]))

    assert result.status == "failed"
    assert "external_call" in (result.error or "")


async def test_node_memory_config_is_validated_loudly_at_build():  # GoPro R4
    with pytest.raises(ValueError, match="memory config invalid"):
        (
            WorkflowBuilder("bad_memory_flow")
            .step("probe", memory={"mode": "definitely_not_a_mode"})
            .build()
        )


async def test_node_memory_config_is_delivered_to_the_capability_context():  # GoPro R4
    engine = WorkflowEngine()
    seen: dict = {}

    async def probe(context, _payload):
        seen["memory"] = context.metadata.get("agent_memory")
        return {"ok": True}

    engine.register_capability("probe", probe)
    engine.register_workflow(
        WorkflowBuilder("memory_flow")
        .step("probe", memory={"mode": "image_evicting", "keep_last_images": 0})
        .build()
    )

    result = await engine.run("memory_flow", {})

    assert result.status == "completed"
    assert seen["memory"] == {"mode": "image_evicting", "keep_last_images": 0}


def test_workflow_node_rejects_zero_or_negative_structural_bounds():
    """R13 (recheck finding #5): hand-written graphs get the same bound honesty as authored
    ones — max_parallel=0 / max_items=0 is a MODEL error, never a silent rewrite to
    'sequential' (fanout semaphore max(1, 0)) or an accidental fall-through to defaults."""

    import pydantic

    for field, bad in (
        ("max_parallel", 0),
        ("max_parallel", -2),
        ("max_items", 0),
        ("max_items", -1),
    ):
        with pytest.raises(pydantic.ValidationError):
            WorkflowNode(id="fan", kind="fanout", **{field: bad})

    # None (unset -> engine bound applies) and >=1 remain legal
    node = WorkflowNode(id="fan", kind="fanout", max_parallel=1, max_items=1)
    assert node.max_parallel == 1 and node.max_items == 1
    assert WorkflowNode(id="fan2", kind="fanout").max_parallel is None


# --- v0.11.18 child-workflow execution windows (RED before the _run_inner boundary owner) -----
#
# Contract (docs/_discussion/2026-07-29-engine-response-child-workflow-coarse-windows.md):
#   effective child timeout = min(child configured timeout, parent remaining, run remaining)
# applied ONCE around the complete child invocation at WorkflowExecutor._run_inner, for BOTH
# child doors (register_workflow_capability and declarative .subworkflow). A child's own
# RuntimeLimits.timeout_s is unenforced in 0.11.17: _run_inner calls compiled.ainvoke directly,
# bypassing the runner's graph fail-safe.

async def _slow_child_node(context, payload):
    # Cooperatively cancellable long work: without a child window this runs to completion and
    # the parent only returns after the full sleep. Deterministic capabilities return their
    # output directly.
    await asyncio.sleep(payload.get("sleep_s", 2.0) if isinstance(payload, dict) else 2.0)
    return {"child": "finished"}


def _child_window_engine(*, door: str, child_timeout_s, parent_timeout_s=None, sleep_s=2.0):
    """Build an engine whose child workflow carries a short configured timeout while the parent
    run is large or unbounded, so only the CHILD limit can stop the slow child.

    door="capability": child reached via register_workflow_capability + a parent step.
    door="subworkflow": child reached via a declarative .subworkflow node.
    """

    child_builder = WorkflowBuilder("slow_child").step("slow_node")
    if child_timeout_s is not None:
        child_builder = child_builder.with_limits(RuntimeLimits(timeout_s=child_timeout_s))
    child = child_builder.build()

    engine = (
        WorkflowEngineBuilder()
        .register_capability("slow_node", _slow_child_node, kind="deterministic")
        .register_workflow(child)
        .build()
    )

    parent_profile = WorkflowProfile(
        workflow_type="parent",
        safety=SafetyPolicy(allowed_side_effects=[]),
        limits=RuntimeLimits(timeout_s=parent_timeout_s) if parent_timeout_s else RuntimeLimits(),
    )

    # register_workflow_capability / register_workflow live on the built WorkflowEngine.
    if door == "capability":
        engine.register_workflow_capability("run_child", "slow_child")
        parent = WorkflowBuilder("parent").step("run_child").build()
    elif door == "subworkflow":
        parent = WorkflowBuilder("parent").subworkflow("run_child", workflow=child).build()
    else:  # pragma: no cover - test wiring guard
        raise ValueError(door)

    engine.register_workflow(parent, profile=parent_profile)
    return engine


def _child_window_events(result):
    return [e for e in result.trace if (e.decision or "").startswith("child_window:")]


@pytest.mark.parametrize("door", ["capability", "subworkflow"])
async def test_child_workflow_configured_timeout_bounds_the_child(door):
    """A child with a short configured timeout must be stopped well before an unbounded parent,
    and the CHILD-window owner must be the one that acts (its own limit is the limiting source).
    In 0.11.17 the child runs to completion because _run_inner applies no child window."""

    engine = _child_window_engine(door=door, child_timeout_s=0.3, parent_timeout_s=None, sleep_s=3.0)
    loop = asyncio.get_running_loop()
    start = loop.time()
    result = await engine.run("parent", {"sleep_s": 3.0})
    elapsed = loop.time() - start

    assert elapsed < 1.5, f"[{door}] child ran ~{elapsed:.2f}s; its 0.3s limit was not enforced"
    # Clean cooperative expiry is honest PARTIAL (exact — not "partial or failed").
    assert result.status == "partial", f"[{door}] clean child timeout must be partial, got {result.status}"
    # The child-window OWNER acted, and named its own limit as the limiting source.
    events = _child_window_events(result)
    assert events, f"[{door}] no child_window terminal event was recorded"
    assert events[-1].metadata["limiting_source"] == ["capability_limit"]
    assert events[-1].metadata["configured_timeout_s"] == 0.3


@pytest.mark.parametrize("door", ["capability", "subworkflow"])
async def test_child_no_limit_leaves_ownership_with_the_ancestor(door):
    """A child with NO configured timeout stays bounded by the ancestor window, and the child
    owner does NOT act (canary #4 + Finding-2 differential): no child_window event is emitted, so
    the door's pre-change status/attribution is preserved exactly. The subworkflow door is
    unambiguous — before this change only the top-level runner owned the run deadline (failed)."""
    engine = _child_window_engine(door=door, child_timeout_s=None, parent_timeout_s=0.3)
    loop = asyncio.get_running_loop()
    start = loop.time()
    result = await engine.run("parent", {"sleep_s": 3.0})
    elapsed = loop.time() - start
    assert elapsed < 1.5, f"[{door}] no-limit child ran ~{elapsed:.2f}s; ancestor ceiling not applied"
    assert not _child_window_events(result), (
        f"[{door}] child-window owner stole ownership of an ancestor-owned timeout"
    )
    # Measured baseline (verified, not inferred): with the owner staying out, both doors report
    # the ancestor-owned outcome. The differential that proves this change did not touch the case
    # is the ABSENCE of a child_window event; the observed status is partial on both doors.
    assert result.status == "partial", f"[{door}] ancestor-owned outcome changed: {result.status}"


async def test_tighter_ancestor_wins_and_child_owner_stays_out():
    """A large child timeout can never widen a tighter run remainder, and because the ancestor is
    the limiting source the child owner does NOT add a second inner timer (Finding 2)."""
    engine = _child_window_engine(door="subworkflow", child_timeout_s=10.0, parent_timeout_s=0.3)
    loop = asyncio.get_running_loop()
    start = loop.time()
    result = await engine.run("parent", {"sleep_s": 3.0})
    elapsed = loop.time() - start
    assert elapsed < 1.5, f"child ran ~{elapsed:.2f}s; a 10s child limit widened the 0.3s ancestor"
    assert result.status == "partial", f"run-owned outcome changed: {result.status}"


@pytest.mark.parametrize("door", ["capability", "subworkflow"])
async def test_normal_child_below_breaker_completes_unchanged(door):
    """No regression: a child that finishes well under a generous window completes normally with
    its real output (canary #5). Proves the boundary window does not disturb the healthy path."""
    engine = _child_window_engine(door=door, child_timeout_s=5.0, parent_timeout_s=None, sleep_s=0.02)
    result = await engine.run("parent", {"sleep_s": 0.02})
    assert result.status == "completed", result.error
    # The child's real terminal output survives (no fabricated timeout envelope).
    assert result.output == {"child": "finished"}


async def test_child_timeout_clean_expiry_is_partial_not_failed():
    """A cooperatively cancelled child timeout is honest PARTIAL, not failed (contract)."""
    engine = _child_window_engine(door="capability", child_timeout_s=0.3, parent_timeout_s=None, sleep_s=3.0)
    result = await engine.run("parent", {"sleep_s": 3.0})
    # capability maps child partial -> capability partial -> parent partial.
    assert result.status == "partial", f"clean child timeout should be partial, got {result.status}"


async def test_fanout_partial_isolation_preserves_the_completed_sibling_artifact(tmp_path):
    """Canaries #6 + #8: two child invocations overlap behind a barrier; the slow one exceeds its
    child breaker while the fast one completes and emits a real artifact. The parent is partial, the
    completed sibling's artifact survives BY IDENTITY in the run result, and the finalized
    observation bundle on disk records it as copied.

    (An earlier attempt concluded child artifacts do not propagate; that probe was miswired —
    `CapabilityRuntime.invoke` retains completed-invocation artifacts into the run session before
    graph-state commit, and this test now pins that behaviour under a child-window timeout.)
    """

    from ai_workflow_engine import ObservationConfig

    _EVIDENCE_ARTIFACT_ID = "sibling-evidence-artifact-1"
    evidence = tmp_path / "sibling-evidence.png"
    evidence.write_bytes(b"\x89PNG\r\n\x1a\nsibling")
    bundle_root = tmp_path / "bundles"
    both_started = asyncio.Event()
    arrivals = {"n": 0}

    async def _worker(ctx, payload):
        # Barrier: force the two fanout children to be genuinely in flight together.
        arrivals["n"] += 1
        if arrivals["n"] >= 2:
            both_started.set()
        await asyncio.wait_for(both_started.wait(), timeout=1.0)
        if payload.get("slow"):
            await asyncio.sleep(3.0)  # exceeds the 0.4s child breaker
            return {"never": "reached"}
        return artifact_result(
            {"k": payload.get("k")},
            [
                WorkflowArtifact(
                    artifact_id=_EVIDENCE_ARTIFACT_ID,
                    path=str(evidence),
                    kind="media",
                    source="unit",
                    owner_node="work",
                )
            ],
        )

    child = WorkflowBuilder("evidence_child").step("work").with_limits(
        RuntimeLimits(timeout_s=0.4)
    ).build()
    engine = (
        WorkflowEngineBuilder()
        .with_observation(
            ObservationConfig(
                enabled=True, bundle_dir=str(bundle_root), capture="full", artifacts="copy"
            )
        )
        .register_capability("work", _worker, kind="tool", side_effects=["local_write"])
        .register_workflow(child)
        .build()
    )
    engine.register_workflow_capability("run_child", "evidence_child")
    parent = (
        WorkflowBuilder("fan_parent")
        .step("items")
        .fanout("fan", capability="run_child", items_key="items", max_parallel=2)
        .build()
    )
    engine.register_capability(
        "items",
        lambda ctx, p: [{"k": "fast", "slow": False}, {"k": "slow", "slow": True}],
        kind="deterministic",
    )
    engine.register_workflow(
        parent,
        profile=WorkflowProfile(
            workflow_type="fan_parent", safety=SafetyPolicy(allowed_side_effects=["local_write"])
        ),
    )

    loop = asyncio.get_running_loop()
    start_t = loop.time()
    result = await engine.run("fan_parent", {})
    elapsed = loop.time() - start_t

    assert elapsed < 1.5, f"fanout ran ~{elapsed:.2f}s; the stuck child was not bounded"
    assert result.status == "partial", f"one child timed out; expected partial, got {result.status}"
    assert arrivals["n"] == 2, "the two children did not both start; overlap was not forced"

    # The completed sibling's artifact survives BY EXACT IDENTITY in the run result...
    assert [a.artifact_id for a in result.artifacts] == [_EVIDENCE_ARTIFACT_ID], (
        f"the completed sibling's artifact was lost or substituted: "
        f"{[(a.artifact_id, a.path) for a in result.artifacts]}"
    )
    assert [a.path for a in result.artifacts] == [str(evidence)]
    # ...and THAT SAME id is the copied row in the finalized on-disk bundle (a substituted or
    # deduplicated row cannot satisfy this).
    manifest = json.loads((Path(result.observation_bundle_path) / "artifacts.json").read_text())
    rows = [entry for entry in manifest if entry.get("artifact_id") == _EVIDENCE_ARTIFACT_ID]
    assert len(rows) == 1, f"expected exactly one manifest row for the artifact id: {manifest}"
    assert rows[0].get("copied") is True, f"artifact not copied: {rows[0]}"


async def test_child_window_refuses_synchronous_uninterruptible_work_before_it_runs():
    """Finding 1: the child window is PUBLISHED to nested supervision, so a synchronous
    (enforcement='none') child handler under a finite child limit is refused before it starts —
    the graph fail-safe alone cannot bound work that blocks the event loop. Without publication a
    0.1s child around a 0.6s blocking handler returned only after ~0.78s."""

    def _blocking(ctx, payload):
        import time as _t
        _t.sleep(0.6)  # synchronous, uninterruptible
        return {"child": "finished"}

    child = WorkflowBuilder("sync_child").step("blocking").with_limits(
        RuntimeLimits(timeout_s=0.1)
    ).build()
    engine = (
        WorkflowEngineBuilder()
        .register_capability("blocking", _blocking, kind="deterministic")
        .register_workflow(child)
        .build()
    )
    parent = WorkflowBuilder("parent").subworkflow("run_child", workflow=child).build()
    engine.register_workflow(
        parent, profile=WorkflowProfile(workflow_type="parent", safety=SafetyPolicy(allowed_side_effects=[]))
    )
    loop = asyncio.get_running_loop()
    start = loop.time()
    result = await engine.run("parent", {})
    elapsed = loop.time() - start

    assert elapsed < 0.4, f"sync child ran ~{elapsed:.2f}s; it was not refused before execution"
    assert result.status in ("partial", "failed")


async def test_completed_bounded_child_records_full_window_decision_and_elapsed():
    """Finding 3: a normal bounded child (child limit is the limiting source) records a
    child_window:completed event carrying the configured breaker, effective hard/work limits,
    limiting source, and actual elapsed — not only on timeout."""
    engine = _child_window_engine(door="capability", child_timeout_s=5.0, parent_timeout_s=None, sleep_s=0.02)
    result = await engine.run("parent", {"sleep_s": 0.02})
    assert result.status == "completed", result.error
    events = _child_window_events(result)
    assert events, "a completed bounded child recorded no child_window event"
    ev = events[-1]
    assert ev.decision == "child_window:completed"
    assert ev.metadata["configured_timeout_s"] == 5.0
    assert ev.metadata["effective_hard_s"] == 5.0
    assert ev.metadata["limiting_source"] == ["capability_limit"]
    assert ev.metadata["elapsed_s"] >= 0.0 and ev.elapsed_ms is not None


async def test_stubborn_child_that_ignores_cancellation_is_loud_containment_failed():
    """Blocking contract: a child capability that ignores cancellation and keeps working must be
    a LOUD containment failure, never a clean partial.

    Before the fix, the outer child deadline cancelled the graph, nested supervision detached the
    still-running handler and re-raised ordinary CancelledError, and the graph owner read that as
    an acknowledged stop -> partial in ~0.16s while the work continued. The engine must not claim a
    bounded stop it did not perform.
    """

    finished = {"value": False}

    async def _stubborn(context, payload):
        deadline = asyncio.get_running_loop().time() + 0.6
        while asyncio.get_running_loop().time() < deadline:
            try:
                await asyncio.sleep(0.05)
            except asyncio.CancelledError:
                continue  # ignore every cancellation and keep working
        finished["value"] = True
        return {"child": "finished"}

    child = WorkflowBuilder("stubborn_child").step("stubborn").with_limits(
        RuntimeLimits(timeout_s=0.2)
    ).build()
    engine = (
        WorkflowEngineBuilder()
        .register_capability("stubborn", _stubborn, kind="deterministic")
        .register_workflow(child)
        .build()
    )
    parent = WorkflowBuilder("parent").subworkflow("run_child", workflow=child).build()
    engine.register_workflow(
        parent, profile=WorkflowProfile(workflow_type="parent", safety=SafetyPolicy(allowed_side_effects=[]))
    )
    result = await engine.run("parent", {})

    assert result.status == "failed", (
        f"a child that ignored cancellation must be loud containment failed, got {result.status}"
    )
    # The point of the contract: the engine reported a LOUD failure precisely because the work had
    # NOT finished. A clean partial here would be a claim the engine never performed.
    assert finished["value"] is False, "setup invalid: the handler completed before the breaker"
    events = _child_window_events(result)
    assert events and events[-1].decision == "child_window:failed"
    assert events[-1].severity == "error"
    assert events[-1].metadata["graph_failsafe_containment_failed"] is True
    # The detached handler must actually finish; a silent poll timeout would hide a leak.
    for _ in range(200):
        if finished["value"]:
            break
        await asyncio.sleep(0.02)
    assert finished["value"] is True, (
        "the detached stubborn handler never settled; it leaked past the test"
    )


async def test_child_window_spans_retries_and_is_not_reset_per_attempt():
    """Canary #5: retries consume ONE shared child window, never a fresh window per attempt.

    Step retries are node-level (``step(retry=Retry(...))``) — an earlier version wrongly used
    RuntimeLimits.max_retries and executed exactly ONE attempt, so it proved nothing. Here the node
    retries a failing handler whose CUMULATIVE attempts exceed the child breaker; the test asserts
    at least two real attempts occurred and that the outer child window (not retry exhaustion) is
    what stopped the run.
    """

    from ai_workflow_engine.workflow import Retry

    calls = {"n": 0}

    async def _slow_flaky(ctx, payload):
        calls["n"] += 1
        await asyncio.sleep(0.3)
        raise RuntimeError(f"attempt {calls['n']} rejected")

    # 20 x 0.3s = 6s of retry work under a 1s breaker: exhaustion CANNOT be what stops this
    # run. The wider timing geometry also leaves meaningful separation between the nested
    # shrinking-window timeout and the outer child deadline under loaded CI.
    child = (
        WorkflowBuilder("retry_child")
        .step("flaky", retry=Retry(max_attempts=20))
        .with_limits(RuntimeLimits(timeout_s=1.0))
        .build()
    )
    engine = (
        WorkflowEngineBuilder()
        .register_capability("flaky", _slow_flaky, kind="deterministic")
        .register_workflow(child)
        .build()
    )
    parent = WorkflowBuilder("parent").subworkflow("run_child", workflow=child).build()
    engine.register_workflow(
        parent, profile=WorkflowProfile(workflow_type="parent", safety=SafetyPolicy(allowed_side_effects=[]))
    )
    loop = asyncio.get_running_loop()
    start_t = loop.time()
    result = await engine.run("parent", {})
    elapsed = loop.time() - start_t

    # Real retries happened (a per-attempt reset regression is only meaningful if >1 attempt ran).
    assert calls["n"] >= 2, f"retry canary executed only {calls['n']} attempt(s); it proves nothing"
    assert calls["n"] < 20, "retries exhausted; the breaker never fired, so nothing is proven"
    # The WINDOW stopped it, not retry exhaustion. Note the mechanism: because the child window is
    # PUBLISHED, each nested attempt is bounded by the SHRINKING remainder, so attempts consume one
    # shared budget and stop early — the child graph then finishes just inside the window (a
    # `child_window:completed` event with elapsed ~= the work budget). That is the shared-deadline
    # contract; a per-attempt RESET would instead allow ~20 x 0.12s of work.
    assert result.status == "partial", f"the shared window must stop this run, got {result.status}"
    # TWO-LAYER observation truth, locked exactly:
    #  (inner) the nested capability records the real timeout as a PARTIAL node outcome, because
    #          the published window shrinks with each attempt;
    #  (outer) the child graph then settles INSIDE its own breaker, so the owner records
    #          child_window:completed — forcing the owner to "partial" would misstate which timer
    #          fired.
    inner = [
        e
        for e in result.trace
        if e.node == "flaky"
        and e.decision == "partial"
        and e.metadata.get("timeout_reason") == "execution_window_exceeded"
    ]
    assert inner, "the nested capability recorded no execution-window timeout"
    inner_window = inner[-1].metadata["execution_window"]
    assert inner_window["limiting_sources"] == ["parent_window"], inner_window
    assert "parent_soft_remaining" in inner_window["clamps"], inner_window
    events = _child_window_events(result)
    assert events, "the child window did not own this run"
    owner_event = events[-1]
    assert owner_event.decision == "child_window:completed", (
        "expected the child graph to settle inside its own breaker while nested work recorded the "
        f"timeout; got {owner_event.decision}. (Observed once under heavy instrumentation load as "
        "child_window:partial — if this fails on loaded CI it means the outer timer won the race, "
        "not that the shared-window contract broke.)"
    )
    assert owner_event.metadata["limiting_source"] == ["capability_limit"]
    assert owner_event.metadata["elapsed_s"] <= owner_event.metadata["effective_hard_s"] + 0.25, (
        f"child ran past its own window: {owner_event.metadata}"
    )
    assert elapsed < 2.0, f"child ran ~{elapsed:.2f}s; retries appear to reset the window per attempt"


async def test_child_window_reaps_process_backed_descendant(tmp_path):
    """Canary #9: a real engine-owned process under a bounded child is terminated and reaped, and
    its descendant does not escape.

    An earlier version asserted only that a delayed marker was absent — it passed in ~20ms with a
    nonexistent executable, proving neither spawn nor reap. This requires POSITIVE start evidence
    (the parent writes its own pid, the descendant writes its pid) before asserting cleanup, so a
    spawn failure can no longer masquerade as successful containment.
    """

    from ai_workflow_engine import ExternalProcessCapability
    from ai_workflow_engine.engine.external import ExternalProcessRequest

    started = tmp_path / "parent-started.pid"
    descendant_pid_file = tmp_path / "descendant.pid"
    escaped = tmp_path / "descendant-escaped.txt"

    child_script = (
        "import os,sys,time; from pathlib import Path; "
        "Path(sys.argv[1]).write_text(str(os.getpid())); "
        "time.sleep(1.5); Path(sys.argv[2]).write_text('escaped')"
    )
    parent_script = (
        "import os,subprocess,sys,time; from pathlib import Path; "
        "subprocess.Popen([sys.executable, '-S', '-c', sys.argv[1], sys.argv[2], sys.argv[3]]); "
        "Path(sys.argv[4]).write_text(str(os.getpid())); "
        "print('spawned', flush=True); time.sleep(30)"
    )

    child = WorkflowBuilder("proc_child").step("run_process").with_limits(
        RuntimeLimits(timeout_s=0.5)
    ).build()
    engine = (
        WorkflowEngineBuilder()
        .register_capability(
            "run_process",
            ExternalProcessCapability(name="run_process", side_effects=["external_call"]),
        )
        .register_workflow(child)
        .build()
    )
    parent = WorkflowBuilder("parent").subworkflow("run_child", workflow=child).build()
    engine.register_workflow(
        parent,
        profile=WorkflowProfile(
            workflow_type="parent", safety=SafetyPolicy(allowed_side_effects=["external_call"])
        ),
    )
    result = await engine.run(
        "parent",
        ExternalProcessRequest(
            command=[
                sys.executable,
                # These two synthetic programs use ONLY stdlib. Do not spend
                # their unchanged 0.5s containment window on site/.pth hooks.
                "-S",
                "-c",
                parent_script,
                child_script,
                str(descendant_pid_file),
                str(escaped),
                str(started),
            ],
        ),
    )

    # POSITIVE start evidence first: a spawn failure must not pass this test.
    assert started.exists(), "the process never started; this test would prove nothing about reaping"
    assert descendant_pid_file.exists(), "the descendant never started; cleanup is unproven"
    parent_pid = int(started.read_text())
    descendant_pid = int(descendant_pid_file.read_text())

    # The CHILD WINDOW (not an unrelated process failure) bounded it: exact status + owner
    # attribution. The published window bounds the process AT THE CAPABILITY DOOR, so the child
    # graph settles inside its own window and the owner event records the enforced decision.
    assert result.status == "partial", f"expected the child window to bound this, got {result.status}"
    events = _child_window_events(result)
    assert events, "process cleanup was not attributed to the child window"
    assert events[-1].metadata["limiting_source"] == ["capability_limit"]
    assert events[-1].metadata["configured_timeout_s"] == 0.5

    # Both the owned process and its descendant are gone, and the descendant never completed.
    await asyncio.sleep(1.8)
    for label, pid in (("owned process", parent_pid), ("descendant", descendant_pid)):
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            continue
        raise AssertionError(f"{label} pid {pid} survived the child execution window")
    assert not escaped.exists(), "a descendant escaped the child execution window"


async def test_child_window_preserves_per_child_usage_attribution_in_concurrent_fanout():
    """Canary #8 (full contract): two child invocations forced to overlap, one performing a REAL
    node-level retry, each attempt emitting usage through the real usage door.

    Asserts the consumer's scenario correlation, the attempt sequence, per-attempt invocation
    identity, the exact event count (no duplication), and exact aggregate totals — an earlier
    version hand-authored two ids with no retry and proved only that two events aggregate.
    """

    from ai_workflow_engine.usage_events import record_usage_event
    from ai_workflow_engine.workflow import Retry

    both_started = asyncio.Event()
    arrivals = {"n": 0}
    attempts = {"fast": 0, "flaky": 0}

    async def _overlap(context, payload):
        """Non-retried overlap fence: serialization must fail before metered work starts."""

        arrivals["n"] += 1
        if arrivals["n"] >= 2:
            both_started.set()
        await asyncio.wait_for(both_started.wait(), timeout=2.0)
        return payload

    async def _metered(context, payload):
        scenario = payload.get("scenario")
        attempts[scenario] += 1
        attempt_no = attempts[scenario]
        # Real usage door, one event per ATTEMPT, carrying consumer scenario correlation.
        record_usage_event(
            WorkflowUsageEvent(
                node="metered",
                operation="chat",
                input_tokens=10,
                output_tokens=5,
                total_tokens=15,
                attempt=attempt_no,
                invocation_id=f"inv-{scenario}-{attempt_no}",
                metadata={"scenario": scenario},
            )
        )
        if scenario == "flaky" and attempt_no == 1:
            raise RuntimeError("first attempt rejected; retry")
        return {"scenario": scenario, "attempt": attempt_no}

    child = (
        WorkflowBuilder("metered_child")
        .step("overlap")
        .step("metered", retry=Retry(max_attempts=3))
        .with_limits(RuntimeLimits(timeout_s=5.0))
        .build()
    )
    engine = (
        WorkflowEngineBuilder()
        .register_capability("overlap", _overlap, kind="deterministic")
        .register_capability("metered", _metered, kind="llm")
        .register_workflow(child)
        .build()
    )
    engine.register_workflow_capability("run_child", "metered_child")
    parent = (
        WorkflowBuilder("fan_parent")
        .step("items")
        .fanout("fan", capability="run_child", items_key="items", max_parallel=2)
        .build()
    )
    engine.register_capability(
        "items",
        lambda ctx, p: [{"scenario": "fast"}, {"scenario": "flaky"}],
        kind="deterministic",
    )
    engine.register_workflow(
        parent, profile=WorkflowProfile(workflow_type="fan_parent", safety=SafetyPolicy(allowed_side_effects=[]))
    )

    result = await engine.run("fan_parent", {})

    assert result.status == "completed", result.error
    # Overlap is proven by the loud barrier above (serialised execution never reaches this line).
    assert arrivals["n"] >= 2, "the children did not overlap; concurrency was not forced"
    assert attempts["flaky"] == 2, f"the flaky child did not really retry: {attempts}"

    metered = [e for e in result.usage.events if e.node == "metered"]
    # Exact count: fast(1) + flaky(2 attempts) = 3 events, no duplication, none dropped.
    assert len(metered) == 3, f"expected 3 usage events (1 fast + 2 flaky attempts), got {len(metered)}"
    # Per-attempt invocation identity is preserved and distinct.
    assert {e.invocation_id for e in metered} == {"inv-fast-1", "inv-flaky-1", "inv-flaky-2"}
    # Consumer scenario correlation survives concurrent execution (no cross-child attribution).
    by_scenario = {}
    for event in metered:
        by_scenario.setdefault(event.metadata["scenario"], []).append(event.attempt)
    assert sorted(by_scenario["flaky"]) == [1, 2], f"attempt sequence collapsed: {by_scenario}"
    assert by_scenario["fast"] == [1], f"fast child attribution drifted: {by_scenario}"
    # Exact aggregate over all three attempts.
    assert result.usage.input_tokens == 30 and result.usage.output_tokens == 15, (
        f"aggregate drifted: in={result.usage.input_tokens} out={result.usage.output_tokens}"
    )


def test_child_window_uses_the_current_trace_sink_after_a_consumer_rebind():
    """The owner must resolve runtime.trace_sink at RECORD time. Consumers rebind the sink after
    engine construction (the pilots.py pattern locked by test_capability_observation.py); freezing
    it in the constructor would send child-window events to a stale sink."""

    from types import SimpleNamespace

    from ai_workflow_engine.child_window import ChildWorkflowWindow
    from ai_workflow_engine.execution_window import (
        ExecutionWindowInputs,
        resolve_execution_window,
    )

    class _Sink:
        def __init__(self):
            self.events = []

        def record(self, event):
            self.events.append(event)

    original, replacement = _Sink(), _Sink()
    runtime = SimpleNamespace(trace_sink=original)
    owner = ChildWorkflowWindow(runtime)

    runtime.trace_sink = replacement  # consumer swap AFTER construction

    decision = resolve_execution_window(
        ExecutionWindowInputs(capability_timeout_s=1.0), enforcement="cooperative"
    )
    definition = WorkflowBuilder("rebind_child").step("node").build()
    owner._record(definition, decision, 0.01, status="completed", reason=None)

    assert not original.events, "child-window event went to the stale (frozen) sink"
    assert len(replacement.events) == 1, "child-window event did not reach the rebound sink"
    assert replacement.events[0].decision == "child_window:completed"
