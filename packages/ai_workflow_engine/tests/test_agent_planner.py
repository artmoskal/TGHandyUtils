import json

import pytest
from pydantic import BaseModel

from ai_workflow_engine import (
    AgentCapability,
    FullReplayMemory,
    ImageEvictingMemory,
    InMemoryDetailSink,
    InMemoryTraceSink,
    LLMAgentPlanner,
    LLMRequest,
    LLMResponse,
    ReplayPlanner,
    ToolCallRequest,
    ToolSpec,
    WEAK_MODEL_CLEANER,
    WorkflowBuilder,
    WorkflowEngineBuilder,
    build_llm_agent_capability,
    render_full_replay_messages,
)
from ai_workflow_engine._runtime_state import observation_capture_scope
from ai_workflow_engine.engine.capabilities import CapabilityRegistry, CapabilityRuntime
from ai_workflow_engine.models import (
    AgentRunRequest,
    AgentToolCall,
    AgentToolStep,
    CapabilityContext,
    CapabilityResult,
    CapabilitySpec,
    EvidenceRef,
    RuntimeLimits,
    WorkflowGoal,
    WorkflowRunContext,
    WorkflowUsageSummary,
)
from ai_workflow_engine.observability_capture import ObservationCapture
from ai_workflow_engine.budget import WorkflowBudget, WorkflowBudgetExceeded, WorkflowUsageContext
from ai_workflow_engine.budget import workflow_usage_scope
from ai_workflow_engine.transport_models import ImageInput

pytestmark = pytest.mark.unit


class Caption(BaseModel):
    caption: str


class NavigateInput(BaseModel):
    url: str


class ScriptedLLM:
    def __init__(self, *responses: LLMResponse):
        self.responses = list(responses)
        self.requests: list[LLMRequest] = []

    async def __call__(self, request: LLMRequest) -> LLMResponse:
        self.requests.append(request)
        if not self.responses:
            raise AssertionError("unexpected LLM call")
        return self.responses.pop(0)


def _context(*, max_steps: int = 8) -> CapabilityContext:
    return CapabilityContext(
        goal=WorkflowGoal(workflow_type="agent_test", objective="exercise agent"),
        run_context=WorkflowRunContext(workflow_id="wf-agent", workflow_type="agent_test"),
        usage_summary=WorkflowUsageSummary(),
        limits=RuntimeLimits(max_steps=max_steps),
    )


def _tool_specs() -> dict[str, ToolSpec]:
    return {
        "navigate": ToolSpec(
            name="navigate",
            description="Open a URL",
            input_schema={"type": "object", "properties": {"url": {"type": "string"}}},
        ),
        "screenshot": ToolSpec(
            name="screenshot",
            description="Capture a screenshot",
            input_schema={"type": "object", "properties": {"selector": {"type": "string"}}},
        ),
    }


def _tool_runtime(*, screenshot_output=None) -> tuple[CapabilityRuntime, list[tuple[str, object]]]:
    calls: list[tuple[str, object]] = []
    registry = CapabilityRegistry()

    async def navigate(_context, payload):
        calls.append(("navigate", payload))
        return CapabilityResult(status="accepted", output={"url": payload["url"], "loaded": True})

    async def screenshot(_context, payload):
        calls.append(("screenshot", payload))
        output = screenshot_output
        if output is None:
            output = ImageInput(source="base64", data="c2NyZWVuc2hvdA==", media_type="image/png", role="screenshot")
        return CapabilityResult(status="accepted", output=output)

    registry.register(CapabilitySpec(name="navigate", kind="tool", description="Open a URL"), navigate)
    registry.register(CapabilitySpec(name="screenshot", kind="tool", description="Capture a screenshot"), screenshot)
    return CapabilityRuntime(registry), calls


def _planner(client: ScriptedLLM, **kwargs) -> LLMAgentPlanner:
    return LLMAgentPlanner(
        client,
        tool_specs=_tool_specs(),
        system_prompt="Use the available tools when needed.",
        output_model=Caption,
        node_name="agent_brain",
        **kwargs,
    )


def _messages_json(messages) -> str:
    return json.dumps([message.model_dump(mode="json") for message in messages], sort_keys=True)


async def test_llm_agent_planner_runs_scripted_tool_loop_with_image_result_and_usage():
    client = ScriptedLLM(
        LLMResponse(
            tool_calls=[ToolCallRequest(call_id="nav-1", name="navigate", arguments={"url": "https://example.test"})],
            model="fake-agent",
            input_tokens=10,
            output_tokens=2,
            total_tokens=12,
        ),
        LLMResponse(
            tool_calls=[ToolCallRequest(call_id="shot-1", name="screenshot", arguments={"selector": "body"})],
            model="fake-agent",
            input_tokens=12,
            output_tokens=2,
            total_tokens=14,
        ),
        LLMResponse(
            text='{"caption": "page is visible"}',
            model="fake-agent",
            input_tokens=20,
            output_tokens=5,
            total_tokens=25,
        ),
    )
    tool_runtime, calls = _tool_runtime()
    capability = AgentCapability(_planner(client), tool_runtime)
    context = _context()
    request = AgentRunRequest(
        prompt="Open the page and inspect it.",
        allowed_tools=["navigate", "screenshot"],
        max_steps=5,
    )

    usage_context = WorkflowUsageContext(context.run_context, context.usage_summary, WorkflowBudget())
    with workflow_usage_scope(usage_context):
        result = await capability(context, request)

    assert result.status == "accepted"
    assert result.output.status == "completed"
    assert result.output.output.caption == "page is visible"
    assert calls == [("navigate", {"url": "https://example.test"}), ("screenshot", {"selector": "body"})]
    assert len(client.requests) == 3
    assert [event.node for event in context.usage_summary.events] == ["agent_brain", "agent_brain", "agent_brain"]

    third_request = client.requests[2]
    assert third_request.messages[0].role == "system"
    assert third_request.messages[1].content == "Open the page and inspect it."
    screenshot_turn = third_request.messages[-1]
    assert screenshot_turn.role == "tool"
    assert screenshot_turn.tool_results[0].images[0].media_type == "image/png"


