"""The locked-down subscription run of claude_p.

The stream fixtures are cut down from two real locked calls (Claude Code 2.1.358, 24 Dec 2026,
made-up questions): their order and field names, with other values. ``isUsingOverage: true``, an
error and every other failure here are assumptions: the real call had none.
"""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import sys

from pydantic import ValidationError
import pytest

from ai_workflow_engine.budget import WorkflowBudget, WorkflowUsageContext, workflow_usage_scope
from ai_workflow_engine.models import WorkflowUsageSummary
from ai_workflow_tools.cli_agents import (
    CliAgentCapability,
    CliAgentRequest,
    McpServerConfig,
    build_cli_agent_invocation,
    claude_p,
    codex_exec,
)
from ai_workflow_tools.cli_agents import subscription
from ai_workflow_tools.cli_agents.usage import parse_cli_process_output

pytestmark = pytest.mark.unit

SCHEMA = {"type": "object", "properties": {"price": {"type": "integer"}}, "required": ["price"]}
SIGNED_IN = {"loggedIn": True, "authMethod": "claude.ai", "apiProvider": "firstParty", "subscriptionType": "max"}
FOUND = ('Web search results for query: "example query"\n\nLinks: [{"title":"Example","url":"https://example.com/a"}]'
         "\n\nThe price is 5.\n\n\nREMINDER: You MUST include the sources above in your response to the user using "
         "markdown hyperlinks.")

