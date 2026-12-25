"""Unit tests for OpenAI prompt-cache adapter hints."""

from types import SimpleNamespace

import pytest

from ai_workflow_engine.usage_events import capture_usage_events
from services.llm_factory import create_chat_llm
from services.openai_service import OpenAIService
from services.openai_cache import openai_prompt_cache_kwargs

pytestmark = pytest.mark.unit


def test_openai_prompt_cache_kwargs_builds_stable_sanitized_key():
    config = SimpleNamespace(
        OPENAI_PROMPT_CACHE_KEY_PREFIX="tg handy utils",
        OPENAI_PROMPT_CACHE_RETENTION="24h",
    )

    assert openai_prompt_cache_kwargs(config, model="gpt-5.4-mini", node="card/set") == {
        "prompt_cache_key": "tg-handy-utils:gpt-5.4-mini:card-set",
        "prompt_cache_retention": "24h",
    }


def test_openai_prompt_cache_kwargs_disabled_without_prefix():
    config = SimpleNamespace(OPENAI_PROMPT_CACHE_KEY_PREFIX="", OPENAI_PROMPT_CACHE_RETENTION="24h")

    assert openai_prompt_cache_kwargs(config, model="gpt-5.4-mini") == {}


@pytest.mark.parametrize("own_key, sent", [("", "local-no-key"), ("server-key", "server-key")])
def test_the_openai_key_is_not_sent_to_another_server(own_key, sent):
    from services.llm_factory import create_openai_client

    config = SimpleNamespace(OPENAI_API_KEY="real-key", LLM_BASE_URL="http://host:11434/v1", LLM_API_KEY=own_key)

    assert create_chat_llm(config).openai_api_key.get_secret_value() == sent
    assert create_openai_client(config, api_key="real-key").api_key == sent


@pytest.mark.parametrize("model, sent", [("gpt-6-luna", False), ("gpt-6.1-terra", False), ("gpt-4.1", True)])
def test_a_temperature_goes_only_to_models_that_take_one(monkeypatch, model, sent):
    captured = {}
    monkeypatch.setattr("services.llm_factory.ChatOpenAI", lambda **kwargs: captured.update(kwargs))
    create_chat_llm(SimpleNamespace(OPENAI_API_KEY="test-key"), model=model, temperature=0)
    assert ("temperature" in captured) is sent


def test_create_chat_llm_passes_openai_prompt_cache_kwargs(monkeypatch):
    captured = {}

    def fake_chat_openai(**kwargs):
        captured.update(kwargs)
        return object()

    monkeypatch.setattr("services.llm_factory.ChatOpenAI", fake_chat_openai)

    llm = create_chat_llm(
        SimpleNamespace(
            OPENAI_API_KEY="test-key",
            OPENAI_PROMPT_CACHE_KEY_PREFIX="tghandyutils",
            OPENAI_PROMPT_CACHE_RETENTION="in_memory",
        ),
        model="gpt-5.4-mini",
        temperature=0.2,
    )

    assert llm is not None
    assert captured["model"] == "gpt-5.4-mini"
    assert captured["model_kwargs"] == {
        "prompt_cache_key": "tghandyutils:gpt-5.4-mini",
        "prompt_cache_retention": "in_memory",
    }
    assert "temperature" not in captured


@pytest.mark.parametrize("card_model, vision_model, used", [
    ("claude-p", "", "gpt-6-luna"), ("gpt-5.4", "", "gpt-5.4"), ("claude-p", "gpt-5.5", "gpt-5.5"),
])
async def test_photos_are_read_by_a_model_openai_knows(card_model, vision_model, used):
    asked = []

    async def create(**kwargs):
        asked.append(kwargs["model"])
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content="text"))], usage=None)

    config = SimpleNamespace(ANKI_CARD_MODEL=card_model, OPENAI_VISION_MODEL=vision_model)
    service = OpenAIService("test-key", config=config)
    service.client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
    await service.analyze_image(b"img")

    assert asked == [used]


async def test_openai_service_image_analysis_passes_prompt_cache_kwargs():
    captured = {}

    class FakeCompletions:
        async def create(self, **kwargs):
            captured.update(kwargs)
            return SimpleNamespace(
                choices=[SimpleNamespace(message=SimpleNamespace(content="TEXT EXTRACTED:\n\nSUMMARY:\nimage"))],
                usage=SimpleNamespace(
                    model_dump=lambda: {
                        "prompt_tokens": 120,
                        "completion_tokens": 30,
                        "total_tokens": 150,
                        "prompt_tokens_details": {"cached_tokens": 20},
                        "completion_tokens_details": {"reasoning_tokens": 10},
                    }
                ),
                model=kwargs["model"],
            )

    class FakeChat:
        completions = FakeCompletions()

    class FakeClient:
        chat = FakeChat()

    service = OpenAIService(
        api_key="test-key",
        config=SimpleNamespace(
            OPENAI_PROMPT_CACHE_KEY_PREFIX="tghandyutils",
            OPENAI_PROMPT_CACHE_RETENTION="24h",
            OPENAI_VISION_MODEL="gpt-5.4-mini",
            WORKFLOW_USAGE_TRACKING_ENABLED=True,
        ),
    )
    service.client = FakeClient()

    with capture_usage_events() as usage_events:
        result = await service.analyze_image(b"fake-image")

    assert "SUMMARY" in result
    assert captured["prompt_cache_key"] == "tghandyutils:gpt-5.4-mini:image_analyzer"
    assert captured["prompt_cache_retention"] == "24h"
    assert captured["max_completion_tokens"] == 1000
    assert len(usage_events) == 1
    usage_event = usage_events[0]
    assert usage_event.success is True
    assert usage_event.input_tokens == 120
    assert usage_event.output_tokens == 30
    assert usage_event.total_tokens == 150
    assert usage_event.input_token_details == {"cached_tokens": 20}
    assert usage_event.output_token_details == {"reasoning_tokens": 10}
    assert usage_event.estimated_usd is not None
