"""What a consumer such as the Property Deals analyzer gets from the engine around locked claude_p steps.

Four questions side by side, each with its own model and time limit; one repair try that names the
reasons; and after one question fails, a continuation that asks only that question again.
"""

from __future__ import annotations

import asyncio
from collections import Counter
from datetime import datetime, timezone
import json

from pydantic import BaseModel
import pytest

from ai_workflow_engine import (
    BranchDecision,
    CapabilityResult,
    CapabilitySpec,
    DurableWaitPolicy,
    FileWaitCoordinator,
    JsonlCheckpointStore,
    Retry,
    WaitEvent,
    WorkflowBuilder,
    WorkflowEngineBuilder,
)
from ai_workflow_engine.models import CriticismEnvelope
from ai_workflow_tools.cli_agents import CliAgentCapability, CliAgentRequest, claude_p, subscription

pytestmark = pytest.mark.unit

PICKS = [{"pick": n, "model": "opus" if n else "sonnet", "timeout_s": 60 + n} for n in range(6)]


class Reply(BaseModel):
    status: str
    data: dict = {}


class _Claude:
    """Answers from memory in place of the process, and counts what was asked."""

    def __init__(self) -> None:
        self.asked: Counter = Counter()
        self.requests: list = []
        self.running = self.most = 0
        self.broken: set[int] = set()
        self.wrong_once: set[int] = set()
        self.always_wrong: set[int] = set()

    async def __call__(self, context, request):
        pick = json.loads(request.stdin_data.splitlines()[0])["pick"]
        self.asked[pick] += 1
        self.requests.append(request)
        self.running += 1
        self.most = max(self.most, self.running)
        try:
            await asyncio.sleep(0.05)
            if pick in self.broken:
                raise RuntimeError("the process could not start")
        finally:
            self.running -= 1
        amount = -1 if pick in self.wrong_once | self.always_wrong else pick * 10
        self.wrong_once.discard(pick)
        events = [
            {"type": "system", "subtype": "init", "tools": ["WebSearch", "StructuredOutput"], "mcp_servers": [],
             "apiKeySource": "none"},
            {"type": "assistant", "message": {"content": [
                {"type": "tool_use", "id": "t1", "name": "WebSearch", "input": {"query": "price"}}]}},
            {"type": "user", "message": {"content": [
                {"type": "tool_result", "tool_use_id": "t1", "content": f"price {pick * 10}"}]}},
            {"type": "rate_limit_event", "rate_limit_info": {"isUsingOverage": False}},
            {"type": "result", "subtype": "success", "is_error": False, "structured_output": {"amount": amount},
             "usage": {"input_tokens": 1, "output_tokens": 1}}]
        return CapabilityResult(status="accepted", output={
            "returncode": 0, "stderr": "", "stdout": "\n".join(json.dumps(event) for event in events)})


def _engine(folder, claude: _Claude):
    def now():
        return datetime.now(timezone.utc)

    runner = CliAgentCapability(claude_p, name="claude", external_runner=claude)

    async def ask(context, pick):
        prompt = json.dumps({"pick": pick["pick"]})
        criticism = context.metadata.get("criticism")
        if criticism:
            prompt += f"\nYour previous answer was rejected: {criticism}"
        done = await runner(context, CliAgentRequest(
            prompt=prompt, model=pick["model"], timeout_s=pick["timeout_s"], allowed_tools=["WebSearch"],
            json_schema={"type": "object"}, locked_subscription_run=True))
        found = [use.output for use in done.output.tool_uses]
        return CapabilityResult(status=done.status, output={**done.output.parsed, "found": found}, error=done.error)

    async def check(context, answer):
        if any(f"price {answer['amount']}" in text for text in answer["found"]):
            return CapabilityResult(status="accepted", output=answer)
        reason = "the amount is not in the search results"
        return CapabilityResult(status="rejected", error=reason, metadata={
            "criticism": CriticismEnvelope(observed=reason, expected="an amount from the search results")})

    async def approved(context, answer):
        return {**answer, "checked": True}

    async def accept(context, row):
        return "accept" if row["result"]["status"] == "accepted" else "interrupt"

    async def offers(context, payload):
        return {"picks": PICKS}

    async def route(context, rows):
        # A refused answer can still be in the list, so counting the rows is not enough.
        ready = len(rows) == len(PICKS) and all(row.get("checked") for row in rows)
        return BranchDecision(label="ready" if ready else "pending")

    async def pause(context, payload):
        return Reply(status="answered" if context.metadata.get("resume_event") else "pending")

    async def again(context, payload):
        return BranchDecision(label="continue")

    async def report(context, rows):
        return rows

    coordinator = FileWaitCoordinator(folder, clock=now)
    builder = (WorkflowEngineBuilder().with_wait_coordinator(coordinator, clock=now)
               .with_checkpoint_store(coordinator.checkpoint_store(JsonlCheckpointStore(folder / "progress.jsonl"))))
    for name, handler in {"ask": ask, "check": check, "approved": approved, "accept": accept, "offers": offers, "route": route,
                          "pause": pause, "again": again, "report": report}.items():
        builder.register_capability_spec(
            CapabilitySpec(name=name, kind="agent" if name == "ask" else "deterministic"), handler)
    builder.register_workflow(
        WorkflowBuilder("verdict").step("ask").evaluate("check", on_reject=Retry(1)).step("approved").build())
    flow = (WorkflowBuilder("analyze").step("offers")
            .fanout("verdicts", capability="verdict", item_gate="accept", items_key="offers.picks", max_parallel=4)
            .branch("route", {"ready": "report", "pending": "pause"}, decider="route")
            .wait("pause", wait_policy=DurableWaitPolicy(timeout_s=600), timeout_to="report")
            .branch("again", {"continue": "verdicts"}, decider="again", bounds={"continue": 3})
            .step("report", input_key="verdicts"))
    engine = builder.register_workflow(flow.build()).build()
    engine.register_workflow_capability("verdict", "verdict")
    return engine


