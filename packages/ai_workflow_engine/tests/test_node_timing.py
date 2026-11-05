"""Declared-node wall timing and progress attribution through the public engine."""

from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace

import pytest

from ai_workflow_engine import (
    InMemoryTraceSink,
    JsonlCheckpointStore,
    LocalWaitPolicy,
    ObservationConfig,
    ObservationReader,
    WorkflowBuilder,
    WorkflowEngineBuilder,
)

pytestmark = pytest.mark.unit


async def test_bounded_summary_keeps_one_timing_row_per_node_and_late_decision(tmp_path):
    from ai_workflow_engine import WorkflowTraceEvent, WorkflowUsageEvent, format_trace_events
    from ai_workflow_engine.usage_events import record_usage_event

    async def work(_context, payload):
        record_usage_event(WorkflowUsageEvent(node="work", operation="tool", total_tokens=1))
        return payload

    builder = WorkflowBuilder("summary-timing")
    for index in range(20):
        builder.step(f"n{index:02}", capability="work")
    engine = (WorkflowEngineBuilder()
              .with_checkpoint_store(JsonlCheckpointStore(tmp_path / "summary.jsonl"))
              .register_capability("work", work, kind="deterministic")
              .register_workflow(builder.build()).build())
    result = await engine.run("summary-timing", {})
    assert result.status == "completed" and len(result.usage.events) == 20
    # Isolate the added measurement overhead; existing domain rows have their own
    # unchanged budget. The real pilot separately covers their full composition.
    events = [event for event in result.trace if (event.phase or "").startswith(
        ("node:execution:", "node:progress:"))]
    assert len([event for event in events if event.phase == "node:progress:end"
                and event.metadata["usage_only"]]) == 20
    events.append(WorkflowTraceEvent(node="collect", decision="artifacts_salvaged"))
    before = [event.model_dump_json() for event in events]

    summary = format_trace_events(events, usage=result.usage)

    assert summary.count("→ node:execution:end") == 20
    assert len(summary.splitlines()) == 23  # title, 20 node rows, late decision, usage footer
    assert "node:progress:" not in summary and "node:execution:start" not in summary
    assert "artifacts_salvaged" in summary and "20 tool calls" in summary
    assert "trace truncated" not in summary
    assert "span_id" not in summary and "elapsed_ns" not in summary
    assert [event.model_dump_json() for event in events] == before
    assert all(event.metadata.get("span_id") for event in events[:-1])


async def test_declared_node_span_encloses_native_progress_and_node_result(tmp_path):
    async def echo(_context, payload):
        return {"accepted": payload["value"]}

    engine = (
        WorkflowEngineBuilder()
        .with_checkpoint_store(JsonlCheckpointStore(tmp_path / "progress.jsonl"))
        .register_capability("different-capability", echo, kind="deterministic")
        .register_workflow(
            WorkflowBuilder("timed-public")
            .step("declared-node", capability="different-capability")
            .build()
        )
        .build()
    )

    result = await engine.run("timed-public", {"value": "PRIVATE_INPUT"})

    assert result.status == "completed"
    assert result.read_output() == {"accepted": "PRIVATE_INPUT"}
    starts = [event for event in result.trace if event.phase == "node:execution:start"]
    ends = [event for event in result.trace if event.phase == "node:execution:end"]
    assert len(starts) == len(ends) == 1, "declared node needs a complete execution span"
    start, end = starts[0], ends[0]
    assert start.node == end.node == "declared-node"
    assert start.metadata["node_execution_id"] == end.metadata["node_execution_id"]
    assert end.metadata["elapsed_ns"] >= 0
    assert end.elapsed_ms == end.metadata["elapsed_ns"] // 1_000_000
    assert end.metadata["outcome"] == "accepted"
    progress = [event for event in result.trace if event.phase == "node:progress:end"]
    assert progress and progress[-1].metadata["position"] == "after"
    assert all(event.metadata["node_execution_id"] == start.metadata["node_execution_id"] for event in progress)
    assert end.metadata["elapsed_ns"] >= sum(event.metadata["elapsed_ns"] for event in progress)
    assert result.trace.index(start) < result.trace.index(progress[0])
    assert result.trace.index(progress[-1]) < result.trace.index(end)
    node_result = next(event for event in result.trace if event.phase == "node:result")
    assert result.trace.index(node_result) < result.trace.index(progress[-1])
    assert node_result.node_status == "accepted"
    tool = [event for event in result.trace if event.phase in {"tool:request", "tool:result"}]
    assert len(tool) == 2 and all(event.node == "different-capability" for event in tool)
    assert {event.metadata["node_execution_id"] for event in tool} == {start.metadata["node_execution_id"]}
    assert tool[0].metadata["capability_call_id"] == tool[1].metadata["capability_call_id"]
    assert "PRIVATE_INPUT" not in "".join(event.model_dump_json() for event in result.trace)


