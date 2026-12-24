"""Worker-integrated scheduling tests for the reusable workflow executor."""

import asyncio
import threading
from types import SimpleNamespace

import pytest
from pydantic import BaseModel

from ai_workflow_engine import StructuredLLMNode, WorkflowBuilder, WorkflowEngineBuilder
from ai_workflow_engine.models import SchedulingPolicy

pytestmark = pytest.mark.unit


class ThreadedAnswer(BaseModel):
    value: str


def _two_flow_engine(lane: SchedulingPolicy, long_worker, quick_worker):
    return (
        WorkflowEngineBuilder()
        .register_capability("long_worker", long_worker, kind="llm")
        .register_capability("quick_worker", quick_worker, kind="llm")
        .register_workflow(
            WorkflowBuilder("flowA").step("slow", capability="long_worker", scheduling=lane).build()
        )
        .register_workflow(
            WorkflowBuilder("flowB").step("fast", capability="quick_worker", scheduling=lane).build()
        )
        .build()
    )


class BlockingLangChainStyleLLM:
    def __init__(self):
        self.started = threading.Event()
        self.release = threading.Event()
        self.finished = threading.Event()

    def invoke(self, messages):
        self.started.set()
        self.release.wait(timeout=2)
        self.finished.set()
        return SimpleNamespace(
            content='{"value": "A-done"}',
            usage_metadata={"input_tokens": 1, "output_tokens": 1, "total_tokens": 2},
            response_metadata={"model_name": "blocking-test-model"},
        )


async def test_drop_not_queue_backend_slot_held_until_worker_completes_blocks_concurrent_call():
    started = asyncio.Event()
    release = asyncio.Event()

    async def long_worker(ctx, p):
        started.set()
        await release.wait()
        return "A-done"

    async def quick_worker(ctx, p):
        return "B-done"

    lane = SchedulingPolicy(mode="drop_not_queue", backend_key="local_model", max_backend_concurrency=1)
    engine = _two_flow_engine(lane, long_worker, quick_worker)

    task_a = asyncio.create_task(engine.run("flowA", {}))
    await started.wait()  # A is inside the worker, holding the single backend slot.

    # Second backend call cannot start concurrently — it is dropped while the slot is locked.
    res_b = await engine.run("flowB", {})
    assert res_b.status == "failed"
    drop = next(e for e in res_b.trace if e.decision == "schedule:drop")
    assert drop.metadata["lane"] == "local_model"
    assert drop.metadata["reason"]

    # The slot is released only when the worker actually completes.
    release.set()
    res_a = await asyncio.wait_for(task_a, timeout=2)
    assert res_a.status == "completed"
    assert res_a.read_output() == "A-done"

    res_b2 = await engine.run("flowB", {})
    assert res_b2.status == "completed"
    assert res_b2.read_output() == "B-done"


async def test_single_flight_cancel_cancels_previous_waits_for_exit_then_promotes_latest():
    started = asyncio.Event()
    cancel_seen = asyncio.Event()
    allow_cancel_exit = asyncio.Event()
    quick_started = asyncio.Event()

    async def long_worker(ctx, p):
        started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancel_seen.set()
            await allow_cancel_exit.wait()
            raise

    async def quick_worker(ctx, p):
        quick_started.set()
        return "B-done"

    lane = SchedulingPolicy(mode="single_flight_cancel", backend_key="local_model", max_backend_concurrency=1)
    engine = _two_flow_engine(lane, long_worker, quick_worker)

    task_a = asyncio.create_task(engine.run("flowA", {}))
    await started.wait()

    task_b = asyncio.create_task(engine.run("flowB", {}))
    await cancel_seen.wait()
    await asyncio.sleep(0)
    assert not quick_started.is_set()

    allow_cancel_exit.set()
    res_a, res_b = await asyncio.wait_for(asyncio.gather(task_a, task_b), timeout=2)

    assert res_a.status == "failed"
    assert res_a.node("slow").status == "failed"
    assert "cancelled: superseded by" in (res_a.error or "")
    assert res_b.status == "completed"
    assert res_b.read_output() == "B-done"

    cancel_previous = next(e for e in res_b.trace if e.decision == "schedule:cancel_previous")
    promoted_run_id = cancel_previous.metadata["run_id"]
    previous_run_id = cancel_previous.metadata["previous_run_id"]
    assert promoted_run_id != previous_run_id
    shared_trace = engine.trace_sink.events
    assert any(
        e.decision == "schedule:cancel_request"
        and e.metadata["previous_run_id"] == previous_run_id
        and e.metadata["superseding_run_id"] == promoted_run_id
        for e in shared_trace
    )
    assert any(
        e.decision == "schedule:cancelled"
        and e.metadata["run_id"] == previous_run_id
        and e.metadata["superseded_by"] == promoted_run_id
        for e in shared_trace
    )
    assert any(
        e.decision == "schedule:promote" and e.metadata["run_id"] == promoted_run_id
        for e in res_b.trace
    )