async def test_llm_agent_planner_respects_agent_tool_call_cap_after_decision():
    client = ScriptedLLM(
        LLMResponse(tool_calls=[ToolCallRequest(call_id="nav-1", name="navigate", arguments={"url": "x"})]),
        LLMResponse(tool_calls=[ToolCallRequest(call_id="shot-1", name="screenshot", arguments={})]),
    )
    tool_runtime, calls = _tool_runtime()
    capability = AgentCapability(_planner(client), tool_runtime)
    context = _context()
    request = AgentRunRequest(
        prompt="Use too many tools.",
        allowed_tools=["navigate", "screenshot"],
        max_steps=5,
        max_tool_calls=1,
    )

    with workflow_usage_scope(WorkflowUsageContext(context.run_context, context.usage_summary, WorkflowBudget())):
        result = await capability(context, request)

    assert result.status == "partial"
    assert result.output.status == "truncated"
    assert len(result.output.steps) == 1
    assert calls == [("navigate", {"url": "x"})]
    assert len(client.requests) == 2


async def test_llm_agent_planner_does_not_duplicate_tool_allow_list_enforcement():
    client = ScriptedLLM(
        LLMResponse(tool_calls=[ToolCallRequest(call_id="bad-1", name="forbidden", arguments={"x": 1})])
    )
    planner = _planner(client)
    context = _context()

    with workflow_usage_scope(WorkflowUsageContext(context.run_context, context.usage_summary, WorkflowBudget())):
        decision = await planner.next_step(
            context,
            AgentRunRequest(prompt="Try a forbidden tool.", allowed_tools=["navigate"]),
            [],
        )

    assert decision.action == "tool"
    assert decision.tool_name == "forbidden"
    assert decision.payload == {"x": 1}


async def test_llm_agent_planner_budget_failure_surfaces_through_capability_runtime():
    client = ScriptedLLM(
        LLMResponse(tool_calls=[ToolCallRequest(call_id="nav-1", name="navigate", arguments={"url": "x"})]),
        LLMResponse(tool_calls=[ToolCallRequest(call_id="shot-1", name="screenshot", arguments={})]),
        LLMResponse(text='{"caption": "would exceed"}'),
    )
    tool_runtime, _calls = _tool_runtime()
    agent = AgentCapability(_planner(client), tool_runtime)
    registry = CapabilityRegistry()
    registry.register(agent.spec, agent)
    runtime = CapabilityRuntime(registry)
    context = _context()
    request = AgentRunRequest(
        prompt="Open and inspect.",
        allowed_tools=["navigate", "screenshot"],
        max_steps=5,
    )

    usage_context = WorkflowUsageContext(
        context.run_context,
        context.usage_summary,
        WorkflowBudget(max_text_calls=2),
    )
    with workflow_usage_scope(usage_context):
        result = await runtime.invoke(agent.spec.name, request, context)

    assert result.status == "failed"
    assert "max_text_calls" in (result.error or "")
    assert len(client.requests) == 2
    assert len(context.usage_summary.events) == 2


async def test_llm_agent_planner_repairs_malformed_finish_json_with_pre_parse_cleaner():
    client = ScriptedLLM(
        LLMResponse(text="not json", input_tokens=1, output_tokens=1, total_tokens=2),
        LLMResponse(
            text='<think>draft</think>\n```json\n{"caption": "fixed"}\n```',
            input_tokens=1,
            output_tokens=1,
            total_tokens=2,
        ),
    )
    planner = _planner(client, pre_parse=WEAK_MODEL_CLEANER, max_repair_rounds=1)
    context = _context()

    with workflow_usage_scope(WorkflowUsageContext(context.run_context, context.usage_summary, WorkflowBudget())):
        decision = await planner.next_step(
            context,
            AgentRunRequest(prompt="Return a caption.", allowed_tools=[]),
            [],
        )

    assert decision.action == "finish"
    assert decision.output.caption == "fixed"
    assert len(client.requests) == 2
    assert "previous structured-output response was invalid" in client.requests[1].messages[-1].content
    assert len(context.usage_summary.events) == 2


async def test_llm_agent_planner_enforces_image_cap_on_tool_result_images_before_call():
    image = ImageInput(source="base64", data="c2NyZWVuc2hvdA==", media_type="image/png", role="screenshot")
    history = [
        AgentToolStep(
            call=AgentToolCall(tool_name="screenshot", payload={}, rationale="capture"),
            status="accepted",
            output=image,
        )
    ]
    client = ScriptedLLM(LLMResponse(text='{"caption": "unreached"}'))
    planner = _planner(client)
    context = _context()
    usage_context = WorkflowUsageContext(
        context.run_context,
        context.usage_summary,
        WorkflowBudget(max_images_per_call=0),
    )

    with workflow_usage_scope(usage_context):
        with pytest.raises(WorkflowBudgetExceeded, match="max_images_per_call"):
            await planner.next_step(
                context,
                AgentRunRequest(prompt="Inspect screenshot.", allowed_tools=["screenshot"]),
                history,
            )

    assert client.requests == []


