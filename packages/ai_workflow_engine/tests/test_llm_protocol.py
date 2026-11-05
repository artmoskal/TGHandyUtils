"""G4 — plain non-LangChain LLM callables as kind="llm" (AC-G4).

Deliberately contains ZERO langchain imports: the point is that a bare async callable is a
first-class LLM client.
"""

import asyncio

import pytest
from pydantic import BaseModel, ValidationError

from ai_workflow_engine import (
    ChatMessage,
    ImageInput,
    LLMRequest,
    LLMResponse,
    StructuredLLMNode,
    StructuredVisionLLMNode,
    ToolCallRequest,
    ToolResult,
    ToolSpec,
    WEAK_MODEL_CLEANER,
    WorkflowBuilder,
    WorkflowEngineBuilder,
    is_plain_llm_callable,
)
from ai_workflow_engine.models import RuntimeLimits, WorkflowProfile

pytestmark = pytest.mark.unit


class Verdict(BaseModel):
    label: str


class FakeOllamaClient:
    """Plain async callable hitting an imaginary local HTTP endpoint."""

    def __init__(self, text='{"label": "ok"}', *, model="qwen2.5vl:3b", tokens=(11, 7), usd=None, delay=0.0):
        self.text = text
        self.model = model
        self.tokens = tokens
        self.usd = usd
        self.delay = delay
        self.requests: list[LLMRequest] = []

    async def __call__(self, request: LLMRequest) -> LLMResponse:
        self.requests.append(request)
        if self.delay:
            await asyncio.sleep(self.delay)
        return LLMResponse(
            text=self.text,
            model=self.model,
            input_tokens=self.tokens[0],
            output_tokens=self.tokens[1],
            total_tokens=sum(self.tokens),
            estimated_usd=self.usd,
        )


def _node(client, **kwargs) -> StructuredLLMNode:
    return StructuredLLMNode(
        name="g4_node",
        config=object(),
        output_model=Verdict,
        prompt_template="Classify {item}.",
        input_variables=["item"],
        llm=client,
        **kwargs,
    )


def _engine(client, *, node=None, timeout_s=None):
    the_node = node or _node(client)

    async def classify(ctx, payload):
        return await the_node.run({"item": payload})

    builder = WorkflowEngineBuilder()
    builder.register_capability("classify", classify, kind="llm", metered=True, timeout_s=timeout_s)
    builder.register_workflow(WorkflowBuilder("classifier").step("classify").build())
    return builder.build()


def test_is_plain_llm_callable_detection():
    assert is_plain_llm_callable(FakeOllamaClient())

    class LangChainShaped:
        def invoke(self, messages):
            return None

    assert not is_plain_llm_callable(LangChainShaped())
    assert not is_plain_llm_callable(None)


async def test_cancelling_an_ordinary_blocking_model_still_waits_for_its_worker():
    import threading
    from types import SimpleNamespace

    started = threading.Event()
    release = threading.Event()

    class BlockingModel:
        def invoke(self, _messages):
            started.set()
            assert release.wait(timeout=5)
            return SimpleNamespace(
                content='{"label":"done"}',
                usage_metadata={},
                response_metadata={},
            )

    task = asyncio.create_task(_node(BlockingModel()).run({"item": "x"}))
    assert await asyncio.to_thread(started.wait, 2)
    task.cancel()
    await asyncio.sleep(0.05)
    assert not task.done(), "an uninterruptible model thread must settle before cancellation"
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, timeout=2)


async def test_llm_request_tool_calling_round_trip_and_legacy_single_turn_shape():
    class EchoClient:
        def __init__(self):
            self.requests = []

        async def __call__(self, request: LLMRequest) -> LLMResponse:
            self.requests.append(request)
            return LLMResponse(
                tool_calls=[
                    ToolCallRequest(
                        call_id="call-1",
                        name=request.tools[0].name,
                        arguments={"url": "https://example.test"},
                    )
                ],
                stop_reason="tool_use",
            )

    client = EchoClient()
    tool = ToolSpec(
        name="navigate",
        description="Open a page",
        input_schema={
            "type": "object",
            "properties": {"url": {"type": "string"}},
            "required": ["url"],
        },
    )
    request = LLMRequest(
        messages=[
            ChatMessage(role="system", content="You are a browser agent."),
            ChatMessage(role="user", content="Open the home page."),
        ],
        tools=[tool],
        tool_choice="required",
        metadata={"run": "wp1"},
    )

    response = await client(request)

    assert client.requests[0] == request
    assert client.requests[0].messages[1].content == "Open the home page."
    assert client.requests[0].tools[0].input_schema["required"] == ["url"]
    assert response.text == ""
    assert response.stop_reason == "tool_use"
    assert response.tool_calls[0].arguments == {"url": "https://example.test"}

    legacy = LLMRequest(system="sys", user="hello", images=[], metadata={"legacy": True})
    assert legacy.system == "sys"
    assert legacy.user == "hello"
    assert legacy.images == []
    assert legacy.messages == []
    assert legacy.tools == []
    assert legacy.tool_choice is None
    assert legacy.metadata == {"legacy": True}


