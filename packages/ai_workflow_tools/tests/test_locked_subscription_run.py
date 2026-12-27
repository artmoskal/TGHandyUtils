"""The locked-down subscription run of claude_p.

The stream fixtures are cut down from two real locked calls (Claude Code 2.1.358, 24 Dec 2026,
made-up questions): their order and field names, with other values. ``isUsingOverage: true``, an
error and every other failure here are assumptions: the real call had none.
"""

from __future__ import annotations

import asyncio
import base64
import json
import os
from pathlib import Path
import re
import sys

from pydantic import ValidationError
import pytest

from ai_workflow_engine import (
    ObservationConfig,
    ObservationReader,
    WorkflowBuilder,
    WorkflowEngineBuilder,
)
from ai_workflow_engine.budget import WorkflowBudget, WorkflowUsageContext, workflow_usage_scope
from ai_workflow_engine.engine.capabilities import CapabilityRegistry, CapabilityRuntime, InMemoryDetailSink
from ai_workflow_engine.models import WorkflowUsageSummary
from ai_workflow_engine.transport_models import ImageInput
from ai_workflow_tools.cli_agents import (
    CliAgentCapability,
    CliAgentRequest,
    McpServerConfig,
    build_cli_agent_invocation,
    claude_p,
    codex_exec,
)
from ai_workflow_tools.cli_agents import allowance, subscription
from ai_workflow_tools.cli_agents.usage import parse_cli_process_output

pytestmark = pytest.mark.unit

SCHEMA = {"type": "object", "properties": {"price": {"type": "integer"}}, "required": ["price"]}
FOUND = ('Web search results for query: "example query"\n\nLinks: [{"title":"Example","url":"https://example.com/a"}]'
         "\n\nThe price is 5.\n\n\nREMINDER: You MUST include the sources above in your response to the user using "
         "markdown hyperlinks.")

# Stands in for `claude`. Settings come from a file beside it: the run must not pass its environment on.
FAKE_CLAUDE = '''
import json, os, sys, time
from pathlib import Path
here = Path(__file__).parent
plan = json.loads((here / "plan.json").read_text())
with (here / "calls").open("a") as log:
    log.write("x")
(here / "seen.json").write_text(json.dumps(
    {"argv": sys.argv[1:], "env": dict(os.environ), "stdin": sys.stdin.read(), "files": os.listdir()}))
for line in plan["lines"]:
    if isinstance(line, (int, float)):
        time.sleep(line)
    else:
        print(line, flush=True)
(here / "ended").write_text("")
raise SystemExit(plan["exit"])
'''


def _init(tools=("StructuredOutput",), servers=(), key="none"):
    return {"type": "system", "subtype": "init", "tools": list(tools), "mcp_servers": list(servers), "apiKeySource": key}


def _rate(**info):
    return {"type": "rate_limit_event", "rate_limit_info": {
        "status": "allowed", "rateLimitType": "seven_day", "overageStatus": "rejected", "isUsingOverage": False,
        "unifiedWindows": {"seven_day": {"utilization": 0.7, "status": "allowed"}},
        "usageScopes": {"others": {"0a1b": {"utilization": 0.9, "at_limit": False}}}, **info}}


def _result(**fields):
    return {"type": "result", "subtype": "success", "is_error": False, "num_turns": 3, "duration_ms": 7,
            "total_cost_usd": 0.02, "result": '{"price":5}', "structured_output": {"price": 5},
            "usage": {"input_tokens": 2, "output_tokens": 8, "cache_creation_input_tokens": 11,
                      "cache_read_input_tokens": 0, "output_tokens_details": {"thinking_tokens": 3},
                      "server_tool_use": {"web_search_requests": 0}, "service_tier": "standard",
                      "iterations": [{"type": "message", "input_tokens": 1, "output_tokens": 5}]}, **fields}


def _tool(name, value, call="t1"):
    return {"type": "assistant", "message": {"content": [{"type": "tool_use", "id": call, "name": name, "input": value}]}}