async def test_llm_agent_planner_loads_image_evidence_refs_at_call_boundary():
    evidence = EvidenceRef(
        ref_id="shot-1",
        role="screenshot",
        uri="memory://shot-1",
        media_type="image/png",
    )
    history = [
        AgentToolStep(
            call=AgentToolCall(tool_name="screenshot", payload={}, rationale="capture"),
            status="accepted",
            output={"artifact": evidence},
        )
    ]
    loaded: list[EvidenceRef] = []

    def load_image(ref: EvidenceRef) -> bytes:
        loaded.append(ref)
        return b"shot-bytes"

    client = ScriptedLLM(LLMResponse(text='{"caption": "loaded"}'))
    planner = _planner(client, image_loader=load_image)
    context = _context()

    with workflow_usage_scope(WorkflowUsageContext(context.run_context, context.usage_summary, WorkflowBudget())):
        decision = await planner.next_step(
            context,
            AgentRunRequest(prompt="Inspect screenshot evidence.", allowed_tools=["screenshot"]),
            history,
        )

    assert decision.action == "finish"
    assert decision.output.caption == "loaded"
    assert loaded == [evidence]
    image = client.requests[0].messages[-1].tool_results[0].images[0]
    assert image.source == "base64"
    assert image.data == "c2hvdC1ieXRlcw=="
    assert image.media_type == "image/png"
    assert image.role == "screenshot"
    assert image.metadata == {"evidence_ref_id": "shot-1"}


def test_full_replay_memory_matches_direct_history_renderer_byte_for_byte():
    evidence = EvidenceRef(
        ref_id="shot-1",
        role="screenshot",
        uri="memory://shot-1",
        media_type="image/png",
    )
    history = [
        AgentToolStep(
            call=AgentToolCall(tool_name="navigate", payload={"url": "https://example.test"}, rationale="open"),
            status="accepted",
            output={"url": "https://example.test", "loaded": True},
        ),
        AgentToolStep(
            call=AgentToolCall(tool_name="screenshot", payload={"selector": "body"}, rationale="capture"),
            status="accepted",
            output={"artifact": evidence, "observation": "page is visible"},
        ),
    ]

    def load_image(_ref: EvidenceRef) -> bytes:
        return b"shot-bytes"

    planner = _planner(ScriptedLLM(), image_loader=load_image, memory=FullReplayMemory())
    request = AgentRunRequest(prompt="Inspect screenshot evidence.", allowed_tools=["navigate", "screenshot"])

    direct = render_full_replay_messages(request, history, planner._memory_render_context())
    via_memory = planner._messages_from_history(request, history)

    assert _messages_json(via_memory) == _messages_json(direct)
    assert via_memory[-1].tool_results[0].images[0].fingerprint() == direct[-1].tool_results[0].images[0].fingerprint()


async def test_llm_agent_planner_capture_off_records_no_pseudo_detail():
    trace = InMemoryTraceSink()
    details = InMemoryDetailSink()
    client = ScriptedLLM(LLMResponse(text='{"caption": "done"}'))
    planner = _planner(client, trace_sink=trace, detail_sink=details)
    context = _context()

    with workflow_usage_scope(WorkflowUsageContext(context.run_context, context.usage_summary, WorkflowBudget())):
        decision = await planner.next_step(
            context,
            AgentRunRequest(prompt="SECRET prompt", allowed_tools=[]),
            [],
        )

    assert decision.action == "finish"
    event = next(item for item in trace.events if item.phase == "memory:projection")
    assert event.detail_refs == []
    assert event.metadata["memory_mode"] == "FullReplayMemory"
    assert event.metadata["message_count"] == 2
    assert details.details == []
    assert "SECRET prompt" not in event.model_dump_json()


async def test_llm_agent_planner_memory_projection_full_capture_fingerprints_images():
    trace = InMemoryTraceSink()
    details = InMemoryDetailSink()
    client = ScriptedLLM(LLMResponse(text='{"caption": "done"}'))
    planner = _planner(
        client,
        trace_sink=trace,
        detail_sink=details,
        capture_detail_text=True,
    )
    context = _context()
    history = [
        AgentToolStep(
            call=AgentToolCall(tool_name="screenshot", payload={}, rationale="capture"),
            status="accepted",
            output=ImageInput(
                source="base64",
                data="c2VjcmV0LWJ5dGVz",
                media_type="image/png",
                role="screenshot",
            ),
        )
    ]

    with workflow_usage_scope(WorkflowUsageContext(context.run_context, context.usage_summary, WorkflowBudget())):
        decision = await planner.next_step(
            context,
            AgentRunRequest(prompt="Inspect image.", allowed_tools=[]),
            history,
        )

    assert decision.action == "finish"
    detail = next(item for item in details.details if item.kind == "memory_projection")
    assert detail.body.kind == "json"
    rendered = json.dumps(detail.body.value, sort_keys=True)
    assert "c2VjcmV0LWJ5dGVz" not in rendered
    assert "fingerprint" in rendered


async def test_llm_agent_planner_records_prompt_and_response_details_when_full_capture_enabled():
    trace = InMemoryTraceSink()
    details = InMemoryDetailSink()
    client = ScriptedLLM(LLMResponse(text='{"caption": "done"}', model="unit-agent", total_tokens=5))
    planner = _planner(
        client,
        trace_sink=trace,
        detail_sink=details,
        capture_detail_text=True,
    )
    context = _context()

    with workflow_usage_scope(WorkflowUsageContext(context.run_context, context.usage_summary, WorkflowBudget())):
        decision = await planner.next_step(
            context,
            AgentRunRequest(prompt="Agent prompt", allowed_tools=[]),
            [],
        )

    assert decision.action == "finish"
    kinds = [detail.kind for detail in details.details]
    assert "rendered_prompt" in kinds
    assert "llm_response" in kinds
    prompt_detail = next(detail for detail in details.details if detail.kind == "rendered_prompt")
    response_detail = next(detail for detail in details.details if detail.kind == "llm_response")
    assert prompt_detail.body.kind == "json"
    assert response_detail.body.kind == "json"
    assert "Agent prompt" in json.dumps(prompt_detail.body.value)
    assert response_detail.body.value["text"] == '{"caption": "done"}'