async def test_parallel_same_capability_calls_have_distinct_pairs_and_one_parent_node():
    entered = []
    both_entered = asyncio.Event()

    async def work(_context, payload):
        entered.append(payload)
        if len(entered) == 2:
            both_entered.set()
        await both_entered.wait()
        return payload

    engine = (
        WorkflowEngineBuilder()
        .register_capability("same-capability", work, kind="deterministic")
        .register_workflow(
            WorkflowBuilder("parallel-timing")
            .fanout("declared-fanout", capability="same-capability", items_key="__input__.items", max_parallel=2)
            .build()
        )
        .build()
    )
    result = await asyncio.wait_for(engine.run("parallel-timing", {"items": ["a", "b"]}), timeout=3)

    assert result.status == "completed" and result.read_output() == ["a", "b"]
    tools = [event for event in result.trace if event.phase in {"tool:request", "tool:result"}]
    assert len(tools) == 4
    calls = {}
    for event in tools:
        calls.setdefault(event.metadata["capability_call_id"], []).append(event)
    assert len(calls) == 2
    assert all([event.phase for event in pair] == ["tool:request", "tool:result"] for pair in calls.values())
    assert len({event.metadata["node_execution_id"] for event in tools}) == 1
    assert {event.metadata["workflow_node_id"] for event in tools} == {"declared-fanout"}


async def test_parallel_nested_workflows_keep_parent_and_child_call_correlations_separate():
    async def identity(_context, payload):
        await asyncio.sleep(0)
        return payload

    child = WorkflowBuilder("timed-child").step("child-node", capability="identity").build()
    parent = (
        WorkflowBuilder("timed-parent")
        .fanout("parent-node", capability="child-call", items_key="__input__.items", max_parallel=2)
        .build()
    )
    engine = (
        WorkflowEngineBuilder()
        .register_capability("identity", identity, kind="deterministic")
        .register_workflow(child)
        .register_workflow(parent)
        .build()
    )
    engine.register_workflow_capability("child-call", "timed-child")
    result = await engine.run("timed-parent", {"items": [1, 2]})

    assert result.status == "completed" and result.read_output() == [1, 2]
    starts = [event for event in result.trace if event.phase == "node:execution:start"]
    root = [event for event in starts if event.node == "parent-node"]
    children = [event for event in starts if event.node == "child-node"]
    assert len(root) == 1 and len(children) == 2
    root_id = root[0].metadata["node_execution_id"]
    assert len({event.metadata["node_execution_id"] for event in children}) == 2
    assert {event.metadata["parent_node_execution_id"] for event in children} == {root_id}
    assert {event.metadata["declared_workflow_id"] for event in children} == {"timed-child"}
    outer = [event for event in result.trace if event.node == "child-call" and event.phase == "tool:request"]
    inner = [event for event in result.trace if event.node == "identity" and event.phase == "tool:request"]
    assert len(outer) == len(inner) == 2
    assert {event.metadata["parent_capability_call_id"] for event in inner} == {
        event.metadata["capability_call_id"] for event in outer
    }
    parent_result = next(event for event in result.trace if event.node == "parent-node" and event.phase == "node:result")
    assert parent_result.metadata["node_execution_id"] == root_id


async def test_cancellation_keeps_a_terminal_span_and_resets_the_next_run_scope():
    entered = asyncio.Event()
    trace = InMemoryTraceSink()

    async def work(_context, payload):
        if payload["block"]:
            entered.set()
            await asyncio.Event().wait()
        return {"ok": True}

    engine = (
        WorkflowEngineBuilder()
        .with_trace_sink(trace)
        .register_capability("work", work, kind="deterministic")
        .register_workflow(WorkflowBuilder("cancel-timing").step("node", capability="work").build())
        .build()
    )
    task = asyncio.create_task(engine.run("cancel-timing", {"block": True}))
    await asyncio.wait_for(entered.wait(), timeout=3)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    ends = [event for event in trace.events if event.phase == "node:execution:end"]
    assert len(ends) == 1 and ends[0].metadata["outcome"] == "cancelled"
    assert ends[0].metadata["elapsed_ns"] >= 0

    result = await engine.run("cancel-timing", {"block": False})
    assert result.status == "completed"
    start = next(event for event in result.trace if event.phase == "node:execution:start")
    assert start.metadata["node_execution_id"] != ends[0].metadata["node_execution_id"]
    assert "parent_node_execution_id" not in start.metadata


