"""Prompt observability: static manifest (viz.render_prompt_manifest) + runtime capture
(prompt_capture.PromptCapturingLLMClient). Both are additive, read-only over existing seams."""

import json
from types import SimpleNamespace

import pytest
from langchain_core.prompts import PromptTemplate

from ai_workflow_engine.engine import InMemoryDetailSink
from ai_workflow_engine.llm_protocol import ChatMessage, LLMRequest, LLMResponse, ToolCallRequest
from ai_workflow_engine.observability_capture import engine_worker_observation_scope
from ai_workflow_engine.prompt_capture import PromptCapturingLLMClient
from ai_workflow_engine.viz import render_prompt_manifest
from ai_workflow_engine.transport_models import ImageInput
from ai_workflow_engine.workflow import WorkflowBuilder
from ai_workflow_viewer import build_observation_graph, observation_graph_to_html

pytestmark = pytest.mark.unit


class _CollectSink:
    """Minimal structural TraceSink that keeps every recorded event."""

    def __init__(self) -> None:
        self.events = []

    def record(self, event) -> None:
        self.events.append(event)


def test_prompt_manifest_dumps_node_prompts_and_marks_promptless_nodes():
    workflow = WorkflowBuilder("qa").step("answer").step("review").step("deliver").build()
    handlers = {
        "answer": SimpleNamespace(prompt=PromptTemplate(template="Answer {q}", input_variables=["q"])),
        "review": SimpleNamespace(planner=SimpleNamespace(system_prompt="You are a QA agent.")),
        "deliver": SimpleNamespace(),  # registered, but carries no prompt
    }

    class _Registry:
        def get(self, name):
            if name not in handlers:
                raise KeyError(name)
            return (None, handlers[name])

    manifest = render_prompt_manifest(workflow, _Registry())

    # structure: every node appears with its kind
    assert "answer" in manifest and "review" in manifest and "deliver" in manifest
    # prompts surfaced from the two prompt-bearing shapes
    assert "[prompt]" in manifest and "Answer {q}" in manifest
    assert "[agent_system]" in manifest and "You are a QA agent." in manifest
    # promptless capability is flagged, not silently blank
    assert "no static prompt" in manifest


def test_prompt_capturing_client_requires_shared_detail_sink():
    async def inner(request: LLMRequest) -> LLMResponse:
        return LLMResponse(text="ok")

    with pytest.raises(TypeError, match="detail_sink"):
        PromptCapturingLLMClient(inner, _CollectSink())


async def test_prompt_capturing_client_records_compact_trace_without_pseudo_detail_by_default():
    sink = _CollectSink()
    details = InMemoryDetailSink()
    seen = {}

    async def inner(request: LLMRequest) -> LLMResponse:
        seen["request"] = request
        return LLMResponse(text="ok")

    client = PromptCapturingLLMClient(inner, sink, detail_sink=details)
    secret_image = ImageInput(source="base64", data="RAW_SECRET_BYTES", media_type="image/png")
    request = LLMRequest(
        messages=[
            ChatMessage(role="system", content="be terse"),
            ChatMessage(role="user", content="hello world", images=[secret_image]),
        ],
        metadata={"agent_node": "ask", "workflow_id": "wf1", "repair_round": 0},
    )

    response = await client(request)

    # delegates unchanged, apart from the call id that a request without one receives
    assert response.text == "ok"
    assert request.invocation_id is None and seen["request"].invocation_id
    assert seen["request"].model_copy(update={"invocation_id": None}) == request
    # recorded prompt + response events, labelled by node
    assert len(sink.events) == 2
    event = sink.events[0]
    assert event.decision == "llm:prompt"
    assert event.node == "ask"
    # default is compact trace only: prompt text is not in the event, payload hashes are not computed,
    # and no SHA-only detail is created.
    blob = event.model_dump_json()
    assert "prompt_digest" not in blob
    assert "detail_digest" not in blob
    assert "hello world" not in blob
    assert "be terse" not in blob
    assert "RAW_SECRET_BYTES" not in blob
    assert event.phase == "llm:request"
    assert event.detail_refs == []
    assert details.details == []


async def test_prompt_capturing_client_skips_when_engine_worker_observation_is_active():
    sink = _CollectSink()
    details = InMemoryDetailSink()
    seen = {}

    async def inner(request: LLMRequest) -> LLMResponse:
        seen["request"] = request
        return LLMResponse(text="ok")

    client = PromptCapturingLLMClient(inner, sink, detail_sink=details, capture_text=True)
    request = LLMRequest(
        messages=[ChatMessage(role="user", content="hello")],
        metadata={"agent_node": "worker"},
    )

    with engine_worker_observation_scope():
        response = await client(request)

    assert response.text == "ok"
    assert seen["request"] is request
    assert sink.events == []
    assert details.details == []