def test_tool_result_images_serialize_and_logged_metadata_uses_fingerprints_only():
    image = ImageInput(source="base64", data="c2VjcmV0LWJ5dGVz", media_type="image/png", role="screenshot")
    result = ToolResult(call_id="shot-1", content="captured", images=[image])
    message = ChatMessage(role="tool", tool_results=[result])

    dumped = message.model_dump()
    assert dumped["tool_results"][0]["images"][0]["data"] == "c2VjcmV0LWJ5dGVz"

    metadata = {"image_fingerprints": result.image_fingerprints()}
    assert metadata["image_fingerprints"] == [
        {
            "sha12": image.fingerprint()["sha12"],
            "length": len("c2VjcmV0LWJ5dGVz"),
            "source": "base64",
            "media_type": "image/png",
            "role": "screenshot",
        }
    ]
    assert "c2VjcmV0LWJ5dGVz" not in str(metadata)


def test_llm_request_requires_user_or_messages():
    with pytest.raises(ValidationError, match="requires either user text or messages"):
        LLMRequest()


async def test_structured_node_runs_against_plain_callable():
    client = FakeOllamaClient()
    engine = _engine(client)

    result = await engine.run("classifier", "a mug")

    assert result.status == "completed"
    assert result.read_output()["label"] == "ok"
    request = client.requests[0]
    assert "Classify a mug." in request.user


async def test_usage_event_records_tokens_and_price_table_cost():
    # Metered API calls keep their billed estimate separate from subscription notional value.
    client = FakeOllamaClient(model="gpt-5.4-mini", tokens=(1000, 500), usd=None)
    engine = _engine(client)

    result = await engine.run("classifier", "a mug")

    events = [e for e in result.usage.events if e.node == "g4_node"]
    assert events, "callable call was not metered"
    event = events[0]
    assert event.provider == "custom"
    assert event.total_tokens == 1500
    assert event.estimated_usd and event.estimated_usd > 0
    assert event.notional_pricing is None


async def test_unknown_cost_is_marked_not_phantom_zero():
    # Unknown metered cost stays None; absence is never converted into a fake zero.
    client = FakeOllamaClient(model="qwen2.5vl:3b", tokens=(0, 0), usd=None)
    engine = _engine(client)

    result = await engine.run("classifier", "a mug")

    event = [e for e in result.usage.events if e.node == "g4_node"][0]
    assert event.estimated_usd is None
    assert event.notional_pricing is None
    # And the run summary does not pretend the run was free-with-authority.
    assert result.usage.estimated_usd is None


async def test_callable_reported_cost_wins():
    client = FakeOllamaClient(usd=0.0123)
    engine = _engine(client)

    result = await engine.run("classifier", "a mug")

    event = [e for e in result.usage.events if e.node == "g4_node"][0]
    assert event.estimated_usd == 0.0123
    assert event.notional_pricing is None


async def test_capability_timeout_enforced_on_slow_callable():
    client = FakeOllamaClient(delay=0.3)
    engine = _engine(client, timeout_s=0.05)

    result = await engine.run("classifier", "a mug")

    # v0.10: a capability timeout is truthful PARTIAL (bounded work stopped), not failed.
    assert result.status == "partial"
    assert any(e.node == "classify" and e.decision == "partial" for e in result.trace)


async def test_pre_parse_cleaners_apply_to_callable_output():
    client = FakeOllamaClient(text='<think>weak model rambling</think>\n```json\n{"label": "clean"}\n```')
    node = _node(client, pre_parse=WEAK_MODEL_CLEANER)
    engine = _engine(client, node=node)

    result = await engine.run("classifier", "a mug")

    assert result.status == "completed"
    assert result.read_output()["label"] == "clean"
    assert len(client.requests) == 1  # no repair call needed


async def test_repair_round_reaches_callable_with_error_context():
    class FlakyClient(FakeOllamaClient):
        async def __call__(self, request):
            self.requests.append(request)
            if len(self.requests) == 1:
                return LLMResponse(text="utter garbage")
            return LLMResponse(text='{"label": "repaired"}')

    client = FlakyClient()
    node = _node(client)

    result = await node.run({"item": "a mug"})

    assert result.label == "repaired"
    assert len(client.requests) == 2
    assert "previous structured-output response was invalid" in client.requests[1].user