async def test_resumption_marks_reused_nodes_skipped_without_duplicate_fastforward_events():
    from pydantic import BaseModel

    class Answer(BaseModel):
        status: str
        value: str = ""

    seen = []
    trace = InMemoryTraceSink()

    async def before(_context, payload):
        seen.append("before")
        return payload

    async def ask(context, _payload):
        event = context.metadata.get("resume_event")
        return Answer(status="pending" if event is None else "answered", value=str(event or ""))

    async def finish(_context, payload):
        return {"answer": payload.value}

    engine = (
        WorkflowEngineBuilder()
        .with_trace_sink(trace)
        .register_capability("before", before, kind="deterministic")
        .register_capability("ask", ask, kind="deterministic")
        .register_capability("finish", finish, kind="deterministic", input_model=Answer)
        .register_workflow(
            WorkflowBuilder("resume-timing")
            .step("before")
            .human("gate", capability="ask", wait_policy=LocalWaitPolicy())
            .step("finish")
            .build()
        )
        .build()
    )
    first = await engine.run("resume-timing", {})
    assert first.status == "requires_user_input"
    boundary = len(trace.events)
    resumed = await engine.resume(first.snapshot, "yes")
    assert resumed.status == "completed" and resumed.read_output() == {"answer": "yes"}
    assert seen == ["before"]
    current = trace.events[boundary:]
    reused = [event for event in current if event.node == "before"]
    assert len(reused) == 1 and reused[0].decision == "machine:fastforward"
    assert reused[0].metadata["timing_outcome"] == "skipped"
    assert reused[0].elapsed_ms is None and "elapsed_ns" not in reused[0].metadata
    first_gate = next(event for event in first.trace if event.node == "gate" and event.phase == "node:execution:end")
    new_gate = next(event for event in current if event.node == "gate" and event.phase == "node:execution:end")
    assert first_gate.metadata["outcome"] == "requires_user_input"
    assert first_gate.metadata["node_execution_id"] != new_gate.metadata["node_execution_id"]


async def test_real_file_bundle_retains_exact_timing_and_correlation_fields(tmp_path):
    async def echo(_context, payload):
        return payload

    bundles = tmp_path / "observations"
    engine = (
        WorkflowEngineBuilder()
        .with_observation(ObservationConfig(enabled=True, bundle_dir=str(bundles), capture="off"))
        .with_checkpoint_store(JsonlCheckpointStore(tmp_path / "progress.jsonl"))
        .register_capability("echo", echo, kind="deterministic")
        .register_workflow(WorkflowBuilder("bundle-timing").step("node", capability="echo").build())
        .build()
    )
    result = await engine.run("bundle-timing", {"value": "PRIVATE_BODY"})
    assert result.status == "completed" and result.read_output() == {"value": "PRIVATE_BODY"}
    segments = list(bundles.glob("*/segments/*/meta.json"))
    assert len(segments) == 1
    stored = {event.event_id: event for event in ObservationReader(segments[0].parent).iter_trace_events()}
    timed = [event for event in result.trace if (event.phase or "").startswith(("node:execution:", "node:progress:"))]
    assert timed
    for event in timed:
        assert stored[event.event_id].metadata == event.metadata
        assert stored[event.event_id].elapsed_ms == event.elapsed_ms
        assert stored[event.event_id].node_status is None
    assert "PRIVATE_BODY" not in "".join(event.model_dump_json() for event in stored.values())