async def test_llm_agent_planner_prefers_ambient_observation_capture():
    ambient_trace = InMemoryTraceSink()
    ambient_details = InMemoryDetailSink()
    client = ScriptedLLM(LLMResponse(text='{"caption": "done"}', model="unit-agent", total_tokens=5))
    planner = _planner(client)  # private planner capture is off; ambient run capture should win.
    context = _context()
    capture = ObservationCapture(ambient_trace, detail_sink=ambient_details, mode="full")

    with observation_capture_scope(capture):
        with workflow_usage_scope(WorkflowUsageContext(context.run_context, context.usage_summary, WorkflowBudget())):
            decision = await planner.next_step(
                context,
                AgentRunRequest(prompt="Ambient prompt", allowed_tools=[]),
                [],
            )

    assert decision.action == "finish"
    kinds = [detail.kind for detail in ambient_details.details]
    assert "memory_projection" in kinds
    assert "rendered_prompt" in kinds
    assert "llm_response" in kinds
    assert any(event.phase == "llm:request" for event in ambient_trace.events)


def test_image_evicting_memory_keeps_recent_image_refs_and_audits_evicted_turns():
    old_ref = EvidenceRef(
        ref_id="shot-old",
        role="screenshot",
        uri="memory://shot-old",
        media_type="image/png",
        metadata={"fingerprint": {"sha12": "oldabc", "length": 10}},
    )
    new_ref = EvidenceRef(
        ref_id="shot-new",
        role="screenshot",
        uri="memory://shot-new",
        media_type="image/png",
        metadata={"fingerprint": {"sha12": "newabc", "length": 11}},
    )
    history = [
        AgentToolStep(
            call=AgentToolCall(tool_name="screenshot", payload={"selector": "#old"}, rationale="old"),
            status="accepted",
            output={"artifact": old_ref, "observation": "old frame"},
        ),
        AgentToolStep(
            call=AgentToolCall(tool_name="screenshot", payload={"selector": "#new"}, rationale="new"),
            status="accepted",
            output={"artifact": new_ref, "observation": "new frame"},
        ),
    ]
    loaded: list[EvidenceRef] = []

    def load_image(ref: EvidenceRef) -> bytes:
        loaded.append(ref)
        return f"bytes:{ref.ref_id}".encode()

    planner = _planner(
        ScriptedLLM(),
        image_loader=load_image,
        memory={"mode": "image_evicting", "keep_last_images": 1},
    )

    messages = planner._messages_from_history(
        AgentRunRequest(prompt="Inspect frames.", allowed_tools=["screenshot"]),
        history,
    )

    tool_messages = [message for message in messages if message.role == "tool"]
    old_tool = tool_messages[0].tool_results[0]
    new_tool = tool_messages[1].tool_results[0]
    assert old_tool.images == []
    assert "memory:image_evicted" in old_tool.content
    assert "memory://shot-old" in old_tool.content
    assert "oldabc" in old_tool.content
    assert len(new_tool.images) == 1
    assert new_tool.images[0].metadata == {"evidence_ref_id": "shot-new"}
    assert loaded == [new_ref]


def test_image_evicting_memory_fails_loud_without_safe_evidence_ref():
    history = [
        AgentToolStep(
            call=AgentToolCall(tool_name="screenshot", payload={}, rationale="capture"),
            status="accepted",
            output=ImageInput(source="base64", data="aW1hZ2U=", media_type="image/png", role="screenshot"),
        )
    ]
    planner = _planner(ScriptedLLM(), memory=ImageEvictingMemory(keep_last_images=0))

    with pytest.raises(ValueError, match="without an EvidenceRef"):
        planner._messages_from_history(
            AgentRunRequest(prompt="Inspect frames.", allowed_tools=["screenshot"]),
            history,
        )


def test_image_evicting_memory_kept_evidence_requires_loader():
    history = [
        AgentToolStep(
            call=AgentToolCall(tool_name="screenshot", payload={}, rationale="capture"),
            status="accepted",
            output=EvidenceRef(
                ref_id="shot-1",
                role="screenshot",
                uri="memory://shot-1",
                media_type="image/png",
            ),
        )
    ]
    planner = _planner(ScriptedLLM(), memory=ImageEvictingMemory(keep_last_images=1))

    with pytest.raises(ValueError, match="no image_loader"):
        planner._messages_from_history(
            AgentRunRequest(prompt="Inspect frames.", allowed_tools=["screenshot"]),
            history,
        )


def test_llm_agent_planner_logs_invalid_image_shaped_tool_outputs(caplog):
    planner = _planner(ScriptedLLM())

    caplog.set_level("WARNING", logger="ai_workflow_engine.engine.agent_planner")
    images = planner._images_from_output(
        {"source": "base64", "data": "not-image-enough", "media_type": 123, "role": "screenshot"}
    )

    assert images == []
    assert "agent_planner_invalid_image_output" in caplog.text
    assert "media_type" in caplog.text