@pytest.mark.unit
async def test_prompt_capturing_client_can_capture_full_text_in_detail_only():
    sink = _CollectSink()
    details = InMemoryDetailSink()

    async def inner(request: LLMRequest) -> LLMResponse:
        return LLMResponse(text="ok")

    client = PromptCapturingLLMClient(inner, sink, detail_sink=details, capture_text=True)
    request = LLMRequest(
        messages=[
            ChatMessage(role="system", content="be terse"),
            ChatMessage(role="user", content="hello world"),
        ],
        metadata={"agent_node": "ask"},
    )

    await client(request)

    event = sink.events[0]
    detail = details.details[0]
    assert "hello world" not in event.model_dump_json()
    assert "be terse" not in event.model_dump_json()
    assert detail.body.kind == "json"
    assert "hello world" in json.dumps(detail.body.value)
    assert "be terse" in json.dumps(detail.body.value)
    definition = WorkflowBuilder("prompt_run").step("ask").build()
    graph = build_observation_graph(definition, sink.events, details=details.details)
    assert event.detail_refs[0] in graph.details
    html = observation_graph_to_html(definition, graph)
    assert "hello world" in html


async def test_prompt_capturing_client_records_llm_response_compact_trace_by_default():
    sink = _CollectSink()
    details = InMemoryDetailSink()
    expected = LLMResponse(
        text="model answer with SECRET",
        model="unit-model",
        output_tokens=7,
        total_tokens=11,
        tool_calls=[ToolCallRequest(call_id="call-1", name="lookup", arguments={"q": "SECRET"})],
    )

    async def inner(_request: LLMRequest) -> LLMResponse:
        return expected

    client = PromptCapturingLLMClient(inner, sink, detail_sink=details)
    response = await client(
        LLMRequest(messages=[ChatMessage(role="user", content="hello")], metadata={"agent_node": "ask"})
    )

    assert response is expected
    response_event = sink.events[1]
    assert response_event.decision == "llm:response"
    assert response_event.phase == "llm:response"
    assert response_event.detail_refs == []
    assert details.details == []
    blob = response_event.model_dump_json()
    assert "model answer" not in blob
    assert "SECRET" not in blob


async def test_prompt_capturing_client_captures_response_text_in_detail_only():
    sink = _CollectSink()
    details = InMemoryDetailSink()

    async def inner(_request: LLMRequest) -> LLMResponse:
        return LLMResponse(text="visible answer")

    client = PromptCapturingLLMClient(inner, sink, detail_sink=details, capture_text=True)
    await client(LLMRequest(messages=[ChatMessage(role="user", content="hello")]))

    response_event = sink.events[1]
    response_detail = details.details[1]
    assert "visible answer" not in response_event.model_dump_json()
    assert response_detail.body.kind == "json"
    assert response_detail.body.value["text"] == "visible answer"


async def test_prompt_capturing_client_records_error_response_then_reraises():
    sink = _CollectSink()
    details = InMemoryDetailSink()

    class ModelDown(RuntimeError):
        pass

    expected = ModelDown("model unavailable")

    async def inner(_request: LLMRequest) -> LLMResponse:
        raise expected

    client = PromptCapturingLLMClient(inner, sink, detail_sink=details, capture_text=True)

    with pytest.raises(ModelDown) as raised:
        await client(LLMRequest(messages=[ChatMessage(role="user", content="hello")]))

    assert raised.value is expected
    response_event = sink.events[1]
    response_detail = details.details[1]
    assert response_event.decision == "llm:response"
    assert response_event.phase == "llm:response"
    assert response_event.severity == "error"
    assert response_event.error == "model unavailable"
    assert response_event.detail_refs == [response_detail.detail_id]
    assert response_detail.kind == "llm_response"
    assert response_detail.body.kind == "json"
    assert response_detail.body.value["error"] == "model unavailable"



def test_llm_request_modes_are_exclusive_and_deliberate():
    """v0.11 clean contract (manifest row M5): simple mode (system?/user/+images) and multi-turn
    mode (messages only) are both first-class; mixing them fails loudly — no silent precedence."""

    import pytest as _pytest

    simple = LLMRequest(system="be terse", user="hi", images=[])
    assert simple.user == "hi" and not simple.messages

    multi = LLMRequest(messages=[
        ChatMessage(role="system", content="be terse"),
        ChatMessage(role="user", content="hi"),
    ])
    assert multi.messages and not multi.user and multi.system is None

    with _pytest.raises(ValueError, match="modes are exclusive"):
        LLMRequest(user="hi", messages=[ChatMessage(role="user", content="x")])
    with _pytest.raises(ValueError, match="modes are exclusive"):
        LLMRequest(system="s", messages=[ChatMessage(role="user", content="x")])
    with _pytest.raises(ValueError, match="modes are exclusive"):
        LLMRequest(
            images=[ImageInput(source="base64", data="QUFB", media_type="image/png")],
            messages=[ChatMessage(role="user", content="x")],
        )
    with _pytest.raises(ValueError, match="either user text or messages"):
        LLMRequest()