async def test_submillisecond_node_duration_keeps_nanoseconds_and_encloses_both_progress_calls(monkeypatch):
    from ai_workflow_engine.engine import CapabilityRegistry, CapabilityRuntime
    from ai_workflow_engine.node_replay import NodeReplayRuntime
    from ai_workflow_engine.workflow import WorkflowNode

    ticks = [0]
    monkeypatch.setattr(time, "monotonic_ns", lambda: ticks[0])
    runtime = CapabilityRuntime(CapabilityRegistry())
    positions = []

    def progress(_definition, _node, _state, *, position="after"):
        positions.append(position)
        ticks[0] += 200_000 if position == "before" else 300_000

    async def work(_state):
        ticks[0] += 100_000
        return {"node_status": {"node": "accepted"}}

    wrapped = NodeReplayRuntime(runtime, progress_recorder=progress).wrap(
        WorkflowNode(id="node", kind="step", capability="unused"),
        work,
        definition=SimpleNamespace(workflow_id="precise"),
    )
    update = await wrapped({"pending_invocations": {}})
    assert update["node_status"] == {"node": "accepted"}
    assert positions == ["before", "after"]
    terminal = next(event for event in runtime.trace_sink.events if event.phase == "node:execution:end")
    assert terminal.metadata["elapsed_ns"] == 600_000
    assert terminal.elapsed_ms == 0


@pytest.mark.parametrize("cancelled", [False, True])
async def test_secondary_terminal_trace_failure_never_masks_original_error_or_cancellation(cancelled):
    from ai_workflow_engine.engine import CapabilityRegistry, CapabilityRuntime
    from ai_workflow_engine.node_replay import NodeReplayRuntime
    from ai_workflow_engine.workflow import WorkflowNode

    class BrokenTerminalSink(InMemoryTraceSink):
        def record(self, event):
            super().record(event)
            if event.phase == "node:execution:end":
                raise RuntimeError("secondary trace failure")

    sink = BrokenTerminalSink()
    runtime = CapabilityRuntime(CapabilityRegistry(), sink)
    original = asyncio.CancelledError("PRIVATE_CANCEL") if cancelled else LookupError("PRIVATE_ERROR")

    async def fail(_state):
        raise original

    wrapped = NodeReplayRuntime(runtime).wrap(
        WorkflowNode(id="node", kind="step", capability="unused"),
        fail,
        definition=SimpleNamespace(workflow_id="error"),
    )
    with pytest.raises(type(original)) as caught:
        await wrapped({})
    assert caught.value is original
    terminal = next(event for event in sink.events if event.phase == "node:execution:end")
    assert terminal.metadata["outcome"] == ("cancelled" if cancelled else "failed")
    assert terminal.error is None and terminal.node_status is None
    assert "PRIVATE_" not in terminal.model_dump_json()


async def test_real_progress_write_failure_is_timed_without_executing_handler(tmp_path):
    class BrokenStore(JsonlCheckpointStore):
        def save(self, _checkpoint):
            raise OSError("original persistence failure")

    called = []
    trace = InMemoryTraceSink()

    async def work(_context, payload):
        called.append(payload)
        return payload

    engine = (
        WorkflowEngineBuilder()
        .with_trace_sink(trace)
        .with_checkpoint_store(BrokenStore(tmp_path / "broken.jsonl"))
        .register_capability("work", work, kind="deterministic")
        .register_workflow(WorkflowBuilder("failed-persistence").step("node", capability="work").build())
        .build()
    )
    with pytest.raises(OSError, match="original persistence failure"):
        await engine.run("failed-persistence", {})
    assert called == []
    progress = [event for event in trace.events if event.phase == "node:progress:end"]
    assert len(progress) == 1 and progress[0].metadata["outcome"] == "failed"
    assert progress[0].metadata["elapsed_ns"] >= 0
    terminal = next(event for event in trace.events if event.phase == "node:execution:end")
    assert terminal.metadata["outcome"] == "failed"


@pytest.mark.parametrize("status", ["accepted", "requires_user_input"])
async def test_committed_after_cursor_reports_skip_without_executing_or_timing_work(status):
    from ai_workflow_engine.engine import CapabilityRegistry, CapabilityRuntime
    from ai_workflow_engine.node_replay import NodeReplayRuntime
    from ai_workflow_engine.workflow import WorkflowNode

    runtime = CapabilityRuntime(CapabilityRegistry())

    async def never(_state):
        pytest.fail("committed node was executed")

    wrapped = NodeReplayRuntime(runtime).wrap(
        WorkflowNode(id="node", kind="step", capability="unused"), never,
        definition=SimpleNamespace(workflow_id="committed"),
    )
    update = await wrapped({
        "resume_suspended_node": "node", "resume_cursor_position": "after",
        "node_status": {"node": status},
    })
    assert update == {"machine_replay_done": True, **({"status": status} if status == "requires_user_input" else {})}
    events = runtime.trace_sink.events
    assert len(events) == 1 and events[0].phase == "node:execution:skip"
    assert events[0].metadata["timing_outcome"] == "skipped"
    assert events[0].elapsed_ms is None and "elapsed_ns" not in events[0].metadata