async def test_build_llm_agent_capability_derives_tool_specs_and_runs_episode():
    client = ScriptedLLM(
        LLMResponse(tool_calls=[ToolCallRequest(call_id="nav-1", name="navigate", arguments={"url": "x"})]),
        LLMResponse(text='{"caption": "built"}'),
    )
    registry = CapabilityRegistry()
    calls: list[NavigateInput] = []

    async def navigate(_context, payload: NavigateInput):
        calls.append(payload)
        return CapabilityResult(status="accepted", output={"url": payload.url, "loaded": True})

    registry.register(
        CapabilitySpec(
            name="navigate",
            kind="tool",
            description="Open a typed URL",
            input_model=NavigateInput,
        ),
        navigate,
    )
    capability = build_llm_agent_capability(
        client,
        registry,
        allowed_tools=["navigate"],
        name="browser_agent",
        system_prompt="Use typed tools.",
        output_model=Caption,
        node_name="builder_agent",
    )
    context = _context()

    with workflow_usage_scope(WorkflowUsageContext(context.run_context, context.usage_summary, WorkflowBudget())):
        result = await capability(
            context,
            AgentRunRequest(prompt="Open x.", allowed_tools=["navigate"], max_steps=3),
        )

    assert capability.spec.name == "browser_agent"
    assert result.status == "accepted"
    assert result.output.output.caption == "built"
    assert calls == [NavigateInput(url="x")]
    tool_spec = client.requests[0].tools[0]
    assert tool_spec.name == "navigate"
    assert tool_spec.description == "Open a typed URL"
    assert tool_spec.input_schema["properties"]["url"]["type"] == "string"


def _compare_step_output(expected: AgentToolStep, live: AgentToolStep) -> str | None:
    if expected.status != live.status:
        return f"status {live.status!r} != recorded {expected.status!r}"
    if expected.call.tool_name != live.call.tool_name:
        return f"tool {live.call.tool_name!r} != recorded {expected.call.tool_name!r}"
    if expected.call.payload != live.call.payload:
        return f"payload {live.call.payload!r} != recorded {expected.call.payload!r}"
    if expected.output != live.output:
        return f"output {live.output!r} != recorded {expected.output!r}"
    return None


async def test_replay_planner_replays_steps_without_llm_usage_and_detects_divergence():
    recorded_steps = [
        AgentToolStep(
            call=AgentToolCall(tool_name="navigate", payload={"url": "https://example.test"}, rationale="open"),
            status="accepted",
            output={"url": "https://example.test", "loaded": True},
        ),
        AgentToolStep(
            call=AgentToolCall(tool_name="screenshot", payload={"selector": "body"}, rationale="capture"),
            status="accepted",
            output={"image": "same"},
        ),
    ]
    context = _context()
    planner = ReplayPlanner(recorded_steps, compare=_compare_step_output)
    capability = AgentCapability(planner, _tool_runtime(screenshot_output={"image": "same"})[0])
    request = AgentRunRequest(
        prompt="Replay.",
        allowed_tools=["navigate", "screenshot"],
        max_steps=5,
    )

    with workflow_usage_scope(WorkflowUsageContext(context.run_context, context.usage_summary, WorkflowBudget())):
        result = await capability(context, request)

    assert result.status == "accepted"
    assert result.output.output == {"replayed_steps": 2, "diverged": False}
    assert [step.call for step in result.output.steps] == [step.call for step in recorded_steps]
    assert context.usage_summary.events == []

    fail_context = _context()
    fail_capability = AgentCapability(
        ReplayPlanner(recorded_steps, compare=_compare_step_output),
        _tool_runtime(screenshot_output={"image": "different"})[0],
    )
    failed = await fail_capability(fail_context, request)
    assert failed.status == "failed"
    assert "output" in (failed.error or "")

    partial_context = _context()
    partial_capability = AgentCapability(
        ReplayPlanner(recorded_steps, on_divergence="finish_partial", compare=_compare_step_output),
        _tool_runtime(screenshot_output={"image": "different"})[0],
    )
    partial = await partial_capability(partial_context, request)
    assert partial.status == "accepted"
    assert partial.output.output["diverged"] is True
    assert "output" in partial.output.output["divergence"]


async def test_planner_preserves_client_reported_notional_cost():
    """A console-style client reports subscription cost via notional_usd (estimated_usd=None);
    the planner must not lose it (cost-honesty: never an unknown when the envelope told us)."""
    from ai_workflow_engine import LLMRequest, LLMResponse
    from ai_workflow_engine.engine.agent_planner import LLMAgentPlanner
    from ai_workflow_engine.models import (
        AgentRunRequest,
        CapabilityContext,
        WorkflowGoal,
        WorkflowRunContext,
        WorkflowUsageSummary,
    )
    from ai_workflow_engine.budget import WorkflowBudget, WorkflowUsageContext, workflow_usage_scope

    async def console_style_client(request: LLMRequest) -> LLMResponse:
        return LLMResponse(
            text='{"label": "done"}',
            model="claude_p",
            estimated_usd=None,
            cost_class="subscription_notional",
            notional_usd=0.0734,
        )

    planner = LLMAgentPlanner(console_style_client, tool_specs={}, node_name="console_planner")
    context = CapabilityContext(
        goal=WorkflowGoal(workflow_type="pilot", objective="x"),
        run_context=WorkflowRunContext(workflow_id="wf-n", workflow_type="pilot"),
    )
    summary = WorkflowUsageSummary()
    usage_context = WorkflowUsageContext(context.run_context, summary, WorkflowBudget())
    with workflow_usage_scope(usage_context):
        decision = await planner.next_step(
            context, AgentRunRequest(prompt="go", subscription_mode=True), history=[]
        )

    assert decision.action == "finish"
    event = summary.events[0]
    assert event.cost_class == "subscription_notional"
    assert event.notional_usd == 0.0734
    assert event.notional_pricing is not None
    assert event.notional_pricing.source == "provider_reported"