@pytest.fixture
def claude(monkeypatch):
    for name in subscription.REFUSED_ENVIRONMENT:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(subscription, "_check_sign_in", lambda *_: None)
    return _Claude()


async def test_four_at_once_each_with_its_own_model_and_time_limit(tmp_path, claude):
    result = await _engine(tmp_path, claude).run("analyze", {})
    assert result.status == "completed", result
    assert [row["amount"] for row in result.read_output()] == [0, 10, 20, 30, 40, 50]
    assert claude.most == 4
    assert {(r.command[r.command.index("--model") + 1], round(r.timeout_s)) for r in claude.requests} == {
        (pick["model"], pick["timeout_s"]) for pick in PICKS}


async def test_a_rejected_answer_is_asked_once_more_with_the_reasons(tmp_path, claude):
    claude.wrong_once = {2}
    result = await _engine(tmp_path, claude).run("analyze", {})
    assert result.status == "completed", result
    assert claude.asked == Counter({0: 1, 1: 1, 2: 2, 3: 1, 4: 1, 5: 1})
    repairs = [r.stdin_data for r in claude.requests if "rejected" in r.stdin_data]
    assert len(repairs) == 1 and "the amount is not in the search results" in repairs[0]


async def test_an_answer_that_stays_wrong_is_asked_twice_and_not_accepted(tmp_path, claude):
    claude.always_wrong = {2}
    result = await _engine(tmp_path, claude).run("analyze", {})
    assert result.status == "requires_user_input", result
    assert claude.asked[2] == 2


async def test_after_a_failure_only_the_unfinished_questions_are_asked_again(tmp_path, claude):
    claude.broken = {1}
    first = await _engine(tmp_path, claude).run("analyze", {})
    assert first.status == "requires_user_input", first
    assert claude.running == 0
    before = Counter(claude.asked)
    assert before[1] == 1 and set(before) >= {0, 1, 2, 3} and max(before.values()) == 1

    claude.broken = set()
    done = await _engine(tmp_path, claude).deliver_wait_event(
        first.wait_handle, WaitEvent(kind="signal", event_id="retry", payload={"go": True}))
    assert done.run_result.status == "completed", done
    assert [row["amount"] for row in done.run_result.read_output()] == [0, 10, 20, 30, 40, 50]
    assert claude.asked == Counter({0: 1, 1: 2, 2: 1, 3: 1, 4: 1, 5: 1})


async def test_a_second_run_is_a_new_run_and_asks_everything_again(tmp_path, claude):
    """Only a continuation of the paused run reuses answers; ``run()`` never does."""
    claude.broken = {1}
    await _engine(tmp_path, claude).run("analyze", {})
    claude.broken = set()
    again = await _engine(tmp_path, claude).run("analyze", {})
    assert again.status == "completed", again
    assert claude.asked[0] == claude.asked[2] == 2