async def test_single_flight_cancel_marks_suppressed_cancel_worker_failed_after_real_exit():
    started = asyncio.Event()
    cancel_seen = asyncio.Event()
    allow_cancel_exit = asyncio.Event()
    quick_started = asyncio.Event()

    async def stubborn_worker(ctx, p):
        started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancel_seen.set()
            await allow_cancel_exit.wait()
            return "A-ignored-cancel"

    async def quick_worker(ctx, p):
        quick_started.set()
        return "B-done"

    lane = SchedulingPolicy(mode="single_flight_cancel", backend_key="local_model", max_backend_concurrency=1)
    engine = _two_flow_engine(lane, stubborn_worker, quick_worker)

    task_a = asyncio.create_task(engine.run("flowA", {}))
    await started.wait()

    task_b = asyncio.create_task(engine.run("flowB", {}))
    await cancel_seen.wait()
    await asyncio.sleep(0)
    assert not quick_started.is_set()

    allow_cancel_exit.set()
    res_a, res_b = await asyncio.wait_for(asyncio.gather(task_a, task_b), timeout=2)

    assert res_a.status == "failed"
    assert res_a.read_output() is None
    assert "cancelled: superseded by" in (res_a.error or "")
    assert res_b.status == "completed"
    assert res_b.read_output() == "B-done"


async def test_cancel_previous_race_previous_exits_before_lookup_does_not_wedge_lane():
    """If the previous worker fully exits between submit() and the task-registry lookup
    (multi-loop/threaded-driver interleaving), the superseding run must NOT hard-fail while
    holding the promoted slot — that would wedge the lane forever. It proceeds instead."""

    started = asyncio.Event()
    release_a = asyncio.Event()

    async def long_worker(ctx, p):
        started.set()
        await release_a.wait()
        return "A-done"

    async def quick_worker(ctx, p):
        return "B-done"

    lane = SchedulingPolicy(mode="single_flight_cancel", backend_key="local_model", max_backend_concurrency=1)
    engine = _two_flow_engine(lane, long_worker, quick_worker)
    scheduler = engine.executor.scheduler
    real_submit = scheduler.submit

    def racing_submit(**kwargs):
        decision = real_submit(**kwargs)
        if decision.action == "cancel_previous":
            # Simulate the previous worker exiting inside the submit→lookup window:
            # registry entry gone, slot freed, the new run already promoted to active.
            engine.executor._node_scheduling.unregister_task(
                kwargs["key"], decision.previous_run_id
            )
            scheduler.complete(key=kwargs["key"], run_id=decision.previous_run_id)
        return decision

    scheduler.submit = racing_submit
    task_a = asyncio.create_task(engine.run("flowA", {}))
    await started.wait()

    res_b = await asyncio.wait_for(engine.run("flowB", {}), timeout=2)
    # Not a false "could not find active task" failure — the run proceeds on its promoted slot.
    assert res_b.status == "completed"
    assert res_b.read_output() == "B-done"
    assert any(e.decision == "schedule:cancel_skipped" for e in res_b.trace)

    release_a.set()
    res_a = await asyncio.wait_for(task_a, timeout=2)
    assert res_a.status == "completed"

    # The lane stays usable afterwards (no phantom active run wedging it).
    scheduler.submit = real_submit
    res_c = await asyncio.wait_for(engine.run("flowB", {}), timeout=2)
    assert res_c.status == "completed"