async def test_planner_records_structured_codex_usage_retained_on_provider_failure():
    from ai_workflow_engine import LLMRequest
    from ai_workflow_engine.budget import (
        WorkflowBudget,
        WorkflowUsageContext,
        workflow_usage_scope,
    )
    from ai_workflow_engine.engine.agent_planner import LLMAgentPlanner
    from ai_workflow_engine.models import (
        AgentRunRequest,
        CapabilityContext,
        WorkflowGoal,
        WorkflowRunContext,
        WorkflowUsageSummary,
    )
    from ai_workflow_engine.usage_contract import NormalizedTokenUsage

    usage = NormalizedTokenUsage(
        counter_schema="codex_inclusive",
        uncached_input_tokens=100,
        cache_read_input_tokens=20,
        cache_creation_input_tokens=0,
        non_reasoning_output_tokens=20,
        reasoning_output_tokens=10,
        raw_input_tokens=120,
        raw_output_tokens=30,
        raw_total_tokens=150,
    )

    class FailedCodex:
        provider_label = "codex_exec"
        subscription_mode = True
        model = "gpt-5.4-codex"

        async def __call__(self, _request: LLMRequest):
            error = RuntimeError("provider failed after usage")
            error.model = self.model
            error.normalized_usage = usage
            error.usage_error = None
            raise error

    planner = LLMAgentPlanner(FailedCodex(), tool_specs={}, node_name="codex_planner")
    context = CapabilityContext(
        goal=WorkflowGoal(workflow_type="pilot", objective="x"),
        run_context=WorkflowRunContext(workflow_id="wf-failed", workflow_type="pilot"),
    )
    summary = WorkflowUsageSummary()
    usage_context = WorkflowUsageContext(context.run_context, summary, WorkflowBudget())

    with workflow_usage_scope(usage_context):
        with pytest.raises(RuntimeError, match="provider failed"):
            await planner.next_step(
                context,
                AgentRunRequest(prompt="go", subscription_mode=True),
                history=[],
            )

    assert len(summary.events) == 1
    event = summary.events[0]
    assert event.success is False
    assert event.provider == "codex_exec"
    assert event.model == "gpt-5.4-codex"
    assert event.normalized_usage == usage
    assert event.notional_pricing is not None
    assert event.notional_pricing.amount_usd == pytest.approx(0.000705)


async def test_build_llm_agent_capability_joins_the_shared_trace_sink():
    """Episode tool-step traces must land in the SAME sink as the rest of the workflow when the
    engine runtime/sink is passed — no private trace islands."""
    from ai_workflow_engine import InMemoryTraceSink, LLMRequest, LLMResponse, ToolCallRequest
    from ai_workflow_engine.engine.agent_planner import build_llm_agent_capability
    from ai_workflow_engine.engine.capabilities import CapabilityRegistry
    from ai_workflow_engine.models import (
        AgentRunRequest,
        CapabilityContext,
        CapabilitySpec,
        WorkflowGoal,
        WorkflowRunContext,
    )

    registry = CapabilityRegistry()
    registry.register(
        CapabilitySpec(name="probe_tool", kind="tool", description="probe"),
        lambda ctx, payload: {"ok": True},
    )

    calls = {"n": 0}

    async def scripted_llm(request: LLMRequest) -> LLMResponse:
        calls["n"] += 1
        if calls["n"] == 1:
            return LLMResponse(
                tool_calls=[ToolCallRequest(call_id="c1", name="probe_tool", arguments={})]
            )
        return LLMResponse(text='{"done": true}')

    shared_sink = InMemoryTraceSink()
    capability = build_llm_agent_capability(
        scripted_llm,
        registry,
        allowed_tools=["probe_tool"],
        trace_sink=shared_sink,
    )
    context = CapabilityContext(
        goal=WorkflowGoal(workflow_type="episode", objective="probe"),
        run_context=WorkflowRunContext(workflow_id="wf-sink", workflow_type="episode"),
    )

    result = await capability(context, AgentRunRequest(prompt="go", allowed_tools=["probe_tool"]))

    assert result.status in ("accepted", "partial")
    assert any(e.node == "probe_tool" and e.decision == "start" for e in shared_sink.events)
    assert any(e.node == "probe_tool" and e.decision == "accepted" for e in shared_sink.events)


def test_engine_rejects_agent_capability_with_private_detail_runtime():
    async def scripted_llm(_request: LLMRequest) -> LLMResponse:
        return LLMResponse(text='{"done": true}')

    registry = CapabilityRegistry()
    private_runtime = CapabilityRuntime(registry)
    capability = build_llm_agent_capability(
        scripted_llm,
        registry,
        allowed_tools=[],
        runtime=private_runtime,
    )

    with pytest.raises(ValueError, match="observability sink mismatch"):
        (
            WorkflowEngineBuilder()
            .with_detail_sink(InMemoryDetailSink())
            .register_capability_spec(capability.spec, capability)
            .register_workflow(WorkflowBuilder("agent_private_sink").step(capability.spec.name).build())
            .build()
        )


async def test_agent_request_metadata_passes_through_to_llm_callable():
    """Per-run AgentRunRequest.metadata reaches the LLMCallable (voice on_token / session routing),
    while engine observability keys always win on collision."""
    scripted = ScriptedLLM(LLMResponse(text="hello there", model="gpt-5.4-mini"))
    capability = build_llm_agent_capability(
        scripted,
        CapabilityRegistry(),
        allowed_tools=[],
        system_prompt="you are a voice brain",
    )
    request = AgentRunRequest(
        prompt="say hi",
        metadata={"on_token": "SINK-handle", "session_id": "call-42", "workflow_id": "hijack"},
    )

    result = await capability(_context(), request)

    assert result.status == "accepted"
    sent = scripted.requests[0].metadata
    # consumer keys flow through untouched
    assert sent["on_token"] == "SINK-handle"
    assert sent["session_id"] == "call-42"
    # engine observability keys win on collision (consumer cannot clobber them)
    assert sent["workflow_id"] == "wf-agent"
    assert sent["agent_node"] == "agent_planner"