async def test_internal_retries_have_one_node_span_and_distinct_capability_pairs():
    from ai_workflow_engine import CapabilityResult, Retry

    calls = []

    async def work(_context, _payload):
        calls.append(len(calls) + 1)
        return CapabilityResult(status="failed", error="retry fixture") if len(calls) == 1 else {"ok": True}

    engine = (
        WorkflowEngineBuilder()
        .register_capability("work", work, kind="deterministic")
        .register_workflow(WorkflowBuilder("retry-timing").step("node", capability="work", retry=Retry(2)).build())
        .build()
    )
    result = await engine.run("retry-timing", {})
    assert result.status == "completed" and result.read_output() == {"ok": True}
    starts = [event for event in result.trace if event.phase == "node:execution:start"]
    assert len(starts) == 1
    tools = [event for event in result.trace if event.phase in {"tool:request", "tool:result"}]
    assert [event.attempt for event in tools] == [1, 1, 2, 2]
    assert len({event.metadata["capability_call_id"] for event in tools}) == 2
    assert {event.metadata["node_execution_id"] for event in tools} == {starts[0].metadata["node_execution_id"]}


async def test_submillisecond_usage_and_snapshot_writes_are_timed_at_real_journal_owner(tmp_path, monkeypatch):
    from ai_workflow_engine import CapabilitySpec, WorkflowUsageEvent
    from ai_workflow_engine.engine.checkpoints import CompiledProgressJournal
    from ai_workflow_engine.usage_events import record_usage_event

    ticks = [0]
    monkeypatch.setattr(time, "monotonic_ns", lambda: ticks[0])
    record = CompiledProgressJournal.record
    record_usage = CompiledProgressJournal.record_usage

    def snapshot_write(self, *args, **kwargs):
        ticks[0] += 50_000
        return record(self, *args, **kwargs)

    def usage_write(self, *args, **kwargs):
        ticks[0] += 25_000
        return record_usage(self, *args, **kwargs)

    monkeypatch.setattr(CompiledProgressJournal, "record", snapshot_write)
    monkeypatch.setattr(CompiledProgressJournal, "record_usage", usage_write)

    async def work(_context, payload):
        record_usage_event(WorkflowUsageEvent(
            node="work", provider="deterministic-fixture", model="fixture", operation="chat", estimated_usd=0.01,
        ))
        ticks[0] += 100_000
        return payload

    engine = (
        WorkflowEngineBuilder()
        .with_checkpoint_store(JsonlCheckpointStore(tmp_path / "usage-progress.jsonl"))
        .register_capability_spec(CapabilitySpec(name="work", kind="external", metered=True), work)
        .register_workflow(WorkflowBuilder("usage-timing").step("node", capability="work").build())
        .build()
    )
    result = await engine.run("usage-timing", {"value": 1})
    assert result.status == "completed", result.error
    assert len(result.usage.events) == 1
    ends = [event for event in result.trace if event.phase == "node:progress:end"]
    usage = [event for event in ends if event.metadata["usage_only"]]
    assert len(usage) == 1 and usage[0].metadata["elapsed_ns"] == 25_000
    assert all(event.elapsed_ms == 0 and event.metadata["elapsed_ns"] > 0 for event in ends)
    assert len({event.metadata["span_id"] for event in ends}) == len(ends)
    assert usage[0].metadata["capability_call_id"]


@pytest.mark.parametrize(
    "execution_ns,progress_ns,expected_ms",
    [([20_000_000], 5_000_000, 20), ([600_000, 600_000], 100_000, 1), ([], 5_000_000, 10)],
)
def test_viewer_uses_whole_node_intervals_without_adding_nested_measurements(execution_ns, progress_ns, expected_ms):
    from ai_workflow_engine import WorkflowTraceEvent
    from ai_workflow_viewer import build_observation_graph

    definition = WorkflowBuilder("projection-timing").step("node").build()
    events = [WorkflowTraceEvent(node="node", phase="tool:result", decision="accepted", elapsed_ms=10)]
    events.append(WorkflowTraceEvent(node="node", phase="node:result", node_status="accepted"))
    events.append(WorkflowTraceEvent(
        node="node", phase="node:progress:end", elapsed_ms=progress_ns // 1_000_000,
        metadata={"elapsed_ns": progress_ns, "declared_workflow_id": definition.workflow_id},
    ))
    for index, ns in enumerate(execution_ns):
        events.append(WorkflowTraceEvent(
            node="node", phase="node:execution:start",
            metadata={"declared_workflow_id": definition.workflow_id, "span_id": str(index)},
        ))
        events.append(WorkflowTraceEvent(
            node="node", phase="node:execution:end", elapsed_ms=ns // 1_000_000,
            metadata={"elapsed_ns": ns, "declared_workflow_id": definition.workflow_id, "span_id": str(index)},
        ))
    graph = build_observation_graph(definition, events)
    assert graph.nodes["node"].elapsed_ms == expected_ms
    assert graph.nodes["node"].status == "completed"
    assert len(graph.timeline) == len(events)