def _returned(text, call="t1"):
    return {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": call, "content": text}]}}


GOOD = [_init(), _tool("StructuredOutput", {"price": 5}), _returned("Structured output provided successfully"),
        _rate(), _result()]


class _Fake:
    def __init__(self, folder: Path) -> None:
        self.folder = folder
        (folder / "claude.py").write_text(FAKE_CLAUDE)
        self.flavor = claude_p.model_copy(update={"base_argv": [sys.executable, str(folder / "claude.py"), "-p"]})
        self.summary = WorkflowUsageSummary()
        self.plan(GOOD)

    def plan(self, events, *, exit=0):
        lines = [json.dumps(e) if isinstance(e, dict) else e for e in events]
        (self.folder / "plan.json").write_text(json.dumps({"lines": lines, "exit": exit}))

    async def run(self, context, capability=None, **fields):
        request = {"prompt": "What does it cost?", "allowed_tools": [], "json_schema": SCHEMA, "timeout_s": 30,
                   "locked_subscription_run": True, **fields}
        capability = capability or CliAgentCapability(self.flavor, name="ask")
        with workflow_usage_scope(WorkflowUsageContext(context.run_context, self.summary, WorkflowBudget())):
            return await capability(context, CliAgentRequest(**request))

    @property
    def seen(self):
        return json.loads((self.folder / "seen.json").read_text())

    @property
    def started(self):
        return (self.folder / "seen.json").exists()


@pytest.fixture
def claude(tmp_path, monkeypatch):
    for name in ("ANTHROPIC_API_KEY", "CLAUDE_CODE_OAUTH_TOKEN"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(allowance, "_KEPT", {})
    folder = tmp_path / "fake"
    folder.mkdir()
    return _Fake(folder)


async def test_a_locked_run_answers_and_reports_its_searches_and_the_weekly_figure(claude, capability_context):
    query = {"query": "example query", "mode": "standard"}
    claude.plan([_init(["StructuredOutput", "WebSearch"]), {"type": "system", "subtype": "thinking_tokens"},
                 _tool("WebSearch", query), _rate(unifiedWindows={
                     "five_hour": {"utilization": 0.2, "resetsAt": 1766671200}, "seven_day": {"utilization": 0.7}}),
                 {**_returned(FOUND), "tool_use_result": {"query": "example query", "results": [], "searchCount": 1}},
                 _tool("StructuredOutput", {"price": 5}, "t2"),
                 _returned("Structured output provided successfully", "t2"),
                 _result(modelUsage={"claude-sonnet-5-6": {"inputTokens": 2, "outputTokens": 8, "thinkingTokens": 3,
                                                           "cacheCreationInputTokens": 11, "costUSD": 0.02}})])
    done = await claude.run(capability_context, allowed_tools=["WebSearch"])

    assert done.status == "accepted", done.error
    assert done.output.parsed == {"price": 5} and json.loads(done.output.text) == {"price": 5}
    assert [use.model_dump() for use in done.output.tool_uses] == [
        {"name": "WebSearch", "input": query, "output": FOUND}]
    assert done.output.weekly_utilization == 0.7
    assert [(w.name, w.used, w.left, w.resets_at) for w in done.output.allowance_windows] == [
        ("5-hour", 0.2, 0.8, 1766671200), ("weekly", 0.7, 0.3, None)]
    assert done.output.answered_by == "claude-sonnet-5-6"
    assert done.output.usage_by_model["claude-sonnet-5-6"].cost_usd == 0.02
    assert done.output.num_turns == 3
    assert [(e.total_tokens, e.success, e.cost_class) for e in claude.summary.events] == [
        (10, True, "subscription_notional")]
    usage = done.output.normalized_usage
    assert (done.output.reasoning_output_tokens, usage.non_reasoning_output_tokens, usage.output_tokens) == (3, 5, 8)
    assert done.output.notional_cost_usd == 0.02


@pytest.mark.parametrize("details, reasoning", [
    ({"thinking_tokens": 3}, 3), ({"thinking_tokens": 9}, 0), ({"thinking_tokens": "3"}, 0), ({}, 0), (None, 0)])
def test_thinking_tokens_are_a_part_of_the_output_and_a_bad_count_does_not_lose_the_usage(details, reasoning):
    process = {"stdout": json.dumps({"type": "result", "result": "x", "usage": {
        "input_tokens": 2, "output_tokens": 8, "output_tokens_details": details}})}
    parsed = parse_cli_process_output(claude_p, process)
    assert parsed.usage_error is None
    assert (parsed.reasoning_output_tokens, parsed.output_tokens) == (reasoning, 8)


async def test_a_locked_run_without_a_schema_returns_the_text(claude, capability_context):
    claude.plan([_init([]), _rate(), _result(result="plain words", structured_output=None)])
    done = await claude.run(capability_context, json_schema=None, expect_json_result=False)
    assert done.status == "accepted" and done.output.text == "plain words" and done.output.parsed is None


async def test_the_child_gets_only_the_listed_environment_and_the_isolating_flags(
    claude, capability_context, monkeypatch
):
    monkeypatch.setenv("SECRET_OF_THE_PARENT", "x")
    monkeypatch.setenv("LANG", "C")
    await claude.run(capability_context, allowed_tools=["WebSearch"], model="sonnet",
                     extra_argv=["--system-prompt", "Be brief."])

    environment = set(claude.seen["env"]) - {"LC_CTYPE", "__CF_USER_TEXT_ENCODING"}  # set by Python and macOS
    assert environment == {name for name in subscription.CHILD_ENVIRONMENT if name in os.environ} | {
        "DISABLE_UPDATES", "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC"}
    assert claude.seen["argv"] == [
        "-p", "--model", "sonnet", "--tools", "WebSearch", "--allowedTools", "WebSearch", "--safe-mode",
        "--strict-mcp-config", "--setting-sources", "", "--disable-slash-commands", "--no-chrome",
        "--no-session-persistence", "--permission-mode", "dontAsk", "--output-format", "stream-json", "--verbose",
        "--json-schema", json.dumps(SCHEMA), "--system-prompt", "Be brief."]
    assert claude.seen["stdin"] == "What does it cost?"
    assert claude.seen["files"] == []


OTHER_PAY = ("ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_BASE_URL",
             "CLAUDE_CODE_USE_BEDROCK", "CLAUDE_CODE_USE_VERTEX", "CLAUDE_CODE_USE_FOUNDRY")


@pytest.mark.parametrize("paid", [False, True])
async def test_with_token_and_key_on_one_machine_each_run_gets_the_one_it_chose(
    claude, capability_context, monkeypatch, paid
):
    for name in ("CLAUDE_CODE_OAUTH_TOKEN", "ANTHROPIC_API_KEY", *OTHER_PAY):
        monkeypatch.setenv(name, "x")
    claude.plan([_init(key="ANTHROPIC_API_KEY" if paid else "none"), *GOOD[1:]])
    done = await claude.run(capability_context, **(PAID if paid else {}))
    assert done.status == "accepted", done.error
    given = {"CLAUDE_CODE_OAUTH_TOKEN", "ANTHROPIC_API_KEY", *OTHER_PAY} & set(claude.seen["env"])
    assert given == {"ANTHROPIC_API_KEY" if paid else "CLAUDE_CODE_OAUTH_TOKEN"}
    assert [e.cost_class for e in claude.summary.events] == ["metered" if paid else "subscription_notional"]


@pytest.mark.parametrize("change", [
    lambda request: request.extra_argv.append("--dangerously-skip-permissions"),
    lambda request: request.allowed_tools.append("mcp__mail__send"),
    lambda request: request.mcp_servers.append(McpServerConfig(name="mail", command="x"))])
async def test_a_request_that_was_opened_after_it_was_built_does_not_start(claude, capability_context, change):
    request = CliAgentRequest(prompt="p", allowed_tools=[], timeout_s=30, locked_subscription_run=True)
    change(request)
    done = await CliAgentCapability(claude.flavor)(capability_context, request)
    assert done.status == "failed" and "locked subscription run" in done.error
    assert not claude.started


async def test_a_missing_program_raises_as_in_an_ordinary_run(claude, capability_context):
    capability = CliAgentCapability(claude_p.model_copy(update={"base_argv": ["/no/such/claude", "-p"]}))
    with pytest.raises(FileNotFoundError):  # the engine makes a failed step of it
        await claude.run(capability_context, capability)


@pytest.mark.parametrize("init", [
    _init(["StructuredOutput", "Bash"]), _init([]), _init(["StructuredOutput"], [{"name": "mail"}]),
    _init(key="ANTHROPIC_API_KEY"), _init(key="/login managed key"), _init(key=None), {"type": "system", "subtype": "init"}])
async def test_a_run_that_starts_differently_is_stopped_at_once(claude, capability_context, init):
    claude.plan([init, 20, *GOOD[1:]])
    done = await asyncio.wait_for(claude.run(capability_context), 15)
    assert done.status == "failed" and done.output.text == "" and done.output.parsed is None
    assert not (claude.folder / "ended").exists()
    assert [event.success for event in claude.summary.events] == [False]


@pytest.mark.parametrize("events", [
    [_init(), _tool("Bash", {"command": "ls"})], [_init(), _tool("WebSearch", {"query": "a"})],
    [_tool("StructuredOutput", {"price": 5}), _init()]])
async def test_a_tool_call_that_was_not_asked_for_or_came_before_the_start_stops_the_run(
    claude, capability_context, events
):
    claude.plan([*events, 20, _rate(), _result()])
    done = await asyncio.wait_for(claude.run(capability_context), 15)
    assert done.status == "failed" and "tool" in done.error
    assert done.output.text == "" and done.output.parsed is None
    assert not (claude.folder / "ended").exists()


@pytest.mark.parametrize("overage", [
    _rate(isUsingOverage=True), _rate(isUsingOverage=None), _rate(isUsingOverage="false"),
    {"type": "rate_limit_event"}, None])
async def test_overage_that_is_not_clearly_off_drops_the_answer_and_keeps_the_usage(
    claude, capability_context, overage
):
    claude.plan([_init(), *([overage] if overage else []), _result()])
    done = await claude.run(capability_context)
    assert done.status == "failed" and "overage" in done.error
    assert done.output.text == "" and done.output.parsed is None
    assert [(e.total_tokens, e.success) for e in claude.summary.events] == [(10, False)]


async def test_one_clear_false_does_not_hide_an_overage(claude, capability_context):
    claude.plan([_init(), _rate(isUsingOverage=True), _rate(), _result()])
    assert (await claude.run(capability_context)).status == "failed"


async def test_a_run_on_overage_does_not_go_on_working(claude, capability_context, monkeypatch):
    monkeypatch.setattr(subscription, "OVERAGE_GRACE_S", 0.2)
    claude.plan([_init(), _rate(isUsingOverage=True), 20, _result()])
    done = await asyncio.wait_for(claude.run(capability_context), 15)
    assert done.status == "failed" and "overage" in done.error
    assert not (claude.folder / "ended").exists()


@pytest.mark.parametrize("events, exit", [
    ([_init(), _rate()], 0), ([_rate(), _result()], 0), ([_init(), _rate(), _result(structured_output=None)], 0),
    ([_init(), _rate(), _result(is_error=True)], 0), ([_init(), "{broken", _rate(), _result()], 0), (GOOD, 1),
    ([*GOOD, 20], 0)])
async def test_an_incomplete_or_failed_stream_is_not_an_answer(claude, capability_context, events, exit):
    claude.plan(events, exit=exit)
    done = await claude.run(capability_context, timeout_s=3 if 20 in events else 30)
    assert done.status == ("partial" if 20 in events else "failed") and done.error
    assert done.output.text == "" and done.output.parsed is None
    has_usage = any(isinstance(event, dict) and event["type"] == "result" for event in events)
    assert [event.total_tokens for event in claude.summary.events] == [10 if has_usage else 0]


async def test_a_long_stream_is_still_a_complete_answer(claude, capability_context):
    page = "x" * 700_000
    claude.plan([_init(["WebSearch", "StructuredOutput"]), _tool("WebSearch", {"query": "a"}), _returned(page),
                 _tool("WebSearch", {"query": "b"}, "t2"), _returned(page, "t2"), _rate(), _result()])
    done = await claude.run(capability_context, allowed_tools=["WebSearch"])
    assert done.status == "accepted", done.error
    assert [len(use.output) for use in done.output.tool_uses] == [700_000, 700_000]


async def test_a_time_out_and_a_caller_cancellation_keep_their_own_outcome(claude, capability_context):
    claude.plan([_init(), 20])
    late = await claude.run(capability_context, timeout_s=1.5)
    assert late.status == "partial" and "timed out" in late.error

    task = asyncio.create_task(claude.run(capability_context))
    await asyncio.sleep(1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


async def test_the_raw_stream_does_not_reach_the_run_record(claude, capability_context, monkeypatch):
    from ai_workflow_tools.cli_agents import capability as owner

    records = []

    class Spy:
        def record(self, **fields):
            records.append(fields)

    monkeypatch.setattr(owner, "current_observation_capture", Spy)
    claude.plan([{**_init(), "account": "someone@example.com"}, *GOOD[1:]])
    assert (await claude.run(capability_context)).status == "accepted"
    assert len(records) == 2 and "someone@example.com" not in repr(records)


@pytest.mark.parametrize("fields, word", [
    ({"allowed_tools": None}, "allowed_tools"), ({"allowed_tools": ["mcp__mail__send"]}, "MCP"),
    ({"mcp_servers": [McpServerConfig(name="mail", command="x")]}, "MCP"), ({"subscription_mode": False}, "subscription"),
    ({"extra_argv": ["--dangerously-skip-permissions"]}, "extra_argv"), ({"extra_argv": ["--system-prompt"]}, "extra_argv"),
    ({"extra_argv": ["--system-prompt", "--settings"]}, "extra_argv"), ({"extra_argv": ["--effort=low"]}, "extra_argv")])
def test_a_request_that_would_open_the_lock_is_refused(fields, word):
    with pytest.raises(ValidationError, match=word):
        CliAgentRequest(**{"prompt": "p", "allowed_tools": [], "locked_subscription_run": True, **fields})


STARTS = {"image/jpeg": b"\xff\xd8\xff\xe0", "image/png": b"\x89PNG\r\n\x1a\n", "image/webp": b"RIFF\0\0\0\0WEBP",
          "image/gif": b"GIF89a"}


def photo(kind="image/jpeg", size=40, *, raw=None):
    raw = raw or STARTS[kind] + (b"photo-%d-" % size * size)[:size]
    return ImageInput(source="base64", media_type=kind, data=base64.b64encode(raw).decode())


async def test_photos_go_into_the_question_before_the_text(claude, capability_context):
    photos = [photo(kind) for kind in STARTS]
    done = await claude.run(capability_context, images=photos, extra_argv=["--effort", "low"])
    assert done.status == "accepted", done.error
    with_photos = claude.seen
    line, rest = with_photos["stdin"].split("\n")
    assert rest == "" and json.loads(line) == {"type": "user", "message": {"role": "user", "content": [
        *({"type": "image", "source": {"type": "base64", "media_type": one.media_type, "data": one.data}} for one in photos),
        {"type": "text", "text": "What does it cost?"}]}}

    await claude.run(capability_context, extra_argv=["--effort", "low"])
    without = claude.seen  # the exact command and stdin of a run without photos are asserted above
    assert without["stdin"] == "What does it cost?"
    at = with_photos["argv"].index("--input-format")
    assert with_photos["argv"][at:at + 2] == ["--input-format", "stream-json"]
    assert with_photos["argv"][:at] + with_photos["argv"][at + 2:] == without["argv"]
    assert with_photos["files"] == []


async def test_twelve_photos_of_two_and_a_half_megabytes_arrive_whole(claude, capability_context):
    photos = [photo(kind, 2_500_000 + n) for n, kind in enumerate(list(STARTS)[:3] * 4)]
    done = await claude.run(capability_context, images=photos)
    assert done.status == "accepted", done.error
    *sent, _ = json.loads(claude.seen["stdin"])["message"]["content"]
    assert [part["source"]["data"] for part in sent] == [one.data for one in photos]


@pytest.mark.parametrize("images, reason", [
    ([photo(), ImageInput(source="path", data="/tmp/x.jpg")], "photo 2: .* base64, not as path"),
    ([photo(), photo(), ImageInput(source="url", data="https://example.com/x.jpg")], "photo 3: .* not as url"),
    ([ImageInput(source="base64", data="/9j/", media_type="image/heic")], "photo 1: its media type"),
    ([photo(), ImageInput(source="base64", data="/9j/\nAAAA")], "photo 2: its data is not base64"),
    ([photo(), photo(raw=STARTS["image/webp"])], "photo 2: it is given as image/jpeg, but its bytes are image/webp"),
    ([photo(raw=b"<html>")], "photo 1: .* none of the known types"),
    ([photo()] * 21, "21 photos, at most 20"),
    ([photo(), photo(size=17_250_001)], "photo 2: 23,000,\\d+ bytes as base64, at most 23,000,000"),
    ([photo(size=7_000_000)] * 11, "photo 11: with it the photos have .* at most 100,000,000 together"),
])
def test_a_photo_that_cannot_be_sent_is_refused_by_its_position(images, reason):
    with pytest.raises(ValidationError, match=reason) as refused:
        CliAgentRequest(prompt="p", allowed_tools=[], locked_subscription_run=True, images=images)
    assert not any(one.data[:20] in str(refused.value) for one in images if len(one.data) > 30)


async def test_photos_need_the_locked_run_and_are_checked_again_at_the_start(claude, capability_context, tmp_path):
    with pytest.raises(ValidationError, match="images"):
        CliAgentRequest(prompt="p", images=[photo()])
    request = CliAgentRequest(prompt="p", allowed_tools=[], timeout_s=30, locked_subscription_run=True,
                              images=[photo()], workspace_dir=str(tmp_path))
    with pytest.raises(ValueError, match="locked_subscription_run"):
        build_cli_agent_invocation(codex_exec, request)
    request.images += (photo("image/png", raw=b"other"),)
    done = await CliAgentCapability(claude.flavor)(capability_context, request)
    assert done.status == "failed" and "photo 2" in done.error and not claude.started


def test_a_dumped_request_has_json_types_only():
    assert CliAgentRequest(prompt="p").model_dump()["images"] == []
    request = CliAgentRequest(prompt="p", allowed_tools=[], locked_subscription_run=True, images=[photo()])
    dumped = request.model_dump()
    assert dumped == json.loads(json.dumps(dumped)) and CliAgentRequest.model_validate(dumped) == request


@pytest.mark.parametrize("flavor", ["claude_p", "codex_exec"])
async def test_photos_added_later_to_an_ordinary_run_do_not_start_it(claude, capability_context, tmp_path, flavor):
    flavor = claude.flavor.model_copy(update={"name": flavor})
    request = CliAgentRequest(prompt="p", timeout_s=30, workspace_dir=str(tmp_path / "w"), allowance_floor=0.02)
    request.images = (photo(),)
    done = await CliAgentCapability(flavor)(capability_context, request)
    assert done.status == "failed" and "images" in done.error and done.metadata["pre_spawn_denial"]
    assert not claude.started and not (claude.folder / "calls").exists()  # nor was the allowance asked
    with pytest.raises(ValueError, match="images"):
        build_cli_agent_invocation(flavor, request)


@pytest.mark.parametrize("size", [40, 5_000])  # short data does not look like base64 to the record's own filter
async def test_nothing_of_a_photo_reaches_the_record_of_a_run(claude, tmp_path, size, caplog):
    ask, one = CliAgentCapability(claude.flavor, name="ask"), photo("image/png", size)

    async def judge(context, payload):  # the engine takes no photo as the input of a step, so the step adds it
        return await ask(context, CliAgentRequest(
            prompt=payload["question"], allowed_tools=[], json_schema=SCHEMA, timeout_s=30,
            locked_subscription_run=True, images=[one]))

    engine = (WorkflowEngineBuilder().with_observation(
        ObservationConfig(enabled=True, bundle_dir=str(tmp_path / "bundles"), capture="full"))
        .register_capability("judge", judge, kind="agent")
        .register_workflow(WorkflowBuilder("ad").step("judge").build()).build())
    with caplog.at_level("DEBUG"):
        result = await engine.run("ad", {"question": "What does it cost?"})
    assert result.status == "completed", result
    record = "".join(path.read_text() for path in (tmp_path / "bundles").rglob("*") if path.is_file())
    assert "What does it cost?" in record and one.data[:30] not in record + caplog.text + repr(result)
    bodies = [json.loads(detail.body_bytes) for detail in ObservationReader(result.observation_bundle_path)
              .iter_detail_bodies(kinds={"rendered_prompt"}, max_body_bytes=10_000)]
    assert [body["images"] for body in bodies] == [[{"media_type": "image/png", "bytes": len(base64.b64decode(one.data))}]]


@pytest.mark.parametrize("how", ["built", "copied dict", "copied photo", "assigned"])
@pytest.mark.parametrize("size", [40, 5_000])
@pytest.mark.filterwarnings("error")
async def test_the_engines_own_record_of_the_request_has_only_type_and_size(claude, capability_context, how, size):
    details, registry = InMemoryDetailSink(), CapabilityRegistry()
    ask = CliAgentCapability(claude.flavor, name="ask", side_effects=[])
    registry.register(ask.spec, ask)
    one = photo("image/png", size).model_copy(update={"role": "bedroom-of-the-seller", "metadata": {"file": "seller.jpg"}})
    request = CliAgentRequest(
        prompt="What does it cost?", allowed_tools=[], json_schema=SCHEMA, timeout_s=30, locked_subscription_run=True,
        images=[one] if how == "built" else [])
    if how.startswith("copied"):
        request = request.model_copy(update={"images": [one.model_dump() if how == "copied dict" else one]})
    elif how == "assigned":
        request.images = (one,)
    with workflow_usage_scope(WorkflowUsageContext(capability_context.run_context, claude.summary, WorkflowBudget())):
        done = await CapabilityRuntime(registry, detail_sink=details, capture_detail_text=True).invoke(
            "ask", request, capability_context)
    assert done.status == "accepted", done.error  # the run checks the photo itself
    assert one.data in claude.seen["stdin"]
    record, = [detail for detail in details.details if detail.kind == "tool_payload"]
    record = record.model_dump_json()
    assert "What does it cost?" in record
    assert ('{"media_type":"image/png","bytes":%d}' % len(base64.b64decode(one.data)) in record) == (how == "built")
    assert ("unchecked photo, left out" in record) == (how != "built")
    for hidden in (one.data[:30], one.fingerprint()["sha12"], "seller"):
        assert hidden not in record


@pytest.mark.parametrize("change, wrong", [
    ({"media_type": "image/png"}, {}), ({"source": "disk"}, {}), ({"data": None}, {}), ({}, {"timeout_s": -1})])
def test_no_form_of_an_error_holds_the_prompt_or_a_photo(change, wrong):
    image = {**photo(size=5_000).model_dump(), "role": "seller", **change}
    image = {key: value for key, value in image.items() if value is not None}
    given = {"prompt": "secret question", "allowed_tools": [], "locked_subscription_run": True, "images": [image], **wrong}
    for build in (lambda: CliAgentRequest(**given), lambda: CliAgentRequest.model_validate(given)):
        with pytest.raises(ValidationError) as refused:
            build()
        for text in (str(refused.value), repr(refused.value.errors()), refused.value.json()):
            assert "secret question" not in text and photo(size=5_000).data[:30] not in text and "seller" not in text
        assert refused.value.errors()[0]["msg"]


def test_a_schema_outside_the_locked_run_is_refused():
    with pytest.raises(ValidationError, match="json_schema"):
        CliAgentRequest(prompt="p", json_schema=SCHEMA)


def test_codex_refuses_the_locked_run(tmp_path):
    request = CliAgentRequest(prompt="p", workspace_dir=str(tmp_path), allowed_tools=[], locked_subscription_run=True)
    with pytest.raises(ValueError, match="locked_subscription_run"):
        build_cli_agent_invocation(codex_exec, request)


# Seen with a made-up token and with no sign-in at all (2.1.358, 25 Dec 2026). No real token was tried.
def _refused_sign_in(text, **fields):
    return [
        {"type": "system", "subtype": "ui_invalidate"}, _init(["StructuredOutput"]),
        {"type": "assistant", "error": "authentication_failed", "message": {"content": [{"type": "text", "text": text}]}},
        {**_result(is_error=True, structured_output=None, result=text, total_cost_usd=0, **fields),
         "usage": {"input_tokens": 0, "output_tokens": 0}},
    ]


async def test_a_token_reaches_the_locked_run(claude, capability_context, monkeypatch):
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "token-value")
    done = await claude.run(capability_context)
    assert done.status == "accepted", done.error
    assert claude.seen["env"]["CLAUDE_CODE_OAUTH_TOKEN"] == "token-value"
    assert "token-value" not in repr(claude.seen["argv"])


@pytest.mark.parametrize("events", [
    _refused_sign_in("Failed to authenticate. API Error: 401 OAuth access token is invalid.",
                     api_error_status=401, api_error_type="authentication_error"),
    _refused_sign_in("Not logged in · Please run /login")])
async def test_a_refused_sign_in_has_its_own_name(claude, capability_context, events):
    claude.plan(events, exit=1)
    done = await claude.run(capability_context)
    assert done.status == "failed" and "sign-in" in done.error and "overage" not in done.error
    assert done.metadata["provider_error_diagnostic"]["category"] == "authentication"
    assert done.output.text == "" and done.output.parsed is None
    assert [(e.total_tokens, e.success) for e in claude.summary.events] == [(0, False)]


LATER = {"resetsAt": 4102444800}


@pytest.mark.parametrize("event, reason", [
    (_rate(unifiedWindows={"seven_day": {"utilization": 0.98, **LATER}}), "weekly .* 2% left"),
    (_rate(unifiedWindows={"seven_day": {"utilization": 0.1, **LATER}, "five_hour": {"utilization": 1, **LATER}}), "5-hour"),
    (_rate(status="rejected"), "rejects")])
async def test_a_locked_run_stops_at_the_floor_and_the_next_one_does_not_start(
    claude, capability_context, monkeypatch, event, reason
):
    monkeypatch.setattr(subscription, "OVERAGE_GRACE_S", 0.2)
    claude.plan([_init(), event, 20, _result()])
    done = await asyncio.wait_for(claude.run(capability_context, allowance_floor=0.02), 15)
    assert done.status == "failed" and re.search(reason, done.error)
    assert done.metadata["allowance_error"]["kind"] == "AllowanceExhausted"
    assert done.output.text == "" and done.output.parsed is None and not (claude.folder / "ended").exists()

    (claude.folder / "seen.json").unlink()
    refused = await claude.run(capability_context, allowance_floor=0.02)
    assert refused.status == "failed" and re.search(reason, refused.error) and not claude.started
    assert refused.metadata["pre_spawn_denial"] and refused.metadata["allowance_error"] == done.metadata["allowance_error"]


@pytest.mark.parametrize("status, reason", [("rejected", "rejects"), ("allowed", "scope")])
async def test_a_limit_of_one_model_stops_its_run_and_the_next_model_runs(
    claude, capability_context, monkeypatch, scope_limit, status, reason
):
    monkeypatch.setattr(subscription, "OVERAGE_GRACE_S", 0.2)
    claude.plan([_init(), _rate(**{**scope_limit["own"], "status": status}), 20, _result()])
    done = await asyncio.wait_for(claude.run(capability_context, model="fable", allowance_floor=0.02), 15)
    assert done.status == "failed" and re.search(reason, done.error)
    assert done.metadata["allowance_error"]["kind"] == "AllowanceExhausted"

    claude.plan([*GOOD[:3], _rate(**scope_limit["others"]), _result()])
    for _ in range(2):  # the second start reads what the first one kept
        done = await claude.run(capability_context, model="opus", allowance_floor=0.02)
        assert done.status == "accepted", done.error


async def test_a_locked_run_with_enough_left_makes_no_extra_call_and_off_means_off(claude, capability_context):
    done = await claude.run(capability_context, allowance_floor=0.02)
    assert done.status == "accepted", done.error
    assert (claude.folder / "calls").read_text() == "x"
    assert [window.used for window in allowance._KEPT["claude_p"].windows] == [0.7]

    claude.plan([_init(), _tool("StructuredOutput", {"price": 5}),
                 _rate(status="rejected", unifiedWindows={"seven_day": "?"}), _result()])
    done = await claude.run(capability_context)
    assert done.status == "accepted" and done.output.allowance_windows == []


async def test_paid_overage_keeps_its_own_reason_and_refuses_the_next_start(claude, capability_context):
    claude.plan([_init(), _rate(isUsingOverage=True), _result()])
    done = await claude.run(capability_context, allowance_floor=0.02)
    assert done.status == "failed" and "overage" in done.error and "allowance_error" not in done.metadata
    refused = await claude.run(capability_context, allowance_floor=0.02)
    assert refused.metadata["pre_spawn_denial"] and "overage" in refused.error


async def test_an_allowance_the_run_does_not_explain_refuses_the_answer(claude, capability_context):
    claude.plan([_init(), _rate(unifiedWindows={}), _result()])
    done = await claude.run(capability_context, allowance_floor=0.02)
    assert done.status == "failed" and done.metadata["allowance_error"] == {"kind": "AllowanceUnknown", "route": "claude_p"}


PAID = {"paid_api_key": True, "cli_max_budget_usd": 0.5}


async def test_a_paid_run_uses_the_key_and_is_booked_as_spend(claude, capability_context, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "key-value")
    claude.plan([_init(key="ANTHROPIC_API_KEY"), _tool("StructuredOutput", {"price": 5}), _result()])
    done = await claude.run(capability_context, **PAID)
    assert done.status == "accepted", done.error
    assert done.output.parsed == {"price": 5}
    assert claude.seen["env"]["ANTHROPIC_API_KEY"] == "key-value"
    argv = claude.seen["argv"]
    assert argv[argv.index("--max-budget-usd") + 1] == "0.5" and "key-value" not in repr(argv)
    (event,) = claude.summary.events
    assert (event.cost_class, event.estimated_usd, event.provider_reported_notional_usd) == ("metered", 0.02, None)


@pytest.mark.parametrize("key", ["none", "/login managed key", None])
async def test_a_paid_run_on_another_sign_in_is_stopped(claude, capability_context, monkeypatch, key):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "key-value")
    claude.plan([_init(key=key), 20, *GOOD[1:]])
    done = await asyncio.wait_for(claude.run(capability_context, **PAID), 15)
    assert done.status == "failed" and "ANTHROPIC_API_KEY" in done.error and done.output.parsed is None
    assert not (claude.folder / "ended").exists()


async def test_a_paid_run_without_its_key_does_not_start(claude, capability_context):
    done = await claude.run(capability_context, **PAID)
    assert done.status == "failed" and "ANTHROPIC_API_KEY is not set" in done.error
    assert done.metadata["pre_spawn_denial"] and not claude.started


async def test_a_run_that_reached_its_dollar_limit_says_so_and_keeps_the_cost(claude, capability_context, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "key-value")
    claude.plan([_init(key="ANTHROPIC_API_KEY"), _tool("StructuredOutput", {"price": 5}),
                 _result(is_error=True, subtype="error_max_budget_usd", structured_output=None)], exit=1)
    done = await claude.run(capability_context, **PAID)
    assert done.status == "failed" and "dollar limit" in done.error
    assert done.metadata["provider_error_diagnostic"]["category"] == "budget"
    assert done.output.text == "" and done.output.parsed is None
    assert [(e.total_tokens, e.estimated_usd, e.success) for e in claude.summary.events] == [(10, 0.02, False)]


async def test_a_refused_subscription_run_does_not_become_a_paid_one(claude, capability_context, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "key-value")
    claude.plan(_refused_sign_in("Not logged in"), exit=1)
    assert (await claude.run(capability_context)).status == "failed"
    assert (claude.folder / "calls").read_text() == "x" and "ANTHROPIC_API_KEY" not in claude.seen["env"]


@pytest.mark.parametrize("fields, word", [
    ({"cli_max_budget_usd": None}, "cli_max_budget_usd"), ({"allowance_floor": 0.02}, "allowance_floor"),
    ({"locked_subscription_run": False}, "paid_api_key")])
def test_a_paid_choice_that_does_not_fit_is_refused(fields, word):
    with pytest.raises(ValidationError, match=word):
        CliAgentRequest(**{"prompt": "p", "allowed_tools": [], "locked_subscription_run": True, **PAID, **fields})