# --- GoPro P1 memory wave: AC-S2 (behavioral), AC-S5 (observability), R3, R4 -------------


class _StateFollowerLLM:
    """Scripted weak-model stand-in: IGNORES the raw transcript, follows ONLY the state
    block. If a WORKING STATE block lists visited zoom args, it zooms the first unvisited
    section of [1, 2]; with no state block it always zooms section 1 (the repeat bug)."""

    def __init__(self) -> None:
        self.requests: list[LLMRequest] = []

    async def __call__(self, request: LLMRequest) -> LLMResponse:
        self.requests.append(request)
        visited: set[int] = set()
        for message in request.messages:
            content = message.content or ""
            if "WORKING STATE" in content and "zoom:" in content:
                import re as _re

                match = _re.search(r"zoom: .*args=\[([^\]]*)\]", content)
                if match and match.group(1).strip():
                    visited = {int(part) for part in match.group(1).split(",")}
        section = next(candidate for candidate in (1, 2) if candidate not in visited)
        return LLMResponse(
            tool_calls=[
                ToolCallRequest(call_id=f"zoom-{section}", name="zoom", arguments={"section": section})
            ]
        )


def _zoom_history(section: int) -> AgentToolStep:
    return AgentToolStep(
        call=AgentToolCall(tool_name="zoom", payload={"section": section}, rationale="look"),
        status="accepted",
        output={"seen": f"section {section}"},
    )


async def test_structured_state_prevents_weak_model_tool_repeat():  # AC-S2 (load-bearing)
    from ai_workflow_engine import StructuredStateMemory

    zoom_spec = {"zoom": ToolSpec(name="zoom", description="zoom a section", parameters={})}
    context = _context()

    def make_planner(memory):
        return LLMAgentPlanner(
            _StateFollowerLLM(),
            tool_specs=zoom_spec,
            node_name="zoom_agent",
            memory=memory,
        )

    with_state = make_planner(StructuredStateMemory())
    request = AgentRunRequest(prompt="inventory", allowed_tools=["zoom"])
    with workflow_usage_scope(
        WorkflowUsageContext(context.run_context, context.usage_summary, WorkflowBudget())
    ):
        first = await with_state.next_step(context, request, [])
        second = await with_state.next_step(context, request, [_zoom_history(1)])

    assert first.payload == {"section": 1}
    assert second.payload == {"section": 2}  # state block prevented the repeat

    without_state = make_planner(None)  # FullReplayMemory: transcript-only, fake ignores it
    with workflow_usage_scope(
        WorkflowUsageContext(context.run_context, context.usage_summary, WorkflowBudget())
    ):
        repeat = await without_state.next_step(context, request, [_zoom_history(1)])

    assert repeat.payload == {"section": 1}  # the exact bug R1 exists to fix


async def test_structured_state_projection_metadata_counts_only():  # AC-S5
    from ai_workflow_engine import StructuredStateMemory

    trace = InMemoryTraceSink()
    details = InMemoryDetailSink()
    client = ScriptedLLM(LLMResponse(text='{"caption": "done"}'))
    planner = _planner(
        client, memory=StructuredStateMemory(), trace_sink=trace, detail_sink=details
    )
    context = _context()

    with workflow_usage_scope(
        WorkflowUsageContext(context.run_context, context.usage_summary, WorkflowBudget())
    ):
        decision = await planner.next_step(
            context, AgentRunRequest(prompt="SECRET room", allowed_tools=[]), [_zoom_history(1)]
        )

    assert decision.action == "finish"
    event = next(item for item in trace.events if item.phase == "memory:projection")
    assert event.metadata["memory_mode"] == "StructuredStateMemory"
    assert event.metadata["reducer_label"] == "default_tool_state_reducer"
    assert isinstance(event.metadata["state_chars"], int) and event.metadata["state_chars"] > 0
    # counts/labels ONLY — capture is off, so no detail and no state text anywhere
    assert event.detail_refs == []
    assert details.details == []
    assert "WORKING STATE" not in event.model_dump_json()
    assert "SECRET room" not in event.model_dump_json()


async def test_structured_state_projection_metadata_does_not_rerun_reducer():
    from ai_workflow_engine import StructuredStateMemory

    calls = {"count": 0}

    def reducer(_request, history):
        calls["count"] += 1
        return {"turns": len(history)}

    trace = InMemoryTraceSink()
    client = ScriptedLLM(LLMResponse(text='{"caption": "done"}'))
    planner = _planner(
        client,
        memory=StructuredStateMemory(reducer=reducer),
        trace_sink=trace,
    )
    context = _context()

    with workflow_usage_scope(
        WorkflowUsageContext(context.run_context, context.usage_summary, WorkflowBudget())
    ):
        decision = await planner.next_step(
            context, AgentRunRequest(prompt="inventory", allowed_tools=[]), [_zoom_history(1)]
        )

    assert decision.action == "finish"
    assert calls["count"] == 1
    event = next(item for item in trace.events if item.phase == "memory:projection")
    assert event.metadata["state_chars"] > 0


async def test_builder_passes_memory_through_to_planner():  # R3 (AC-M2 gap)
    from ai_workflow_engine.memory import ImageEvictingMemory

    registry = CapabilityRegistry()
    capability = build_llm_agent_capability(
        ScriptedLLM(),
        registry,
        allowed_tools=[],
        name="memory_agent",
        memory={"mode": "image_evicting", "keep_last_images": 0},
    )

    assert isinstance(capability.planner.memory, ImageEvictingMemory)
    assert capability.planner.memory.keep_last_images == 0