async def test_single_flight_cancel_waits_for_thread_backed_structured_node_exit():
    llm = BlockingLangChainStyleLLM()
    node = StructuredLLMNode(
        name="threaded_node",
        config=SimpleNamespace(WORKFLOW_DEFAULT_MODEL="blocking-test-model"),
        output_model=ThreadedAnswer,
        prompt_template="Answer about {topic}.",
        input_variables=["topic"],
        llm=llm,
    )
    quick_started = asyncio.Event()

    async def long_worker(ctx, p):
        result = await node.run({"topic": "slow"})
        return result.value

    async def quick_worker(ctx, p):
        quick_started.set()
        return "B-done"

    lane = SchedulingPolicy(mode="single_flight_cancel", backend_key="local_model", max_backend_concurrency=1)
    engine = _two_flow_engine(lane, long_worker, quick_worker)

    task_a = asyncio.create_task(engine.run("flowA", {}))
    assert await asyncio.to_thread(llm.started.wait, 2)

    task_b = asyncio.create_task(engine.run("flowB", {}))
    try:
        await asyncio.sleep(0.05)
        assert not quick_started.is_set()
        assert not llm.finished.is_set()

        llm.release.set()
        res_a, res_b = await asyncio.wait_for(asyncio.gather(task_a, task_b), timeout=2)
    finally:
        llm.release.set()

    assert llm.finished.is_set()
    assert res_a.status == "failed"
    assert "cancelled: superseded by" in (res_a.error or "")
    assert res_b.status == "completed"
    assert res_b.read_output() == "B-done"


async def test_executor_rejects_direct_run_from_second_live_event_loop():
    async def quick_worker(ctx, p):
        return p.get("value", "done")

    engine = _two_flow_engine(SchedulingPolicy(), quick_worker, quick_worker)
    first = await engine.run("flowB", {"value": "first"})
    assert first.status == "completed"

    def run_from_thread():
        try:
            return asyncio.run(engine.run("flowB", {"value": "second"}))
        except Exception as exc:
            return exc

    result = await asyncio.to_thread(run_from_thread)

    assert isinstance(result, RuntimeError)
    assert "bound to one event loop" in str(result)
    assert "asyncio.run_coroutine_threadsafe" in str(result)


async def test_run_coroutine_threadsafe_pattern_works_from_thread():
    async def quick_worker(ctx, p):
        return p["value"]

    engine = _two_flow_engine(SchedulingPolicy(), quick_worker, quick_worker)
    engine_loop = asyncio.get_running_loop()

    def run_from_thread():
        future = asyncio.run_coroutine_threadsafe(
            engine.run("flowB", {"value": "marshaled"}),
            engine_loop,
        )
        return future.result(timeout=2)

    result = await asyncio.to_thread(run_from_thread)

    assert result.status == "completed"
    assert result.read_output() == "marshaled"


def test_executor_rebinds_after_closed_loop_for_sequential_asyncio_run():
    async def quick_worker(ctx, p):
        return p["value"]

    engine = _two_flow_engine(SchedulingPolicy(), quick_worker, quick_worker)

    async def run_once(value):
        return await engine.run("flowB", {"value": value})

    first = asyncio.run(run_once("first-loop"))
    second = asyncio.run(run_once("second-loop"))

    assert first.status == "completed"
    assert first.read_output() == "first-loop"
    assert second.status == "completed"
    assert second.read_output() == "second-loop"


def _lane_engine(work, mode, **policy):
    lane = SchedulingPolicy(mode=mode, backend_key="gpu", **policy)
    return (
        WorkflowEngineBuilder()
        .register_capability("work", work, kind="llm")
        .register_workflow(WorkflowBuilder("flow").step("work", scheduling=lane).build())
        .build()
    )


async def _settle():
    for _ in range(50):
        await asyncio.sleep(0)


def _gated_work():
    gates, order, running = {}, [], []

    async def work(_ctx, payload):
        order.append(payload)
        running.append(payload)
        assert len(running) == 1, "two runs on one lane"
        try:
            await gates.setdefault(payload, asyncio.Event()).wait()
        finally:
            running.remove(payload)
        return payload

    return work, gates, order