def test_same_id_child_timing_cannot_override_declared_parent_duration():
    from ai_workflow_engine import WorkflowTraceEvent
    from ai_workflow_viewer import build_observation_graph

    definition = WorkflowBuilder("parent-timing").step("shared-id").build()
    events = [
        WorkflowTraceEvent(node="shared-id", phase="node:result", node_status="accepted"),
        WorkflowTraceEvent(node="shared-id", phase="node:execution:start",
                           metadata={"declared_workflow_id": "parent-timing", "span_id": "parent"}),
        WorkflowTraceEvent(node="shared-id", phase="node:execution:end", elapsed_ms=20,
                           metadata={"elapsed_ns": 20_000_000, "declared_workflow_id": "parent-timing", "span_id": "parent"}),
        WorkflowTraceEvent(node="shared-id", phase="node:execution:start",
                           metadata={"declared_workflow_id": "child-timing", "span_id": "child"}),
        WorkflowTraceEvent(node="shared-id", phase="node:execution:end", elapsed_ms=100,
                           metadata={"elapsed_ns": 100_000_000, "declared_workflow_id": "child-timing", "span_id": "child"}),
    ]
    graph = build_observation_graph(definition, events)
    assert graph.nodes["shared-id"].elapsed_ms == 20
    assert graph.nodes["shared-id"].status == "completed"


def test_trace_without_node_measurements_keeps_existing_viewer_duration():
    from ai_workflow_engine import WorkflowTraceEvent
    from ai_workflow_viewer import build_observation_graph

    definition = WorkflowBuilder("existing-timing").step("node").build()
    events = [WorkflowTraceEvent(node="node", phase="tool:result", elapsed_ms=7),
              WorkflowTraceEvent(node="node", phase="node:result", node_status="accepted")]
    graph = build_observation_graph(definition, events)
    assert graph.nodes["node"].elapsed_ms == 7 and graph.nodes["node"].status == "completed"


@pytest.mark.parametrize("outcome", ["failed", "cancelled", "requires_user_input"])
def test_closed_unsuccessful_intervals_still_contribute_their_full_wall_time(outcome):
    from ai_workflow_engine import WorkflowTraceEvent
    from ai_workflow_viewer import build_observation_graph

    definition = WorkflowBuilder("unsuccessful-timing").step("node").build()
    identity = {"declared_workflow_id": definition.workflow_id, "span_id": "visit-1"}
    events = [
        WorkflowTraceEvent(node="node", phase="tool:result", elapsed_ms=7),
        WorkflowTraceEvent(node="node", phase="node:execution:start", metadata=identity),
        WorkflowTraceEvent(node="node", phase="node:execution:end", elapsed_ms=20,
                           metadata={**identity, "elapsed_ns": 20_000_000, "outcome": outcome}),
    ]
    graph = build_observation_graph(definition, events)
    assert graph.nodes["node"].elapsed_ms == 20
    assert graph.nodes["node"].outcome_accepted == 0


@pytest.mark.parametrize("unmatched_phase", ["node:execution:start", "node:execution:end"])
def test_unmatched_span_facts_do_not_claim_a_complete_node_duration(unmatched_phase):
    from ai_workflow_engine import WorkflowTraceEvent
    from ai_workflow_viewer import build_observation_graph

    definition = WorkflowBuilder("incomplete-timing").step("node").build()
    events = [
        WorkflowTraceEvent(node="node", phase="tool:result", elapsed_ms=7),
        WorkflowTraceEvent(node="node", phase=unmatched_phase, elapsed_ms=20 if unmatched_phase.endswith("end") else None,
                           metadata={"declared_workflow_id": definition.workflow_id, "span_id": "open", "elapsed_ns": 20_000_000}),
    ]
    graph = build_observation_graph(definition, events)
    assert graph.nodes["node"].elapsed_ms == 7
    assert len(graph.timeline) == 2