async def test_node_level_memory_config_overrides_planner_default():  # R4 (planner half)
    from ai_workflow_engine import StructuredStateMemory  # noqa: F401  (mode registered)

    trace = InMemoryTraceSink()
    client = ScriptedLLM(LLMResponse(text='{"caption": "done"}'))
    planner = _planner(client, trace_sink=trace)  # constructed default: FullReplayMemory
    context = _context().model_copy(
        update={"metadata": {"agent_memory": {"mode": "structured_state"}}}
    )

    with workflow_usage_scope(
        WorkflowUsageContext(context.run_context, context.usage_summary, WorkflowBudget())
    ):
        await planner.next_step(
            context, AgentRunRequest(prompt="go", allowed_tools=[]), [_zoom_history(1)]
        )

    event = next(item for item in trace.events if item.phase == "memory:projection")
    assert event.metadata["memory_mode"] == "StructuredStateMemory"  # node config won
    assert event.metadata["reducer_label"] == "default_tool_state_reducer"


class _FinishWhenNodeMemoryVisibleLLM:
    def __init__(self) -> None:
        self.requests: list[LLMRequest] = []

    async def __call__(self, request: LLMRequest) -> LLMResponse:
        self.requests.append(request)
        if len(self.requests) == 1:
            return LLMResponse(
                tool_calls=[
                    ToolCallRequest(call_id="zoom-1", name="zoom", arguments={"section": 1})
                ]
            )
        saw_state = any(
            "WORKING STATE" in (message.content or "") and "args=[1]" in (message.content or "")
            for message in request.messages
        )
        return LLMResponse(text='{"caption": "' + ("state" if saw_state else "missing") + '"}')


async def test_engine_run_applies_node_level_memory_config_end_to_end():  # R4 full chain
    registry = CapabilityRegistry()

    async def zoom(_context, payload):
        return {"seen": payload["section"]}

    registry.register(
        CapabilitySpec(name="zoom", kind="tool", description="zoom a section"),
        zoom,
    )
    client = _FinishWhenNodeMemoryVisibleLLM()
    capability = build_llm_agent_capability(
        client,
        registry,
        allowed_tools=["zoom"],
        name="node_memory_agent",
        output_model=Caption,
    )
    engine = (
        WorkflowEngineBuilder()
        .register_capability_spec(capability.spec, capability)
        .register_workflow(
            WorkflowBuilder("node_memory_e2e")
            .step(
                "agent",
                capability="node_memory_agent",
                memory={"mode": "structured_state"},
            )
            .build()
        )
        .build()
    )

    result = await engine.run(
        "node_memory_e2e",
        AgentRunRequest(prompt="inventory", allowed_tools=["zoom"], max_steps=3),
    )

    assert result.status == "completed"
    assert result.read_output()["output"]["caption"] == "state"
    assert "WORKING STATE" in (client.requests[0].messages[-1].content or "")
    assert "turns: 0" in (client.requests[0].messages[-1].content or "")
    assert any("WORKING STATE" in (message.content or "") for message in client.requests[1].messages)


async def test_repair_prompt_lands_after_the_state_block_deterministically():
    # Pinned decision (GoPro R1 repair-round rule): the state block stays the LAST
    # memory-produced message; a repair round appends its prompt AFTER it.
    from ai_workflow_engine import StructuredStateMemory

    client = ScriptedLLM(
        LLMResponse(text="not json"),
        LLMResponse(text='{"caption": "fixed"}'),
    )
    planner = _planner(client, memory=StructuredStateMemory(), max_repair_rounds=1)
    context = _context()

    with workflow_usage_scope(
        WorkflowUsageContext(context.run_context, context.usage_summary, WorkflowBudget())
    ):
        decision = await planner.next_step(
            context, AgentRunRequest(prompt="go", allowed_tools=[]), [_zoom_history(1)]
        )

    assert decision.action == "finish"
    repair_messages = client.requests[1].messages
    assert "WORKING STATE" in (repair_messages[-2].content or "")
    assert "invalid" in (repair_messages[-1].content or "").lower()


async def test_a_finish_cut_at_the_length_limit_is_not_the_final_answer():
    cut = LLMResponse(text='{"caption": "half", "confidence": 0.5}', stop_reason="length")
    client = ScriptedLLM(cut, cut)
    planner = _planner(client, max_repair_rounds=1)
    decision = await planner.next_step(_context(), AgentRunRequest(prompt="Describe it"), [])
    assert decision.action == "fail"
    assert "cut off" in decision.rationale


def test_evidence_without_a_media_type_is_not_an_image():
    planner = _planner(ScriptedLLM(), image_loader=lambda _ref: b"")
    ref = EvidenceRef(ref_id="log-1", role="log", uri="memory://log-1")

    assert planner._images_from_output(ref) == []
    assert planner._images_from_output({"log": ref}) == []


async def test_a_cancelled_model_call_is_metered_once():
    import asyncio

    async def model(request):
        raise asyncio.CancelledError()

    planner = LLMAgentPlanner(llm=model, tool_specs={})
    context = _context()
    usage = WorkflowUsageContext(context.run_context, context.usage_summary, WorkflowBudget())
    with workflow_usage_scope(usage):
        with pytest.raises(asyncio.CancelledError):
            await planner.next_step(context, AgentRunRequest(prompt="go"), [])
    assert [event.usage_error for event in usage.summary.events] == ["usage_event_missing"]
    assert usage.summary.events[0].invocation_id