async def _start(engine, order, payload):
    """Start a run and wait until its step has a scheduling decision (or already works)."""
    task = asyncio.create_task(engine.run("flow", payload))
    async with asyncio.timeout(10):
        while payload not in order and not any(
            (e.decision or "").startswith("schedule:") and e.decision != "schedule:promote"
            for e in engine.trace_sink.events[_start.seen:]
        ):
            await asyncio.sleep(0.001)
    _start.seen = len(engine.trace_sink.events)
    await _settle()
    return task


_start.seen = 0


@pytest.mark.parametrize("mode", ["queue", "replay_process_all"])
async def test_queued_steps_run_one_after_another(mode):
    work, gates, order = _gated_work()
    engine = _lane_engine(work, mode, max_queue_size=2)
    _start.seen = 0
    tasks = [await _start(engine, order, name) for name in ("a", "b", "c")]
    assert order == ["a"]
    for name in ("a", "b", "c"):
        gates.setdefault(name, asyncio.Event()).set()
    results = await asyncio.wait_for(asyncio.gather(*tasks), 5)
    assert [r.read_output() for r in results] == ["a", "b", "c"]
    assert order == ["a", "b", "c"]
    # The lane is free again.
    assert (await asyncio.wait_for(engine.run("flow", "a"), 5)).status == "completed"


@pytest.mark.parametrize("mode", ["run_latest", "live_latest_only", "coalesce"])
async def test_newer_queued_work_replaces_older_queued_work(mode):
    work, gates, order = _gated_work()
    engine = _lane_engine(work, mode)
    _start.seen = 0
    first, old, new = [await _start(engine, order, name) for name in ("a", "old", "new")]
    replaced = await asyncio.wait_for(old, 5)
    assert replaced.status == "failed" and "superseded" in replaced.error
    for name in ("a", "new"):
        gates.setdefault(name, asyncio.Event()).set()
    results = await asyncio.wait_for(asyncio.gather(first, new), 5)
    assert [r.read_output() for r in results] == ["a", "new"]
    assert order == ["a", "new"]


async def test_a_cancelled_waiting_run_leaves_the_queue():
    work, gates, order = _gated_work()
    engine = _lane_engine(work, "queue", max_queue_size=2)
    _start.seen = 0
    first, gone, last = [await _start(engine, order, name) for name in ("a", "gone", "last")]
    gone.cancel()
    await asyncio.gather(gone, return_exceptions=True)
    for name in ("a", "last"):
        gates.setdefault(name, asyncio.Event()).set()
    results = await asyncio.wait_for(asyncio.gather(first, last), 5)
    assert [r.status for r in results] == ["completed", "completed"]
    assert order == ["a", "last"]


def test_the_backend_slot_is_tracked_for_promoted_and_overlapping_runs():
    from ai_workflow_engine import WorkflowScheduler

    capped = SchedulingPolicy(mode="run_immediately", backend_key="gpu", max_backend_concurrency=2)
    scheduler = WorkflowScheduler()
    for run_id in ("a", "b"):
        assert scheduler.submit(key="gpu", run_id=run_id, payload=None, policy=capped).action == "accept"
    scheduler.complete(key="gpu", run_id="a")
    scheduler.complete(key="gpu", run_id="b")
    assert scheduler.submit(key="gpu", run_id="c", payload=None, policy=capped).action == "accept"
    assert scheduler.submit(key="gpu", run_id="d", payload=None, policy=capped).action == "accept"

    queued = SchedulingPolicy(mode="queue", backend_key="gpu", max_backend_concurrency=1)
    one = SchedulingPolicy(mode="run_immediately", backend_key="gpu", max_backend_concurrency=1)
    scheduler = WorkflowScheduler()
    scheduler.submit(key="lane", run_id="a", payload=None, policy=one)
    scheduler.submit(key="lane", run_id="b", payload=None, policy=queued)
    scheduler.complete(key="lane", run_id="a")
    assert scheduler.active_run_id("lane") == "b"
    assert scheduler.submit(key="other", run_id="c", payload=None, policy=one).action == "drop"