@pytest.mark.parametrize("failure", [TimeoutError("transport timeout"), ValueError("provider refused"), RuntimeError("auth failed")])
async def test_provider_failure_is_not_a_structured_output_repair(failure):
    class FailingClient(FakeOllamaClient):
        async def __call__(self, request):
            self.requests.append(request)
            raise failure

    client = FailingClient()
    with pytest.raises(type(failure)) as raised:
        await _node(client).run({"item": "a mug"})
    assert raised.value is failure
    assert len(client.requests) == 1


async def test_validator_failure_still_uses_one_semantic_repair():
    client = FakeOllamaClient()
    seen = []

    def validate(value):
        seen.append(value)
        if len(seen) == 1:
            raise ValueError("answer needs evidence")

    assert (await _node(client, validator=validate).run({"item": "a mug"})).label == "ok"
    assert len(client.requests) == 2
    assert "answer needs evidence" in client.requests[1].user


async def test_vision_images_ride_on_the_llm_request():
    client = FakeOllamaClient(text='{"label": "seen"}')
    vision_node = StructuredVisionLLMNode(
        name="g4_vision",
        config=object(),
        output_model=Verdict,
        prompt_template="Describe frame {frame}.",
        input_variables=["frame"],
        llm=client,
    )
    images = [ImageInput(source="base64", data="aGVsbG8=", media_type="image/png", role="frame")]

    result = await vision_node.run({"frame": "f1"}, images=images)

    assert result.label == "seen"
    request = client.requests[0]
    assert len(request.images) == 1
    assert request.images[0].role == "frame"
    assert request.images[0].data == "aGVsbG8="


async def test_factory_built_plain_callable_uses_plain_path_on_FIRST_execution():
    """Regression (live Anki bug 2026-07-02): dispatch checked the raw self._llm field,
    which is None before the lazy llm_factory fires — so a factory-built PLAIN client was
    sent down the LangChain path on its first execution and crashed on the missing
    .invoke. Dispatch must resolve the client (factory included) before branching."""

    from ai_workflow_engine.engine import StructuredLLMNode

    client = FakeOllamaClient()
    factory_calls = []

    def factory(config, model, temperature):
        factory_calls.append(model)
        return client

    node = StructuredLLMNode(
        name="first_run_dispatch",
        config=object(),
        output_model=Verdict,
        prompt_template="Classify {item}.",
        input_variables=["item"],
        llm_factory=factory,
        default_model="fake-plain",
    )

    result = await node.run({"item": "mug"})  # FIRST execution — crashed before the fix

    assert result.label == "ok"
    assert client.requests, "plain client was never invoked through the plain path"
    assert factory_calls == ["fake-plain"], "factory should build exactly once at dispatch"


async def test_plain_callable_provider_label_reaches_usage_events():
    """Traceability: clients that declare provider_label are attributed in usage events
    (anonymous callables stay 'custom')."""

    client = FakeOllamaClient()
    client.provider_label = "claude_p"
    engine = _engine(client)

    result = await engine.run("classifier", "a mug")

    assert result.status == "completed"
    assert result.usage.events[0].provider == "claude_p"


async def test_plain_path_invokes_the_profile_resolved_client_not_the_default():
    """Codex ship-review blocker: dispatch probed the profile-built client but execution
    still called self.llm — a profile routing to a DIFFERENT plain backend silently ran
    the default one (or crashed on a LangChain default). The resolved client must be the
    one invoked AND attributed."""

    from ai_workflow_engine.engine import StructuredLLMNode
    from ai_workflow_engine.model_binding import model_profile_scope
    from ai_workflow_engine.models import ModelProfile

    default_client = FakeOllamaClient(model="default-plain")
    default_client.provider_label = "default_backend"
    profile_client = FakeOllamaClient(model="routed-plain")
    profile_client.provider_label = "routed_backend"
    clients = {"default-plain": default_client, "routed-plain": profile_client}

    node = StructuredLLMNode(
        name="profile_routing",
        config=object(),
        output_model=Verdict,
        prompt_template="Classify {item}.",
        input_variables=["item"],
        llm_factory=lambda config, model, temperature: clients[model],
        default_model="default-plain",
    )

    with model_profile_scope(ModelProfile(name="routed", provider="test", model="routed-plain")):
        result = await node.run({"item": "mug"})

    assert result.label == "ok"
    assert profile_client.requests, "profile-resolved client was never invoked"
    assert not default_client.requests, "default client was invoked despite an active profile"