def _bundled_engine(tmp_path, capability, *, mode="off"):
    from ai_workflow_engine import ObservationConfig, WorkflowEngineBuilder

    engine = WorkflowEngineBuilder().with_observation(
        ObservationConfig(enabled=True, bundle_dir=str(tmp_path), capture=mode)).build()
    capability(engine)
    return engine


@pytest.mark.parametrize("records_itself", [False, True])
async def test_a_wrapped_call_in_an_observed_run_keeps_the_result_and_is_metered_once(tmp_path, records_itself):
    from ai_workflow_engine.llm_protocol import record_callable_usage
    from ai_workflow_viewer import FileEventSource

    async def inner(request: LLMRequest) -> LLMResponse:
        return LLMResponse(text="hello", model="unit", input_tokens=2, output_tokens=3, total_tokens=5)

    def register(engine):
        client = PromptCapturingLLMClient(inner, engine.runtime.trace_sink, detail_sink=engine.detail_sink)

        async def ask(context, payload):
            response = await client(LLMRequest(messages=[ChatMessage(role="user", content="hi")]))
            if records_itself:
                record_callable_usage(response, node="ask", attempt=1)
            return {"text": response.text}

        engine.register_capability("ask", ask, kind="llm")
        engine.register_workflow(WorkflowBuilder("wrapped").step("ask").build())

    engine = _bundled_engine(tmp_path, register)
    result = await engine.run("wrapped", {})

    assert result.status == "completed"
    assert result.usage.total_tokens == 5
    run = FileEventSource(result.observation_bundle_path).read()
    assert [event.total_tokens for event in run.usage_events] == [5]
    assert run.usage_events[0].invocation_id


@pytest.mark.parametrize("stop", ["error", "timeout"])
async def test_a_wrapped_call_that_fails_leaves_the_run_its_own_outcome(tmp_path, stop):
    import asyncio

    from ai_workflow_engine.models import RuntimeLimits, WorkflowProfile

    async def inner(request: LLMRequest) -> LLMResponse:
        if stop == "timeout":
            await asyncio.sleep(30)
        raise RuntimeError("provider said no")

    def register(engine):
        client = PromptCapturingLLMClient(inner, engine.runtime.trace_sink, detail_sink=engine.detail_sink)

        async def ask(context, payload):
            return await client(LLMRequest(messages=[ChatMessage(role="user", content="hi")]))

        engine.register_capability("ask", ask, kind="llm")
        engine.register_workflow(WorkflowBuilder("wrapped").step("ask").build(),
                                 profile=WorkflowProfile(workflow_type="wrapped", limits=RuntimeLimits(timeout_s=1.5)))

    result = await _bundled_engine(tmp_path, register).run("wrapped", {})

    assert result.status == ("partial" if stop == "timeout" else "failed"), result
    assert len(result.usage.events) == 1


async def test_a_wrapped_client_that_names_its_own_calls_is_metered_once(tmp_path):
    """Real clients answer with the request's id, or with a new one when it has none."""
    from ai_workflow_engine.llm_protocol import record_callable_usage
    from ai_workflow_engine.usage_contract import new_provider_invocation_id
    from ai_workflow_viewer import FileEventSource

    async def inner(request: LLMRequest) -> LLMResponse:
        return LLMResponse(text="hello", model="unit", total_tokens=5,
                           invocation_id=request.invocation_id or new_provider_invocation_id())

    def register(engine):
        client = PromptCapturingLLMClient(inner, engine.runtime.trace_sink, detail_sink=engine.detail_sink)

        async def ask(context, payload):
            response = await client(LLMRequest(user="hi"))
            record_callable_usage(response, node="ask", attempt=1)
            return {"text": response.text, "call": response.invocation_id}

        engine.register_capability("ask", ask, kind="llm")
        engine.register_workflow(WorkflowBuilder("wrapped").step("ask").build())

    result = await _bundled_engine(tmp_path, register).run("wrapped", {})

    assert result.status == "completed"
    assert result.usage.total_tokens == 5
    run = FileEventSource(result.observation_bundle_path).read()
    assert [event.invocation_id for event in run.usage_events] == [result.read_output()["call"]]