# Stands in for `claude`. Settings come from a file beside it: the run must not pass its environment on.
FAKE_CLAUDE = '''
import json, os, sys, time
from pathlib import Path
here = Path(__file__).parent
plan = json.loads((here / "plan.json").read_text())
if sys.argv[1:] == ["auth", "status"]:
    with (here / "sign_ins").open("a") as log:
        log.write("x")
    print(plan["sign_in"])
    raise SystemExit(plan["sign_in_exit"])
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

    def plan(self, events, *, sign_in=SIGNED_IN, sign_in_exit=0, exit=0):
        lines = [json.dumps(e) if isinstance(e, dict) else e for e in events]
        said = sign_in if isinstance(sign_in, str) else json.dumps(sign_in)
        (self.folder / "plan.json").write_text(json.dumps(
            {"lines": lines, "sign_in": said, "sign_in_exit": sign_in_exit, "exit": exit}))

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
    for name in subscription.REFUSED_ENVIRONMENT:
        monkeypatch.delenv(name, raising=False)
    folder = tmp_path / "fake"
    folder.mkdir()
    return _Fake(folder)


async def test_a_locked_run_answers_and_reports_its_searches_and_the_weekly_figure(claude, capability_context):
    query = {"query": "example query", "mode": "standard"}
    claude.plan([_init(["StructuredOutput", "WebSearch"]), {"type": "system", "subtype": "thinking_tokens"},
                 _tool("WebSearch", query), _rate(),
                 {**_returned(FOUND), "tool_use_result": {"query": "example query", "results": [], "searchCount": 1}},
                 _tool("StructuredOutput", {"price": 5}, "t2"),
                 _returned("Structured output provided successfully", "t2"), _result()])
    done = await claude.run(capability_context, allowed_tools=["WebSearch"])

    assert done.status == "accepted", done.error
    assert done.output.parsed == {"price": 5} and json.loads(done.output.text) == {"price": 5}
    assert [use.model_dump() for use in done.output.tool_uses] == [
        {"name": "WebSearch", "input": query, "output": FOUND}]
    assert done.output.weekly_utilization == 0.7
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
    assert environment == {name for name in subscription.CHILD_ENVIRONMENT if name in os.environ}
    assert claude.seen["argv"] == [
        "-p", "--model", "sonnet", "--tools", "WebSearch", "--allowedTools", "WebSearch", "--safe-mode",
        "--strict-mcp-config", "--setting-sources", "", "--disable-slash-commands", "--no-chrome",
        "--no-session-persistence", "--permission-mode", "dontAsk", "--output-format", "stream-json", "--verbose",
        "--json-schema", json.dumps(SCHEMA), "--system-prompt", "Be brief."]
    assert claude.seen["stdin"] == "What does it cost?"
    assert claude.seen["files"] == []


@pytest.mark.parametrize("name", ["ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_BASE_URL",
                                  "CLAUDE_CODE_USE_BEDROCK", "CLAUDE_CODE_USE_VERTEX", "CLAUDE_CODE_USE_FOUNDRY"])
async def test_another_way_to_pay_in_the_environment_refuses_the_run(claude, capability_context, monkeypatch, name):
    monkeypatch.setenv(name, "secret-value")
    done = await claude.run(capability_context)
    assert done.status == "failed" and name in done.error and "secret-value" not in done.error
    assert not claude.started and claude.summary.events == []


@pytest.mark.parametrize("sign_in", [
    "not json", "[]", {}, {**SIGNED_IN, "loggedIn": False}, {**SIGNED_IN, "loggedIn": "yes"},
    {**SIGNED_IN, "authMethod": "api_key"}, {**SIGNED_IN, "apiProvider": "bedrock"},
    {**SIGNED_IN, "subscriptionType": None}])
async def test_any_other_sign_in_refuses_the_run(claude, capability_context, sign_in):
    claude.plan(GOOD, sign_in=sign_in)
    done = await claude.run(capability_context)
    assert done.status == "failed" and "sign" in done.error
    assert not claude.started


async def test_the_sign_in_is_checked_before_every_run(claude, capability_context):
    results = await asyncio.gather(*(claude.run(capability_context) for _ in range(4)))
    assert [done.status for done in results] == ["accepted"] * 4
    assert (claude.folder / "sign_ins").read_text() == "xxxx"

    claude.plan(GOOD, sign_in={**SIGNED_IN, "loggedIn": False})
    after_the_logout = await claude.run(capability_context)
    assert after_the_logout.status == "failed" and "sign" in after_the_logout.error


async def test_a_failed_sign_in_check_refuses_the_run_whatever_it_printed(claude, capability_context):
    claude.plan(GOOD, sign_in_exit=1)
    done = await claude.run(capability_context)
    assert done.status == "failed" and "sign" in done.error
    assert not claude.started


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


async def test_a_change_to_the_request_during_the_sign_in_check_does_not_reach_the_command(
    claude, capability_context, monkeypatch
):
    request = CliAgentRequest(
        prompt="p", allowed_tools=[], json_schema=SCHEMA, timeout_s=30, locked_subscription_run=True)
    check = subscription._check_sign_in

    def check_and_change(*args):
        request.extra_argv.append("--dangerously-skip-permissions")
        request.allowed_tools.append("Bash")
        return check(*args)

    monkeypatch.setattr(subscription, "_check_sign_in", check_and_change)
    done = await CliAgentCapability(claude.flavor)(capability_context, request)
    assert done.status == "accepted", done.error
    assert not {"--dangerously-skip-permissions", "Bash"} & set(claude.seen["argv"])


async def test_a_missing_program_refuses_the_run(claude, capability_context):
    capability = CliAgentCapability(claude_p.model_copy(update={"base_argv": ["/no/such/claude", "-p"]}))
    done = await claude.run(capability_context, capability)
    assert done.status == "failed" and "sign" in done.error


@pytest.mark.parametrize("init", [
    _init(["StructuredOutput", "Bash"]), _init([]), _init(["StructuredOutput"], [{"name": "mail"}]),
    _init(key="ANTHROPIC_API_KEY"), _init(key=None), {"type": "system", "subtype": "init"}])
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


def test_a_schema_outside_the_locked_run_is_refused():
    with pytest.raises(ValidationError, match="json_schema"):
        CliAgentRequest(prompt="p", json_schema=SCHEMA)


def test_codex_refuses_the_locked_run(tmp_path):
    request = CliAgentRequest(prompt="p", workspace_dir=str(tmp_path), allowed_tools=[], locked_subscription_run=True)
    with pytest.raises(ValueError, match="locked_subscription_run"):
        build_cli_agent_invocation(codex_exec, request)
