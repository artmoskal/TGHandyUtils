"""Public-door continuation qualification; no consumer imports or provider calls.

Every execution phase is a fresh process, using the supported file coordinator
and its claim-fenced composition of the existing native checkpoint port.
"""

from __future__ import annotations

import asyncio
from collections import Counter
from datetime import datetime, timedelta, timezone
import hashlib
import inspect
import json
import os
from pathlib import Path
import re
import subprocess
import sys

import pytest
from pydantic import BaseModel, TypeAdapter

from ai_workflow_engine import (
    DurableWaitPolicy,
    CapabilitySpec,
    FileWaitCoordinator,
    JsonlCheckpointStore,
    ModelProfile,
    WaitClaim,
    WaitEvent,
    WaitHandle,
    WaitReceipt,
    WaitRecord,
    WorkflowBuilder,
    WorkflowEngineBuilder,
    WorkflowGoal,
    CapabilityResult,
    WorkflowUsageEvent,
    WorkflowUsageSummary,
    WorkflowProfile,
)
from ai_workflow_engine.models import RuntimeLimits
from ai_workflow_engine.usage_events import record_usage_event
from ai_workflow_engine.budget import check_budget_before_call
from ai_workflow_engine.engine.checkpoints import CompiledProgressJournal

pytestmark = pytest.mark.unit
_NOW = datetime(2026, 10, 16, 12, tzinfo=timezone.utc)
# R1115 D1642: finite allowance for ORDINARY fixture child processes (an operational margin of 4x the
# old 30s bound, not a measured requirement or a product limit). Intentional short teardown/readiness
# waits and explicit larger bounds keep their own values.
_CHILD_TIMEOUT_S = 120.0


@pytest.mark.asyncio
async def test_memory_correction_registration_and_envelope_do_not_build_discarded_snapshots(tmp_path, monkeypatch):
    from ai_workflow_engine.suspension import SuspensionCoordinator

    discarded = []
    original = SuspensionCoordinator.build_snapshot

    def observed(owner, *args, **kwargs):
        # Read the caller's code, never f_locals (which can retain its bodies).
        caller = sys._getframe(1).f_code.co_name
        if caller in {"_register_durable_wait", "envelope"}:
            discarded.append(caller)
        return original(owner, *args, **kwargs)

    monkeypatch.setattr(SuspensionCoordinator, "build_snapshot", observed)
    case = await _time_exhausted_case(tmp_path, monkeypatch, later_wait=True)
    delivered = await case.build().continue_time_exhausted(
        "time-exhausted", case.payload, goal=case.goal, amendment=case.amendment)
    assert delivered.kind == "executed" and delivered.run_result.status == "requires_user_input"
    assert delivered.run_result.snapshot is None
    assert delivered.run_result.wait_handle.suspended_node == "followup"
    assert case.calls == Counter({"prepare": 1, "a": 1, "b": 1, "c": 1, "done": 1})
    assert discarded == [], "native registration/durable envelope built snapshots that are discarded"


@pytest.mark.asyncio
async def test_memory_correction_fresh_wait_does_not_materialize_a_discarded_native_machine(tmp_path, monkeypatch):
    case = await _time_exhausted_case(tmp_path, monkeypatch, later_wait=True)
    paused = await case.build().continue_time_exhausted(
        "time-exhausted", case.payload, goal=case.goal, amendment=case.amendment)
    assert paused.run_result.status == "requires_user_input"
    loads = []
    load = CompiledProgressJournal.load_snapshot

    def observed(journal, run_id):
        loads.append(run_id)
        return load(journal, run_id)

    monkeypatch.setattr(CompiledProgressJournal, "load_snapshot", observed)
    result = await case.build().deliver_wait_event(paused.run_result.wait_handle,
        WaitEvent(kind="signal", event_id="next-wait", payload={"continue": True}))
    assert result.kind == "executed" and result.run_result.status == "completed", result
    assert result.run_result.read_output() == {"units": [
        {"id": item, "run_id": case.handle.run_id} for item in ("a", "b", "c")], "complete": True}
    assert case.calls == Counter({"prepare": 1, "a": 1, "b": 1, "c": 1, "done": 1})
    assert loads == [], "fresh registered entry decoded a second whole machine only to discard it"


def test_memory_correction_large_registered_string_has_bounded_write_chunks(tmp_path, monkeypatch):
    from ai_workflow_engine.engine import checkpoints

    value = ("plain\\\"\n" * 200_000) + "\u0100\U0001f642"
    expected = checkpoints._value_json(value)
    sizes = []
    original = checkpoints.os.fdopen

    class ObservedFile:
        def __init__(self, wrapped):
            self.wrapped = wrapped

        def __enter__(self):
            self.wrapped.__enter__()
            return self

        def __exit__(self, *args):
            return self.wrapped.__exit__(*args)

        def __getattr__(self, key):
            return getattr(self.wrapped, key)

        def write(self, data):
            sizes.append(len(data))
            return self.wrapped.write(data)

    monkeypatch.setattr(checkpoints.os, "fdopen", lambda fd, mode, *a, **kw:
        ObservedFile(original(fd, mode, *a, **kw)) if mode == "wb" else original(fd, mode, *a, **kw))
    store = JsonlCheckpointStore(tmp_path / "progress.jsonl")
    digest = store.put_value("string-run", value)
    assert store._values._path("string-run", digest).read_bytes() == expected
    assert store.load_value("string-run", digest) == value
    assert sizes and max(sizes) <= 64 * 1024 * 12, "publication encoded a whole registered wire chunk"


def test_memory_correction_cold_identical_put_verifies_without_decoding_unused_body(tmp_path, monkeypatch):
    from ai_workflow_engine.engine import checkpoints

    path = tmp_path / "progress.jsonl"
    value = {"full": ["same-value"] * 30}
    digest = JsonlCheckpointStore(path).put_value("reput-run", value)
    cold = JsonlCheckpointStore(path)
    reads = []
    get = checkpoints._ImmutableValues.get

    def observed(values, *args):
        reads.append(args)
        return get(values, *args)

    monkeypatch.setattr(checkpoints._ImmutableValues, "get", observed)
    assert cold.put_value("reput-run", value) == digest
    assert reads == [], "idempotent publication decoded an existing body it discarded"


@pytest.mark.asyncio
async def test_memory_correction_preflight_wire_is_dead_before_native_materialization(tmp_path, monkeypatch):
    import tracemalloc

    case = await _time_exhausted_case(tmp_path, monkeypatch, state_bytes=256 * 1024)
    load = FileWaitCoordinator.load_snapshot
    materialize = CompiledProgressJournal.materialize_recovery
    live_wire_bytes = []

    async def observed_wire(coordinator, wait_id):
        wire = await load(coordinator, wait_id)
        return wire.encode("utf-8").decode("utf-8") if wire is not None else None

    # A uniquely attributed real str allocation, not a weakrefable replacement,
    # f_locals inspection or forced collection that could change the lifetime.
    allocation_line = observed_wire.__code__.co_firstlineno + 2

    def observed_materialization(journal, *args, **kwargs):
        retained = sum(stat.size for stat in tracemalloc.take_snapshot().statistics("lineno")
                       if stat.traceback[0].filename == __file__
                       and stat.traceback[0].lineno == allocation_line)
        live_wire_bytes.append(retained)
        return materialize(journal, *args, **kwargs)

    monkeypatch.setattr(FileWaitCoordinator, "load_snapshot", observed_wire)
    monkeypatch.setattr(CompiledProgressJournal, "materialize_recovery", observed_materialization)
    tracemalloc.start()
    try:
        result = await case.build().continue_time_exhausted(
            "time-exhausted", case.payload, goal=case.goal, amendment=case.amendment)
    finally:
        tracemalloc.stop()
    assert result.kind == "executed" and result.run_result.status == "completed", result
    assert len(live_wire_bytes) == 2
    assert live_wire_bytes == [0, 0], "registered wire survived into latest-machine materialization"


@pytest.mark.asyncio
@pytest.mark.parametrize("native", [False, True])
@pytest.mark.parametrize("fault", ["definition", "empty-wire"])
async def test_memory_correction_preclaim_body_order_and_empty_wire_terminal_path(tmp_path, monkeypatch, native, fault):
    from ai_workflow_engine.engine.checkpoints import NativeProgressError

    coordinator = FileWaitCoordinator(tmp_path, clock=lambda: _NOW)
    builder = WorkflowEngineBuilder().with_wait_coordinator(coordinator, clock=lambda: _NOW)
    if native:
        builder.with_checkpoint_store(coordinator.checkpoint_store(JsonlCheckpointStore(tmp_path / "progress.jsonl")))
    builder.register_capability("gate", lambda context, payload: _Gate(status="pending", data=payload), kind="deterministic")
    builder.register_capability("finish", lambda context, payload: payload, kind="deterministic")
    builder.register_capability("expired", lambda context, payload: payload, kind="deterministic")
    builder.register_workflow(WorkflowBuilder("body-order").wait(
        "gate", wait_policy=DurableWaitPolicy(timeout_s=60), timeout_to="expired",
    ).step("finish").step("expired").build())
    engine = builder.build()
    first = await engine.run("body-order", {"full": "input"})
    assert first.status == "requires_user_input", first
    calls = []
    load, definition, claim = coordinator.load_snapshot, coordinator.load_definition, coordinator.claim_event

    async def snapshot_body(*args, **kwargs):
        calls.append("snapshot")
        return "" if fault == "empty-wire" else await load(*args, **kwargs)

    async def definition_body(*args, **kwargs):
        calls.append("definition")
        if fault == "definition":
            raise NativeProgressError("fixture definition read failed")
        return await definition(*args, **kwargs)

    async def claim_body(*args, **kwargs):
        calls.append("claim")
        return await claim(*args, **kwargs)

    monkeypatch.setattr(coordinator, "load_snapshot", snapshot_body)
    monkeypatch.setattr(coordinator, "load_definition", definition_body)
    monkeypatch.setattr(coordinator, "claim_event", claim_body)
    result = await engine.deliver_wait_event(first.wait_handle, WaitEvent(kind="signal", event_id="delivery"))
    after = await coordinator.get(first.wait_handle.wait_id)
    if fault == "definition":
        assert calls == ["snapshot", "definition"]
        assert result.retryable and after.status == "pending" and after.resume_attempts == 0
    else:
        assert calls == ["snapshot", "definition", "claim", "snapshot"]
        assert after.status == "failed" and after.failure_kind == "snapshot_missing" and after.resume_attempts == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("fault", ["fanout-only-body", "unknown-header", "revision-during-slots"])
async def test_memory_correction_fresh_wait_slot_validation_refuses_before_claim(tmp_path, monkeypatch, fault):
    case = await _time_exhausted_case(tmp_path, monkeypatch, later_wait=True)
    paused = await case.build().continue_time_exhausted(
        "time-exhausted", case.payload, goal=case.goal, amendment=case.amendment)
    handle = paused.run_result.wait_handle
    assert handle.suspended_node == "followup"
    raw = JsonlCheckpointStore(tmp_path / "progress.jsonl")
    journal = CompiledProgressJournal(raw)

    def advance(mutator):
        saved = raw.latest(handle.run_id)
        data = saved.data
        mutator(data)
        raw.save(saved.model_copy(update={"step_index": saved.step_index + 1,
            "metadata": {"previous_content_sha256": saved.metadata["content_sha256"],
                         "content_sha256": journal._digest(data)}}))

    if fault == "fanout-only-body":
        digest = raw.put_value(handle.run_id, {"only_in_fanout": "authenticated separately"})
        body = raw._values._path(handle.run_id, digest)
        # S1: an accepted item names its body by a full reference (digest + canonical size).
        assert hashlib.sha256(body.read_bytes()).hexdigest() == digest  # stored bytes ARE the encoding
        reference = {"digest": digest, "size": len(body.read_bytes())}
        advance(lambda data: data["fanout_progress"]["units"]["accepted"]["0"].update(output_ref=reference))
        body.write_bytes(b"corrupt accepted body")
    elif fault == "unknown-header":
        advance(lambda data: data["machine"].update(unknown_snapshot_field=True))
    else:
        visit = CompiledProgressJournal._visit_committed_slots
        changed = []

        def racing(owner, *args, **kwargs):
            result = visit(owner, *args, **kwargs)
            if not changed:
                changed.append(True)
                advance(lambda data: data.update(race_marker="after-slots"))
            return result

        monkeypatch.setattr(CompiledProgressJournal, "_visit_committed_slots", racing)
    control_before = (tmp_path / "coordinator.json").read_bytes()
    calls_before = dict(case.calls)
    result = await case.build().deliver_wait_event(handle,
        WaitEvent(kind="signal", event_id="must-refuse-before-claim", payload={"continue": True}))
    if fault == "fanout-only-body":
        # Ported transparently to agreed R3 timing (14 D0026): the accepted fanout item is NOT
        # selected by this continuation, so its damaged body stays latent after the claim and
        # the run completes without it; it is never accepted by a verified read.
        assert result.kind == "executed" and result.run_result.status == "completed", result
        with pytest.raises((ValueError, KeyError, OSError)):
            JsonlCheckpointStore(tmp_path / "progress.jsonl").load_value(handle.run_id, digest)
        return
    # Manifest header and revision fences still refuse BEFORE claim.
    assert result.kind == "rejected" and result.refusal_reason == "progress_unavailable"
    assert result.retryable and result.attempt == 0
    assert (tmp_path / "coordinator.json").read_bytes() == control_before
    assert case.calls == calls_before


_MEMORY_COST_SAMPLER = r'''
import json, pathlib, resource, sys, time
resource.setrlimit(resource.RLIMIT_AS, (128*1024**2, 128*1024**2))
root, pid = pathlib.Path(sys.argv[1]), sys.argv[2]
cg = pathlib.Path('/sys/fs/cgroup')
with (root/'samples.jsonl').open('w') as output:
    for _ in range(2401):
        phase = (root/'phase').read_text()
        memory = dict(line.split() for line in (cg/'memory.stat').read_text().splitlines())
        proc = {}
        for line in pathlib.Path('/proc', pid, 'status').read_text().splitlines():
            if line.startswith(('VmRSS:', 'VmHWM:', 'RssAnon:')):
                key, value, _ = line.split(); proc[key[:-1]] = int(value)*1024
        row = {'at':time.monotonic(), 'phase':phase, **proc,
            'current':int((cg/'memory.current').read_text()),
            'peak':int((cg/'memory.peak').read_text()),
            'swap':int((cg/'memory.swap.current').read_text()),
            'anon':int(memory['anon']), 'file':int(memory['file']),
            'events':dict(line.split() for line in (cg/'memory.events').read_text().splitlines()),
            'cpu':dict(line.split() for line in (cg/'cpu.stat').read_text().splitlines()),
            'io':(cg/'io.stat').read_text()}
        output.write(json.dumps(row)+'\n'); output.flush()
        if phase == 'stop': break
        time.sleep(.25)
'''


async def _measure_memory_publication_peak(tmp_path, state_mib, width):
    """Instrument the real final join separately from untraced lifecycle cost."""
    import tracemalloc

    # The isolated child has no coverage tracer to displace. The parent remains
    # under the canonical runner's normal coverage instrumentation.
    with pytest.MonkeyPatch.context() as patch:
        case = await _time_exhausted_case(tmp_path, patch)
    definition = case.engine._resolve("time-exhausted")
    value = {"body": "x" * (state_mib * 1024**2) + ("\U0001f642" if width == "astral" else "")}
    snapshot = case.snapshot.model_copy(update={
        "payload": value, "plan_artifact": value, "artifacts": [value],
        "node_inputs": {"one": value, "two": value},
        "node_outputs": {**case.snapshot.node_outputs, "one": value, "two": value},
    })
    journal = CompiledProgressJournal(JsonlCheckpointStore(tmp_path / "publication.jsonl"))
    journal.record(definition, snapshot, position="after")
    del snapshot, value
    method = CompiledProgressJournal._visit_committed_slots
    lines, first = inspect.getsourcelines(method)
    join_line = first + next(i for i, line in enumerate(lines) if 'result = "".join(pieces)' in line)
    drop_line = first + next(i for i, line in enumerate(lines) if "del pieces" in line)
    return_line = first + next(i for i, line in enumerate(lines) if "return compact, bindings, result" in line)
    measured = {}

    def trace(frame, event, arg):
        if frame.f_code is not method.__code__:
            return None
        if event == "line" and frame.f_lineno in {join_line, drop_line, return_line}:
            # No frame locals or body references are captured. The readings
            # distinguish the live accumulator, coexistence and its release.
            measured[frame.f_lineno] = tracemalloc.get_traced_memory()
            if frame.f_lineno == join_line:
                tracemalloc.reset_peak()
        return trace

    assert sys.gettrace() is None and not tracemalloc.is_tracing()
    tracemalloc.start()
    sys.settrace(trace)
    try:
        _, _, wire = journal.registration_wire(definition, case.handle.run_id, case.payload, case.goal)
    finally:
        sys.settrace(None)
        tracemalloc.stop()
    assert set(measured) == {join_line, drop_line, return_line}
    before, during, after = (measured[line] for line in (join_line, drop_line, return_line))
    wire_bytes = sys.getsizeof(wire)
    assert during[0] - before[0] >= wire_bytes
    assert during[0] - after[0] >= state_mib * 1024**2
    assert wire == journal.load_snapshot(case.handle.run_id)[1].model_dump_json()
    report = {"state_mib": state_mib, "width": width, "instrumented": True,
              "wire_python_bytes": wire_bytes, "wire_utf8_bytes": len(wire.encode()),
              "before_join_current_peak": before, "accumulator_and_wire_current_peak": during,
              "after_accumulator_release_current_peak": after}
    return report


@pytest.mark.parametrize("state_mib", [1, 4])
@pytest.mark.parametrize("width", ["ascii", "astral"])
def test_memory_correction_publication_peak(tmp_path, request, state_mib, width):
    if not any("test_memory_correction_publication_peak" in str(arg)
               for arg in request.config.invocation_params.args):
        pytest.skip("select this allocation measurement through ./test.sh")
    script = r'''
import asyncio, importlib.util, json, sys
from pathlib import Path
spec = importlib.util.spec_from_file_location(sys.argv[4], sys.argv[1])
fixture = importlib.util.module_from_spec(spec); sys.modules[spec.name] = fixture; spec.loader.exec_module(fixture)
print('PUBLICATION=' + json.dumps(asyncio.run(fixture._measure_memory_publication_peak(Path(sys.argv[2]), int(sys.argv[3]), sys.argv[5]))))
'''
    run = subprocess.run([sys.executable, "-c", script, str(Path(__file__).resolve()),
        str(tmp_path), str(state_mib), __name__, width], capture_output=True, text=True, timeout=120)
    assert run.returncode == 0, run.stdout[-4000:] + run.stderr[-8000:]
    report = json.loads(next(line[12:] for line in run.stdout.splitlines() if line.startswith("PUBLICATION=")))
    repo = Path(__file__).resolve().parents[3]
    destination = repo / "infra/test-results/memory-correction-publication"
    destination.mkdir(parents=True, exist_ok=True)
    import tempfile
    with tempfile.NamedTemporaryFile(mode="w", prefix=f"{width}-{state_mib}-", suffix=".json",
                                     dir=destination, delete=False) as output:
        json.dump(report, output, indent=2)


async def _memory_composed_cost(root, state_mib, width, mode, state_in="request"):
    """One fresh process, real public File path, content-free scalar evidence."""
    from contextlib import contextmanager
    import time
    from ai_workflow_engine.engine.capabilities import CapabilityRuntime
    from ai_workflow_engine.engine.checkpoints import _ImmutableValues
    from ai_workflow_engine.wait_runtime import DurableWaitRuntime

    patch = pytest.MonkeyPatch()
    telemetry = root / ("telemetry-" + mode)
    telemetry.mkdir()
    phase_file = telemetry / "phase"
    phase_file.write_text("setup")
    sampler = subprocess.Popen([sys.executable, "-c", _MEMORY_COST_SAMPLER, str(telemetry), str(os.getpid())],
                               stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    report, operations, wires, decoded_sizes = {}, Counter(), [], []
    put, get = _ImmutableValues.put, _ImmutableValues.get
    verify = getattr(_ImmutableValues, "_verify", None)
    register = DurableWaitRuntime.register_suspension

    def observed_put(owner, namespace, value):
        digest = put(owner, namespace, value)
        operations["puts"] += 1
        # put writes the complete encoded body even on an identical cold re-put.
        operations["put_bytes"] += owner._path(namespace, digest).stat().st_size
        return digest

    def observed_get(owner, namespace, digest):
        operations["reads"] += 1
        operations["decoded_reads"] += 1
        size = owner._path(namespace, digest).stat().st_size
        operations["read_bytes"] += size
        decoded_sizes.append(size)
        return get(owner, namespace, digest)

    def observed_verify(owner, namespace, digest):
        operations["reads"] += 1
        operations["verify_reads"] += 1
        operations["read_bytes"] += owner._path(namespace, digest).stat().st_size
        return verify(owner, namespace, digest)

    async def observed_registration(runtime, request):
        wire = request.snapshot_json
        wires.append({"chars": len(wire), "python_bytes": sys.getsizeof(wire),
                      "utf8_bytes": sum(len(wire[i:i + 65536].encode("utf-8"))
                                        for i in range(0, len(wire), 65536))})
        return await register(runtime, request)

    def disk_bytes():
        return sum(p.stat().st_size for p in root.rglob("*") if p.is_file())

    def process_memory():
        # Exact phase-boundary reads of this process (R3): VmHWM is the kernel high-water mark.
        status = {}
        for line in Path("/proc/self/status").read_text().splitlines():
            if line.startswith(("VmHWM:", "RssAnon:")):
                key, value, _unit = line.split()
                status[key[:-1]] = int(value) * 1024
        return status

    @contextmanager
    def phase(name):
        temporary = telemetry / "phase-next"
        temporary.write_text(name)
        temporary.replace(phase_file)
        before, decoded_before = dict(operations), len(decoded_sizes)
        wall, cpu, disk, memory = time.monotonic(), time.process_time(), disk_bytes(), process_memory()
        try:
            yield
        finally:
            after = process_memory()
            report[name] = {"wall_s": time.monotonic() - wall, "cpu_s": time.process_time() - cpu,
                            "disk_before": disk, "disk_after": disk_bytes(),
                            "vmhwm_growth": after["VmHWM"] - memory["VmHWM"],
                            "rss_anon_before": memory["RssAnon"], "rss_anon_after": after["RssAnon"],
                            "decoded_sizes": decoded_sizes[decoded_before:],
                            "operations": {key: value - before.get(key, 0) for key, value in operations.items()}}

    patch.setattr(_ImmutableValues, "put", observed_put)
    patch.setattr(_ImmutableValues, "get", observed_get)
    if verify is not None:
        patch.setattr(_ImmutableValues, "_verify", observed_verify)
    patch.setattr(DurableWaitRuntime, "register_suspension", observed_registration)
    try:
        with phase("setup"):
            case = await _time_exhausted_case(root, patch, prepared=mode == "execute", later_wait=True,
                state_bytes=state_mib * 1024**2, state_tail="\U0001f642" if width == "astral" else "",
                timed_cost_fixture=True, state_in=state_in)
            if mode == "execute":
                report["source_worker_calls"] = case.failed.run_result.usage.worker_call_count
                del case.snapshot, case.saved, case.failed
        if mode == "execute":
            with phase("strict-refusal"):
                refused = await case.build(max_estimated_usd=1.0).continue_time_exhausted(
                    "time-exhausted", case.payload, goal=case.goal, amendment=case.amendment)
                assert refused.refusal_reason == "accounting_unknown" and refused.attempt == 0
                assert case.calls == Counter({"prepare": 1, "a": 1, "b": 1})
            with phase("recovery-repause-full-return"):
                result = await case.build().continue_time_exhausted(
                    "time-exhausted", case.payload, goal=case.goal, amendment=case.amendment)
                assert result.kind == "executed" and result.run_result.status == "requires_user_input", result
                assert result.run_result.snapshot is None
                assert result.run_result.wait_handle.suspended_node == "followup"
                assert case.calls == Counter({"prepare": 1, "a": 1, "b": 1, "c": 1, "done": 1})
            with phase("full-result-equality-proof"):
                full = result.run_result.model_dump_json()
                evidence = {"sha256": hashlib.sha256(full.encode()).hexdigest(), "chars": len(full),
                    "next_handle": result.run_result.wait_handle.model_dump(mode="json"),
                    "node_results": len(result.run_result.node_results),
                    "usage": result.run_result.usage.model_dump(mode="json"),
                    "artifacts": len(result.run_result.artifacts), "trace_events": len(result.run_result.trace)}
                (root / "full-result-proof.json").write_text(json.dumps(evidence))
                del full, result
        else:
            evidence = json.loads((root / "full-result-proof.json").read_text())
            with phase("cold-duplicate-full-readback"):
                duplicate = await case.build().continue_time_exhausted(
                    "time-exhausted", case.payload, goal=case.goal, amendment=case.amendment)
                assert duplicate.kind == "duplicate" and duplicate.run_result.status == "requires_user_input"
            with phase("cold-equality-proof"):
                assert hashlib.sha256(duplicate.run_result.model_dump_json().encode()).hexdigest() == evidence["sha256"]
                assert duplicate.run_result.usage.model_dump(mode="json") == evidence["usage"]
                assert duplicate.run_result.wait_handle.model_dump(mode="json") == evidence["next_handle"]
                assert len(duplicate.run_result.node_results) == evidence["node_results"]
                assert len(duplicate.run_result.trace) == evidence["trace_events"]
            invoked = []
            invoke = CapabilityRuntime.invoke

            async def before_pending_work(runtime, name, *args, **kwargs):
                invoked.append(name)
                assert name not in {"prepare", "collect", "done"}, "accepted work was replayed"
                if name == "finish":
                    raise RuntimeError("fixture: stopped before pending deterministic work")
                return await invoke(runtime, name, *args, **kwargs)

            patch.setattr(CapabilityRuntime, "invoke", before_pending_work)
            with phase("fresh-wait-continue-to-dispatch-guard"):
                with pytest.raises(RuntimeError, match="fixture: stopped before pending deterministic work"):
                    await case.build().deliver_wait_event(WaitHandle.model_validate(evidence["next_handle"]),
                        WaitEvent(kind="signal", event_id="memory-next-continue", payload={"continue": True}))
                assert invoked.count("finish") == 1 and case.calls == Counter()
            # Body-sized BY DESIGN and measured separately, never judged (R3): the explicit
            # lossless export, normalized for parity with the released wheel's full result.
            with phase("explicit-full-export"):
                export = getattr(duplicate.run_result, "export_full", None)
                full = export() if export is not None else duplicate.run_result.model_dump(mode="json")
                normalized = json.dumps({"output": full["output"], "visits": [
                    [row["node_id"], row["status"], row["output"]] for row in full["node_results"]]},
                    sort_keys=True, separators=(",", ":"))
                report["export_parity_sha256"] = hashlib.sha256(normalized.encode()).hexdigest()
                del full, normalized, duplicate
        report["wire_sizes"] = wires
        report["full_result"] = {key: evidence[key] for key in ("chars", "node_results", "trace_events", "artifacts")}
        report["disk_bytes"] = disk_bytes()
    finally:
        patch.undo()
        phase_file.write_text("stop")
        try:
            _, stderr = sampler.communicate(timeout=5)
        except subprocess.TimeoutExpired:
            sampler.terminate()
            _, stderr = sampler.communicate(timeout=5)
            raise AssertionError("owned scalar sampler did not settle")
        assert sampler.returncode == 0, stderr.decode()
    rows = [json.loads(line) for line in (telemetry / "samples.jsonl").read_text().splitlines()]
    assert len(rows) >= 2
    max_gap = max(right["at"] - left["at"] for left, right in zip(rows, rows[1:]))
    assert max_gap <= 1.0, max_gap
    report["sampling"] = {"count": len(rows), "max_gap_s": max_gap,
        "cgroup_peak_is_shared_monotonic": True,
        "process_peak_rss": max(row["VmHWM"] for row in rows),
        "peak_current": max(row["current"] for row in rows),
        "peak_anon": max(row["anon"] for row in rows), "peak_swap": max(row["swap"] for row in rows)}
    (telemetry / "result.json").write_text(json.dumps(report, indent=2))
    return report


@pytest.mark.parametrize("state_mib", [0, 8, 32])
@pytest.mark.parametrize("width", ["ascii", "astral"])
def test_memory_correction_composed_cost(tmp_path, request, state_mib, width):
    import shutil

    selected = any("test_memory_correction_composed_cost" in str(arg) for arg in request.config.invocation_params.args)
    if not selected:
        pytest.skip("select this bounded composed memory measurement through ./test.sh")
    repo = Path(__file__).resolve().parents[3]
    wheel = repo / "infra/test-results/durable-continuation-20261016/release-published-v01217/ai_workflow_engine-0.12.17-py3-none-any.whl"
    assert hashlib.sha256(wheel.read_bytes()).hexdigest() == "c24f8b575b18baad2d4a565f16586a9565ca891c8b60db23b01e70092dc54345"
    script = r'''
import asyncio, importlib.util, json, sys
from pathlib import Path
if sys.argv[1]: sys.path.insert(0, sys.argv[1])
import ai_workflow_engine
assert bool(sys.argv[1]) == ai_workflow_engine.__file__.startswith(sys.argv[1] or 'not-a-wheel')
spec = importlib.util.spec_from_file_location(sys.argv[7], sys.argv[2])
fixture = importlib.util.module_from_spec(spec); sys.modules[spec.name] = fixture; spec.loader.exec_module(fixture)
print('MEMORY=' + json.dumps(asyncio.run(fixture._memory_composed_cost(Path(sys.argv[3]), int(sys.argv[4]), sys.argv[5], sys.argv[6]))))
'''
    reports = {}
    destination = repo / "infra/test-results/memory-correction-composed" / f"{width}-{state_mib}"
    # Each gate retains its own evidence, including failed fixture controls.
    import tempfile
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination = Path(tempfile.mkdtemp(prefix=destination.name + "-", dir=destination.parent))
    for name, archive in (("v01217", str(wheel)), ("candidate", "")):
        root = tmp_path / name
        root.mkdir()
        reports[name] = {}
        for mode in ("execute", "readback"):
            run = subprocess.run([sys.executable, "-c", script, archive, str(Path(__file__).resolve()),
                str(root), str(state_mib), width, mode, __name__], capture_output=True, text=True, timeout=480)
            (destination / f"{name}-{mode}.log").write_text(run.stdout + run.stderr)
            if (root / ("telemetry-" + mode)).exists():
                shutil.copytree(root / ("telemetry-" + mode), destination / f"{name}-{mode}")
            assert run.returncode == 0, run.stdout[-4000:] + run.stderr[-8000:]
            reports[name][mode] = json.loads(next(line[7:] for line in run.stdout.splitlines() if line.startswith("MEMORY=")))
        # Generated bodies are disposable only AFTER both full lifecycle checks.
        # Scalar evidence, logs and exact result digest remain in the gate output.
        shutil.copy2(root / "full-result-proof.json", destination / (name + "-full-result-proof.json"))
        shutil.rmtree(root)
    (destination / "comparison.json").write_text(json.dumps(reports, indent=2))
    for name in reports:
        assert reports[name]["execute"]["full_result"] == reports[name]["readback"]["full_result"]
    if state_mib:
        assert reports["candidate"]["execute"]["sampling"]["process_peak_rss"] < reports["v01217"]["execute"]["sampling"]["process_peak_rss"], reports



def test_s1_r3_cold_metadata_phases_do_not_scale_with_retained_bodies(tmp_path, request):
    """Agreed R3 (amendment 1 fc53b39c), the phase-correct cost falsifier in fresh processes.

    Fixture production (``execute``) publishes the retained body; its cost is reported, never
    judged. A FRESH ``readback`` process then runs the cold metadata-only phases first (the
    compact duplicate return, and fresh-wait recovery up to the selected dispatch) before any
    body-sized work. Judged for those phases only: (a) zero decodes of the unselected retained
    body (a count); (b) phase VmHWM growth does not scale with that body between two sizes.

    The judged fixture lets a NODE produce the retained body, so retained size varies alone.
    When the body instead rides in the caller's request, exact-identity recovery hashes that
    request (O(request), like publication); that variant is measured and reported separately.
    The selected input, explicit full export and integrity reads are also reported, never judged;
    ``export_full()`` parity with the released 0.12.17 full result is mandatory."""
    import shutil
    import tempfile

    selected = any("test_s1_r3_cold_metadata_phases_do_not_scale_with_retained_bodies" in str(arg)
                   for arg in request.config.invocation_params.args)
    if not selected:
        pytest.skip("select the R3 fresh-process proof explicitly through ./test.sh")
    repo = Path(__file__).resolve().parents[3]
    wheel = repo / "infra/test-results/durable-continuation-20261016/release-published-v01217/ai_workflow_engine-0.12.17-py3-none-any.whl"
    assert hashlib.sha256(wheel.read_bytes()).hexdigest() == "c24f8b575b18baad2d4a565f16586a9565ca891c8b60db23b01e70092dc54345"
    script = r'''
import asyncio, importlib.util, json, sys
from pathlib import Path
if sys.argv[1]: sys.path.insert(0, sys.argv[1])
import ai_workflow_engine
assert bool(sys.argv[1]) == ai_workflow_engine.__file__.startswith(sys.argv[1] or 'not-a-wheel')
spec = importlib.util.spec_from_file_location(sys.argv[7], sys.argv[2])
fixture = importlib.util.module_from_spec(spec); sys.modules[spec.name] = fixture; spec.loader.exec_module(fixture)
print('MEMORY=' + json.dumps(asyncio.run(fixture._memory_composed_cost(
    Path(sys.argv[3]), int(sys.argv[4]), sys.argv[5], sys.argv[6], sys.argv[8]))))
'''
    evidence = repo / "infra/test-results/durable-continuation-20261016/s1-r3"
    evidence.mkdir(parents=True, exist_ok=True)
    destination = Path(tempfile.mkdtemp(prefix="cold-phases-", dir=evidence))
    small_mib, large_mib = 8, 32
    reports = {}
    runs = (("candidate", "", small_mib, "node"), ("candidate", "", large_mib, "node"),
            ("v01217", str(wheel), small_mib, "node"),
            ("candidate", "", small_mib, "request"), ("candidate", "", large_mib, "request"))
    for name, archive, state_mib, state_in in runs:
        key = f"{name}-{state_mib}-{state_in}"
        root = tmp_path / key
        root.mkdir()
        reports[key] = {}
        for mode in ("execute", "readback"):
            run = subprocess.run([sys.executable, "-c", script, archive, str(Path(__file__).resolve()),
                str(root), str(state_mib), "ascii", mode, __name__, state_in],
                capture_output=True, text=True, timeout=480)
            (destination / f"{key}-{mode}.log").write_text(run.stdout + run.stderr)
            assert run.returncode == 0, run.stdout[-4000:] + run.stderr[-8000:]
            reports[key][mode] = json.loads(next(line[7:] for line in run.stdout.splitlines() if line.startswith("MEMORY=")))
        shutil.rmtree(root)
    cold = ("cold-duplicate-full-readback", "fresh-wait-continue-to-dispatch-guard")
    # Reported, never judged: exact-identity recovery hashes a request that carries the body.
    reports["request_binding_growth"] = {
        name: [reports[f"candidate-{state_mib}-request"]["readback"][name]["vmhwm_growth"]
               for state_mib in (small_mib, large_mib)] for name in cold}
    (destination / "comparison.json").write_text(json.dumps(reports, indent=2))
    for state_mib in (small_mib, large_mib):
        readback = reports[f"candidate-{state_mib}-node"]["readback"]
        # (a) A count: no decode of the unselected retained body (the only value of its size;
        # identity metadata stored through the same value port is KB-sized).
        for name in cold:
            assert all(size < state_mib * 1024**2 for size in readback[name]["decoded_sizes"]), (name, readback[name])
        dispatch = readback["fresh-wait-continue-to-dispatch-guard"]
        assert dispatch["decoded_sizes"], "control: the selected input decodes through the observed store"
    body_difference = (large_mib - small_mib) * 1024**2
    for name in cold:
        small = reports[f"candidate-{small_mib}-node"]["readback"][name]
        large = reports[f"candidate-{large_mib}-node"]["readback"][name]
        assert large["vmhwm_growth"] - small["vmhwm_growth"] < body_difference, (name, small, large)
    assert (reports[f"candidate-{small_mib}-node"]["readback"]["export_parity_sha256"]
            == reports[f"v01217-{small_mib}-node"]["readback"]["export_parity_sha256"]), "export_full() parity"

async def _time_exhausted_case(tmp_path, monkeypatch, *, prepared=True, later_wait=False,
                               crash=None, observation=False, state_bytes=0, state_tail="",
                               timed_cost_fixture=False, amend_initial_policy=False, state_in="request",
                               units=("a", "b", "c"), adapter="file", max_parallel=1, door=False, spin=0,
                               slow_setup=False):
    """Real contained graph expiry, AFTER/rejected cursor, then only unfinished work.

    The injected session clock consumes the total after the second acceptance.
    A test-only graph yield AFTER the real node commit lets the real graph
    failsafe contain the run before downstream work. No record/proof is forged.
    ``door`` declares the G1 ``child_unfinished_after`` generator's wait door (same nodes, same
    order): unaccepted work interrupts and routes to ONE wait whose answer loops back to ``units``;
    ``case.technical`` names units whose NEXT call fails output-free.
    ``spin`` (R1114) declares, after the fanout, a bounded loop ``spin`` -> ``spin_gate``
    {again: spin, finish: done} with ``spin`` gated traversals and a declared escape, so the
    unfinished work a Continue runs can outgrow the old shape-only graph guard.
    ``slow_setup`` (R1115) spends REAL time in the a/b handlers against this graph invocation's
    observed real fuse deadline: a until one second before it, b across it, each call under its
    own 1.5s capability window. It reproduces slow-host preparation racing the real graph fuse.
    Every positive REAL graph work fuse below ``_SETUP_REAL_WORK_FLOOR_S`` is raised to it (R1115),
    so preparation cannot preempt the injected exhaustion; logical time, cancellation grace and
    None/exhausted/longer windows are unchanged, and ``fuses`` keeps each ORIGINAL window.
    """
    assert not (door and spin), "door and spin are separate shapes"
    from dataclasses import replace
    from ai_workflow_engine.engine import runner as graph_runner
    from ai_workflow_engine.node_replay import NodeReplayRuntime
    from ai_workflow_engine.run_session import WorkflowRunSession
    from types import SimpleNamespace
    import time

    # Cost fixtures must reach the same committed cursor before the real wall
    # failsafe fires. Large Unicode serialization can consume the ordinary 2s
    # test budget even though the synthetic execution clock has not advanced.
    initial_timeout = 30.0 if timed_cost_fixture else 2.0
    ticks = [0.0 if prepared else initial_timeout]
    stopping = [prepared]
    stop_index, clock_advance = [1], [initial_timeout]
    stop_node = ["units"]
    calls = Counter()
    work_keys = {}
    technical = []
    start_window = WorkflowRunSession.start_execution_window

    def clocked_window(session, **kwargs):
        return start_window(session, **{**kwargs, "clock": lambda: ticks[0]})

    monkeypatch.setattr(WorkflowRunSession, "start_execution_window", clocked_window)
    wrap = NodeReplayRuntime.wrap

    def pause_after_committed_node(replay, node, fn, *, definition=None):
        execute = wrap(replay, node, fn, definition=definition)

        async def held(state):
            result = await execute(state)
            if stopping[0] and node.id == stop_node[0]:
                await asyncio.Event().wait()
            return result

        return held

    monkeypatch.setattr(NodeReplayRuntime, "wrap", pause_after_committed_node)
    derive_window = graph_runner.derive_graph_failsafe_window
    fuses = []  # (monotonic at derivation, window) for every graph invocation this case runs

    def observed_window(*args, **kwargs):
        window = derive_window(*args, **kwargs)
        fuses.append((time.monotonic(), window))
        if window is not None and window.work_timeout_s is not None and 0 < window.work_timeout_s < _SETUP_REAL_WORK_FLOOR_S:
            return replace(window, work_timeout_s=_SETUP_REAL_WORK_FLOOR_S)
        return window

    monkeypatch.setattr(graph_runner, "derive_graph_failsafe_window", observed_window)

    async def admission(context, payload):
        if (stopping[0] and stop_node[0] == "followup" and isinstance(payload, dict) and payload.get("complete")):
            ticks[0] += clock_advance[0]
        return _Gate(status="answered" if context.metadata.get("resume_event") else "pending", data=payload)

    async def prepare(_context, payload):
        calls["prepare"] += 1
        _log(tmp_path, "prepare")
        if state_bytes and state_in == "node":
            # The retained body is PRODUCED by a node; the caller's request stays small.
            return {**payload, "synthetic_state": "x" * state_bytes + state_tail}
        return payload

    async def collect(context, payload):
        calls[payload] += 1
        work_keys[payload] = context.metadata["work_idempotency"]
        _log(tmp_path, payload, work_id=work_keys[payload], run_id=context.run_context.workflow_id)
        if payload in technical:  # an output-free technical failure of exactly this call
            technical.remove(payload)
            return CapabilityResult(status="failed", error="temporary technical refusal")
        record_usage_event(WorkflowUsageEvent(
            provider=context.model_profile.provider, model=context.model_profile.model, operation="chat", node="units",
            estimated_usd=0.01, event_id=f"usage-{payload}",
        ))
        if slow_setup and stopping[0] and payload in (units[0], units[stop_index[0]]):
            derived_at, window = fuses[-1]  # this graph invocation's real fuse
            deadline = derived_at + window.work_timeout_s
            target = deadline - 1.0 if payload == units[0] else deadline + 0.3
            await asyncio.sleep(min(1.2, max(0.0, target - time.monotonic())))
        return {"id": payload, "run_id": context.run_context.workflow_id}

    async def accept(_context, payload):
        if payload["result"]["status"] != "accepted":
            return "interrupt" if door else "reject"
        if stopping[0] and payload["index"] == stop_index[0]:
            ticks[0] += clock_advance[0]
        return "accept"

    async def done(_context, payload):
        calls["done"] += 1
        _log(tmp_path, "done")
        assert [item["id"] for item in payload] == list(units)
        return {"units": payload, "complete": True}

    async def expired(_context, payload):
        pytest.fail("signal recovery must not take a wait-timeout route")

    async def finish(_context, payload):
        _log(tmp_path, "finish")
        return payload

    async def units_route(_context, payload):  # async: a finite run window refuses sync handlers
        try:
            ids = [item.get("id") if isinstance(item, dict) else None for item in payload]
        except TypeError:
            ids = None
        return "ready" if ids == list(units) else "pending"

    async def units_continue(_context, _payload):
        return "continue"

    async def units_pause(context, _payload):  # the door's own gate: a wait receives the LIST output
        return _Gate(status="answered" if context.metadata.get("resume_event") else "pending", data={})

    async def spin_step(_context, payload):  # async: a finite run window refuses sync handlers
        calls["spin"] += 1
        _log(tmp_path, "spin")
        return payload

    async def spin_gate(_context, _payload):
        return "again"

    from ai_workflow_engine import InMemoryWaitCoordinator

    memory_state = {}  # ONE backing store shared by every engine this case builds (adapter="memory")

    class InterruptedRegistration(FileWaitCoordinator if adapter == "file" else InMemoryWaitCoordinator):
        async def claim_event(self, *args, **kwargs):
            result = await super().claim_event(*args, **kwargs)
            if crash == "claim" and result.kind == "claimed":
                os._exit(63)
            return result

        async def register_recovery(self, record, **kwargs):
            receipt = await super().register_recovery(record, **kwargs)
            if crash == "registration":
                os._exit(61)
            return receipt

    class InterruptedProgress(JsonlCheckpointStore):
        def save(self, checkpoint):
            super().save(checkpoint)
            if (crash == "accepted-third" and checkpoint.data.get("time_recovery")
                    and checkpoint.data["cursor"] == {"node_id": "units", "position": "after"}):
                os._exit(62)

    def build(*, timeout=initial_timeout, max_worker_calls=8, max_estimated_usd=None, revision="v1",
              provider="deterministic-fixture", model="fixture-v1", effort="max"):
        progress = InterruptedProgress(tmp_path / "progress.jsonl")
        if adapter == "file":
            coordinator = InterruptedRegistration(tmp_path, clock=lambda: _clock(tmp_path))
            progress = coordinator.checkpoint_store(progress)
        else:
            coordinator = InterruptedRegistration(clock=lambda: _clock(tmp_path), shared_state=memory_state)
        builder = WorkflowEngineBuilder().with_wait_coordinator(coordinator, clock=lambda: _clock(tmp_path))
        builder.with_model_profile(ModelProfile(name="time-selected", provider=provider, model=model, metadata={"effort": effort}))
        builder.with_checkpoint_store(progress)
        builder.with_profile(WorkflowProfile(workflow_type="time-exhausted", limits=RuntimeLimits(
            timeout_s=timeout, max_worker_calls=max_worker_calls, max_estimated_usd=max_estimated_usd,
        )))
        if observation:
            from ai_workflow_engine import ObservationConfig

            builder.with_observation(ObservationConfig(enabled=True, bundle_dir=str(tmp_path / "observation")))
        deciders = ({"units_route": units_route, "units_continue": units_continue, "units_pause": units_pause}
                    if door else {})
        if spin:
            deciders = {"spin": spin_step, "spin_gate": spin_gate}
        for name, handler in {"admission": admission, "prepare": prepare, "collect": collect,
                              "accept": accept, "done": done, "finish": finish, "expired": expired, **deciders}.items():
            builder.register_capability_spec(CapabilitySpec(
                name=name, kind="external" if name == "collect" else "deterministic",
                recovery="safe_retry", metered=name == "collect", metadata={"revision": revision},
            ), handler)
        workflow = (WorkflowBuilder("time-exhausted")
            .wait("admission", wait_policy=DurableWaitPolicy(timeout_s=600), timeout_to="expired")
            .step("prepare", input_key="__input__")
            .fanout("units", capability="collect", item_gate="accept", items_key="prepare.units", max_parallel=max_parallel,
                    model_profile="time-selected"))
        if door:
            workflow.branch("units_route", {"ready": "done", "pending": "units_wait"}, decider="units_route")
            workflow.wait("units_wait", capability="units_pause", wait_policy=DurableWaitPolicy(timeout_s=600),
                          timeout_to="expired")
            workflow.branch("units_continue", {"continue": "units"}, decider="units_continue", bounds={"continue": 3})
        if spin:
            workflow.step("spin")
            workflow.branch("spin_gate", {"again": "spin", "finish": "done"}, decider="spin_gate",
                            bounds={"again": spin}, exhausted={"again": "finish"})
        workflow.step("done", input_key="units")
        if later_wait:
            workflow.wait("followup", capability="admission", wait_policy=DurableWaitPolicy(timeout_s=600),
                          timeout_to="expired").step("finish", input_key="done")
        workflow.step("expired")
        return builder.register_workflow(workflow.build()).build()

    goal = WorkflowGoal(workflow_type="time-exhausted", objective="Finish the same exact three units",
                        goal_id="time-exhausted-goal", metadata={"run_id": "same-time-exhausted-run"})
    payload = {"units": list(units)}
    if state_bytes and state_in == "request":
        payload["synthetic_state"] = "x" * state_bytes + state_tail
    engine = build()
    if not prepared:
        persisted = json.loads((tmp_path / "time-case.json").read_text())
        return SimpleNamespace(build=build, engine=engine, goal=goal, payload=payload,
                               amendment=persisted["amendment"], calls=calls, stopping=stopping, technical=technical)
    first = await engine.run("time-exhausted", payload, goal=goal)
    handle = first.wait_handle
    if amend_initial_policy:
        await engine.amend_wait_recovery_policy(handle, amendment=dict(
            command_id="initial-unbounded", expected_version=1,
            expected_max_resume_attempts=3, new_max_resume_attempts=None,
            reason="Explicitly permit recovery without an attempt ceiling"))
    event = WaitEvent(kind="signal", event_id="original-continue", payload={"continue": True})
    failed = await engine.deliver_wait_event(handle, event)
    assert failed.run_result.status == "failed", failed
    proof = next(item for item in failed.run_result.trace if item.phase == "run:failsafe")
    assert proof.metadata["graph_failsafe"]["containment_failed"] is False
    assert calls == Counter({"prepare": 1, "a": 1, "b": 1})
    # The existing worker counter is PRE-call: the refused third attempt was
    # counted before its zero-time preflight. Recovery must retain it, not reset
    # it to the number of handlers/events which actually completed.
    assert failed.run_result.usage.worker_call_count == 3
    record_before = await engine.executor.wait_runtime.coordinator.get(handle.wait_id)
    assert record_before.status == "failed" and record_before.failure_kind == "resume_failed"
    saved, snapshot = CompiledProgressJournal(engine.checkpoint_store).load_snapshot(handle.run_id)
    assert saved.data["cursor"] == {"node_id": "units", "position": "after"}
    assert saved.data["fanout_progress"]["units"]["phase"] == "rejected"
    assert set(saved.data["fanout_progress"]["units"]["accepted"]) == {"0", "1"}
    assert snapshot.active_elapsed_s == snapshot.run_timeout_s == initial_timeout
    keys_before = dict(work_keys)
    stopping[0] = False
    amendment = {"event_id": "explicit-time-amendment", "source_wait_id": handle.wait_id,
                 "source_event_id": event.event_id, "expected_timeout_s": initial_timeout,
                 "new_total_timeout_s": 120.0 if timed_cost_fixture else 10.0,
                 "reason": "Finish only the remaining unit"}
    (tmp_path / "time-case.json").write_text(json.dumps({"amendment": amendment}))
    return SimpleNamespace(build=build, engine=engine, goal=goal, payload=payload, amendment=amendment,
                           calls=calls, work_keys=work_keys, keys_before=keys_before, handle=handle,
                           stopping=stopping, stop_index=stop_index, clock_advance=clock_advance,
                           stop_node=stop_node,
                           event=event, failed=failed, record_before=record_before, saved=saved, snapshot=snapshot)


# R1115: the finite REAL graph-fuse floor of _time_exhausted_case — an agent-chosen fixture allowance,
# not a product limit: 4x the old 1.5s work fuse and at least 3x the largest observed setup need.
_SETUP_REAL_WORK_FLOOR_S = 6.0


@pytest.mark.asyncio
async def test_time_exhausted_setup_survives_slow_real_preparation(tmp_path, monkeypatch):
    """R1115: slow real preparation must not let the real graph fuse preempt the injected
    exhaustion. The helper's own oracle (three pre-calls, handler counts, contained failsafe,
    accepted prefix and rejected cursor) must hold; the logical window stays 2.0s."""
    case = await _time_exhausted_case(tmp_path, monkeypatch, slow_setup=True)
    proof = next(item for item in case.failed.run_result.trace if item.phase == "run:failsafe")
    failsafe = proof.metadata["graph_failsafe"]
    assert failsafe["containment_failed"] is False
    assert failsafe["work_timeout_s"] == 6.0 and failsafe["cancellation_grace_s"] == 0.5
    assert case.snapshot.active_elapsed_s == case.snapshot.run_timeout_s == 2.0


@pytest.mark.asyncio
async def test_recovery_policy_time_child_inherits_effective_limit_with_own_history(tmp_path, monkeypatch):
    case = await _time_exhausted_case(tmp_path, monkeypatch, amend_initial_policy=True)
    parent = case.record_before
    assert parent.policy.max_resume_attempts is None and len(parent.recovery_policy_changes) == 1
    refused = await case.build(max_estimated_usd=1.0).continue_time_exhausted(
        "time-exhausted", case.payload, goal=case.goal, amendment=case.amendment)
    assert refused.refusal_reason == "accounting_unknown" and refused.attempt == 0
    child = await case.engine.wait_coordinator.get(refused.wait_id)
    assert child.policy.max_resume_attempts is None and child.recovery_policy_changes == []
    assert child.time_recovery.amendment.source_wait_id == parent.wait_id
    assert await case.engine.wait_coordinator.get(parent.wait_id) == parent


@pytest.mark.asyncio
async def test_recovery_policy_existing_time_child_without_any_exposed_handle(tmp_path, monkeypatch):
    case = await _time_exhausted_case(tmp_path, monkeypatch)
    for attempt in (1, 2):
        lost = subprocess.run(_time_recovery_child(tmp_path, crash="claim"),
                              capture_output=True, text=True, timeout=_CHILD_TIMEOUT_S)
        assert lost.returncode == 63, lost.stdout + lost.stderr
        (tmp_path / "now.txt").write_text((_NOW + timedelta(seconds=301 * attempt)).isoformat())
    # Application state contains only its exact time command, not an internal handle.
    engine = case.build()
    stalled = await engine.wait_coordinator.stalled(_clock(tmp_path))
    matches = [r for r in stalled if r.time_recovery is not None
               and r.time_recovery.amendment.model_dump(mode="json") == case.amendment]
    assert len(matches) == 1
    before = matches[0]
    assert before.resume_attempts == 2 and before.policy.max_resume_attempts == 3
    command = dict(command_id="unrestrict-existing-child", expected_version=before.version,
                   expected_max_resume_attempts=3, new_max_resume_attempts=None, reason="explicit unbounded recovery")
    controls = (tmp_path / "coordinator.json").read_bytes()
    bodies = {str(p.relative_to(tmp_path)): hashlib.sha256(p.read_bytes()).hexdigest()
              for p in (tmp_path / "wait-values").rglob("*.json")}
    with monkeypatch.context() as patch:
        patch.setattr(engine.wait_coordinator._values, "get",
                      lambda *a: pytest.fail("policy-only amendment must not hydrate an entry/outcome"))
        amended = await engine.amend_wait_recovery_policy(case.amendment, workflow_id="time-exhausted", amendment=command)
    assert amended.resume_attempts == 2 and amended.policy.max_resume_attempts is None
    assert amended.version == before.version + 1 and amended.time_recovery == before.time_recovery
    assert controls != (tmp_path / "coordinator.json").read_bytes()
    assert bodies == {str(p.relative_to(tmp_path)): hashlib.sha256(p.read_bytes()).hexdigest()
                      for p in (tmp_path / "wait-values").rglob("*.json")}
    assert await engine.amend_wait_recovery_policy(case.amendment, workflow_id="time-exhausted", amendment=command) == amended
    resumed = await engine.continue_time_exhausted("time-exhausted", case.payload,
        goal=case.goal, amendment=case.amendment)
    assert resumed.kind == "executed" and resumed.run_result.status == "completed", resumed
    assert resumed.attempt == 3
    assert Counter(row["stage"] for row in _calls(tmp_path)) == Counter({"prepare": 1, "a": 1, "b": 1, "c": 1, "done": 1})
    assert await engine.wait_coordinator.get(case.handle.wait_id) == case.record_before
    duplicate = await case.build().continue_time_exhausted("time-exhausted", case.payload,
        goal=case.goal, amendment=case.amendment)
    assert duplicate.kind == "duplicate" and duplicate.run_result.read_output() == resumed.run_result.read_output()


@pytest.mark.asyncio
@pytest.mark.parametrize("fault", ["missing-child", "changed-command", "foreign-workflow"])
async def test_recovery_policy_time_target_refuses_without_creating_or_claiming(tmp_path, monkeypatch, fault):
    case = await _time_exhausted_case(tmp_path, monkeypatch)
    if fault != "missing-child":
        lost = subprocess.run(_time_recovery_child(tmp_path, crash="claim"), capture_output=True, text=True, timeout=_CHILD_TIMEOUT_S)
        assert lost.returncode == 63, lost.stdout + lost.stderr
        (tmp_path / "now.txt").write_text((_NOW + timedelta(seconds=301)).isoformat())
    before = {str(p.relative_to(tmp_path)): p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()}
    target = dict(case.amendment)
    if fault == "changed-command":
        target["reason"] = "different command"
    with pytest.raises(ValueError):
        await case.build().amend_wait_recovery_policy(target,
            workflow_id="foreign" if fault == "foreign-workflow" else "time-exhausted",
            amendment=dict(command_id="must-refuse", expected_version=2,
                expected_max_resume_attempts=3, new_max_resume_attempts=None, reason="explicit"))
    assert before == {str(p.relative_to(tmp_path)): p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()}


@pytest.mark.asyncio
async def test_time_exhausted_public_amendment_preserves_accepted_fanout(tmp_path, monkeypatch):
    case = await _time_exhausted_case(tmp_path, monkeypatch)
    build, payload, goal, amendment = case.build, case.payload, case.goal, case.amendment
    handle, event, calls = case.handle, case.event, case.calls
    resumed = await build().continue_time_exhausted("time-exhausted", payload, goal=goal, amendment=amendment)
    assert resumed.kind == "executed" and resumed.run_result.status == "completed", resumed
    assert resumed.run_result.read_output()["complete"] is True
    assert [item["id"] for item in resumed.run_result.read("units")] == ["a", "b", "c"]
    assert {item["run_id"] for item in resumed.run_result.read_output()["units"]} == {handle.run_id}
    assert calls == Counter({"prepare": 1, "a": 1, "b": 1, "c": 1, "done": 1})
    assert {key: case.work_keys[key] for key in case.keys_before} == case.keys_before
    assert resumed.run_result.usage.worker_call_count == 4
    assert resumed.run_result.usage.tool_call_count == 0, "an uncertainty fact is not an invented tool invocation"
    assert {item.event_id for item in resumed.run_result.usage.events} >= {"usage-a", "usage-b", "usage-c"}
    assert await case.engine.executor.wait_runtime.coordinator.get(handle.wait_id) == case.record_before
    duplicate = await build().continue_time_exhausted("time-exhausted", payload, goal=goal, amendment=amendment)
    assert duplicate.kind == "duplicate" and duplicate.run_result.read_output() == resumed.run_result.read_output()
    original = await build().deliver_wait_event(handle, event)
    assert original.kind == "duplicate" and original.run_result.status == "failed"
    assert calls == Counter({"prepare": 1, "a": 1, "b": 1, "c": 1, "done": 1})


@pytest.mark.asyncio
@pytest.mark.parametrize("invalid", ["input", "bytes", "goal", "event", "definition", "provider", "model", "effort", "prior_total", "zero", "boolean", "nan", "infinity",
                                     "missing_body", "corrupt_body", "corrupt_latest", "unsafe_pending", "worker_cap", "cost_cap"])
async def test_time_exhausted_invalid_or_unsafe_admission_never_dispatches(tmp_path, monkeypatch, invalid):
    case = await _time_exhausted_case(tmp_path, monkeypatch)
    payload, goal, command = case.payload, case.goal, dict(case.amendment)
    options = {}
    if invalid == "input":
        payload = {"units": ["a", "b", "foreign"]}
    elif invalid == "bytes":
        payload = {"units": [b"a", b"b", b"c"]}
    elif invalid == "goal":
        goal = goal.model_copy(update={"objective": "different request"})
    elif invalid == "event":
        command["source_event_id"] = "different-source-event"
    elif invalid == "definition":
        options["revision"] = "changed"
    elif invalid in {"provider", "model", "effort"}:
        options[invalid] = "changed"
    elif invalid == "prior_total":
        command["expected_timeout_s"] = 1.0
    elif invalid in {"zero", "boolean", "nan", "infinity"}:
        command["new_total_timeout_s"] = {"zero": 0.0, "boolean": True, "nan": float("nan"), "infinity": float("inf")}[invalid]
    elif invalid in {"missing_body", "corrupt_body"}:
        control = json.loads((tmp_path / "coordinator.json").read_text())
        digest = control["outcomes"][case.handle.wait_id]["digest"]
        body = next((tmp_path / "wait-values").rglob(digest))
        if invalid == "missing_body":
            body.unlink()
        else:
            body.write_bytes(body.read_bytes() + b"corrupt")
    elif invalid == "corrupt_latest":
        with (tmp_path / "progress.jsonl").open("ab") as output:
            output.write(b'{"torn":')
    elif invalid == "unsafe_pending":
        data = {**case.saved.data, "pending_invocations": {"unsafe": {"recovery": "never"}}}
        JsonlCheckpointStore(tmp_path / "progress.jsonl").save(case.saved.model_copy(update={
            "step_index": case.saved.step_index + 1, "data": data,
            "metadata": {"content_sha256": CompiledProgressJournal._digest(data),
                         "previous_content_sha256": case.saved.metadata["content_sha256"]},
        }))
    elif invalid == "worker_cap":
        options["max_worker_calls"] = 3
    elif invalid == "cost_cap":
        options["max_estimated_usd"] = 0.02
    before = {name: (tmp_path / name).read_bytes() for name in ("coordinator.json", "progress.jsonl", "calls.jsonl")}
    if invalid in {"zero", "boolean", "nan", "infinity"}:
        with pytest.raises(ValueError):
            await case.build().continue_time_exhausted("time-exhausted", payload, goal=goal, amendment=command)
    else:
        outcome = await case.build(**options).continue_time_exhausted("time-exhausted", payload, goal=goal, amendment=command)
        assert outcome.kind == "rejected" and outcome.retryable, outcome
        assert outcome.run_result is None
    assert before == {name: (tmp_path / name).read_bytes() for name in before}
    assert case.calls == Counter({"prepare": 1, "a": 1, "b": 1})


@pytest.mark.asyncio
async def test_time_exhausted_unknown_accounting_keeps_real_pending_receipt_and_exact_consent(tmp_path, monkeypatch):
    case = await _time_exhausted_case(tmp_path, monkeypatch)
    before = (tmp_path / "progress.jsonl").read_bytes()
    refused = await case.build(max_estimated_usd=1.0).continue_time_exhausted(
        "time-exhausted", case.payload, goal=case.goal, amendment=case.amendment)
    assert refused.kind == "rejected" and refused.refusal_reason == "accounting_unknown", refused
    assert refused.wait_status == "pending" and refused.attempt == 0
    assert refused.accounting_uncertainty.unknown_cost and not refused.accounting_uncertainty.unknown_active_time
    source = await case.engine.executor.wait_runtime.coordinator.get(case.handle.wait_id)
    child = await case.engine.executor.wait_runtime.coordinator.get(refused.wait_id)
    assert source == case.record_before and child.resume_attempts == 0 and child.status == "pending"
    assert before == (tmp_path / "progress.jsonl").read_bytes()
    assert case.calls == Counter({"prepare": 1, "a": 1, "b": 1})
    receipt = refused.accounting_uncertainty
    assert receipt.unknown_event_ids == ("terminal-usage-unknown-" + child.time_recovery.source_outcome_digest,)
    wrong = receipt.model_copy(update={"progress_revision": receipt.progress_revision + 1})
    stale = await case.build(max_estimated_usd=1.0).continue_time_exhausted(
        "time-exhausted", case.payload, goal=case.goal, amendment=case.amendment, acknowledge_uncertainty=wrong)
    assert stale.refusal_reason == "accounting_unknown" and stale.attempt == 0
    capped = await case.build(max_estimated_usd=1.0, max_worker_calls=3).continue_time_exhausted(
        "time-exhausted", case.payload, goal=case.goal, amendment=case.amendment, acknowledge_uncertainty=receipt)
    assert capped.refusal_reason == "ineligible_recovery"
    assert (await case.engine.executor.wait_runtime.coordinator.get(refused.wait_id)).resume_attempts == 0
    accepted = await case.build(max_estimated_usd=1.0).continue_time_exhausted(
        "time-exhausted", case.payload, goal=case.goal, amendment=case.amendment, acknowledge_uncertainty=receipt)
    assert accepted.kind == "executed" and accepted.run_result.status == "completed", accepted
    assert accepted.run_result.usage.accounting_acknowledgements == [receipt]
    fact = accepted.run_result.usage.terminal_uncertainties[0]
    assert fact.uncertainty_id in receipt.unknown_event_ids
    assert fact.worker_call_count == 3 and fact.recorded_event_count == 2
    assert len(accepted.run_result.usage.events) == 3 and accepted.run_result.usage.tool_call_count == 0
    assert accepted.run_result.usage.worker_call_count == 4


@pytest.mark.asyncio
@pytest.mark.parametrize("boundary", ["entry-parse", "native-latest"])
async def test_time_preflight_refuses_without_materializing_state(tmp_path, monkeypatch, boundary):
    """An authenticated strict refusal needs usage facts, not accepted state graphs."""
    from ai_workflow_engine import MachineSnapshot

    case = await _time_exhausted_case(tmp_path, monkeypatch)
    before = (tmp_path / "progress.jsonl").read_bytes()

    def forbidden(*args, **kwargs):
        pytest.fail(f"{boundary} materialized before strict accounting refusal")

    if boundary == "entry-parse":
        monkeypatch.setattr(MachineSnapshot, "model_validate_json", classmethod(forbidden))
    else:
        monkeypatch.setattr(CompiledProgressJournal, "load_snapshot", forbidden)
    refused = await case.build(max_estimated_usd=1.0).continue_time_exhausted(
        "time-exhausted", case.payload, goal=case.goal, amendment=case.amendment)
    assert refused.kind == "rejected" and refused.refusal_reason == "accounting_unknown", refused
    assert refused.retryable and refused.attempt == 0 and refused.wait_status == "pending"
    source = await case.engine.wait_coordinator.get(case.handle.wait_id)
    child = await case.engine.wait_coordinator.get(refused.wait_id)
    assert source == case.record_before and child.resume_attempts == 0
    assert refused.accounting_uncertainty.unknown_event_ids == (
        "terminal-usage-unknown-" + child.time_recovery.source_outcome_digest,)
    assert refused.accounting_uncertainty.progress_revision == case.saved.step_index
    assert refused.accounting_uncertainty.progress_digest == case.saved.metadata["content_sha256"]
    assert not (await case.engine.wait_coordinator.health()).claimed
    assert (tmp_path / "progress.jsonl").read_bytes() == before
    assert case.calls == Counter({"prepare": 1, "a": 1, "b": 1})


@pytest.mark.asyncio
async def test_native_selected_recovery_releases_registered_entry_before_latest(tmp_path, monkeypatch):
    """Public file-backed recovery must not retain its old typed state while loading new."""
    import weakref
    import ai_workflow_engine.builder as builder_module

    case = await _time_exhausted_case(tmp_path, monkeypatch)
    parsed_entries, native_loads = [], []
    # S1: every registered entry is parsed through the builder's ONE snapshot door.
    original_parse = builder_module.load_machine_snapshot
    original_load = CompiledProgressJournal.load_snapshot

    def parsed(value, *args, **kwargs):
        entry = original_parse(value, *args, **kwargs)
        parsed_entries.append(weakref.ref(entry))
        return entry

    def loaded(journal, run_id):
        assert all(entry() is None for entry in parsed_entries), (
            "registered typed entry overlaps latest native materialization")
        native_loads.append(run_id)
        return original_load(journal, run_id)

    monkeypatch.setattr(builder_module, "load_machine_snapshot", parsed)
    monkeypatch.setattr(CompiledProgressJournal, "load_snapshot", loaded)
    result = await case.build().continue_time_exhausted(
        "time-exhausted", case.payload, goal=case.goal, amendment=case.amendment)
    assert result.kind == "executed" and result.run_result.status == "completed", result
    assert len(parsed_entries) == 2 and len(native_loads) == 2
    assert case.calls == Counter({"prepare": 1, "a": 1, "b": 1, "c": 1, "done": 1})


@pytest.mark.asyncio
async def test_native_resumed_executor_does_not_reload_full_machine(tmp_path, monkeypatch):
    """The executor needs progress/cursor, not a third full accepted-state graph."""
    case = await _time_exhausted_case(tmp_path, monkeypatch)
    native_loads = []
    original_load = CompiledProgressJournal.load_snapshot

    def loaded(journal, run_id):
        native_loads.append(run_id)
        return original_load(journal, run_id)

    monkeypatch.setattr(CompiledProgressJournal, "load_snapshot", loaded)
    result = await case.build().continue_time_exhausted(
        "time-exhausted", case.payload, goal=case.goal, amendment=case.amendment)
    assert result.kind == "executed" and result.run_result.status == "completed", result
    assert len(native_loads) == 2, f"preflight/resume rebuilt full state {len(native_loads)} times"
    assert case.calls == Counter({"prepare": 1, "a": 1, "b": 1, "c": 1, "done": 1})


@pytest.mark.asyncio
@pytest.mark.parametrize("time_recovery", [False, True], ids=["ordinary-native", "time-recovery"])
async def test_progress_only_restore_equals_full_validation_and_independent_values(tmp_path, monkeypatch, time_recovery):
    if time_recovery:
        case = await _time_exhausted_case(tmp_path, monkeypatch)
        engine, run_id = case.engine, case.handle.run_id
    else:
        _native_plan_options(tmp_path, admission=True, usage=True,
            limits={"timeout_s": 10.0, "max_estimated_usd": 0.1})
        _run_phase(tmp_path, "admit", fanout=True)
        assert _invoke_phase(tmp_path, "crash", fanout=True).returncode == 37
        (tmp_path / "now.txt").write_text((_NOW + timedelta(hours=4)).isoformat())
        engine, run_id = _engine(tmp_path, "continue", fanout=True), tmp_path.name
    journal = CompiledProgressJournal(engine.checkpoint_store)
    _, snapshot = journal.load_snapshot(run_id)
    definition = engine._resolve(snapshot.workflow_id)
    expected = journal.validate_snapshot(definition, snapshot)[0]
    actual = journal.restore_progress(definition, snapshot)
    keys = ("fanout_progress", "pending_invocations", "cursor")
    assert {key: actual.data[key] for key in keys} == {key: expected.data[key] for key in keys}
    accepted = next(entry["accepted"] for entry in actual.data["fanout_progress"].values() if entry["accepted"])
    item = next(iter(accepted.values()))
    # S1: an accepted item is a value reference; its body is decoded privately on selection.
    assert "output" not in item and set(item["output_ref"]) == {"digest", "size"}
    item["output_ref"]["digest"] = "0" * 64  # caller mutation of the restored control data
    fresh = journal.restore_progress(definition, snapshot)
    assert {key: fresh.data[key] for key in keys} == {key: expected.data[key] for key in keys}


@pytest.mark.asyncio
@pytest.mark.parametrize("boundary", ["compact-facts", "entry-proof", "progress-bindings"])
async def test_recovery_rechecks_revision_after_each_split_boundary(tmp_path, monkeypatch, boundary):
    from ai_workflow_engine.engine.checkpoints import NativeProgressError

    case = await _time_exhausted_case(tmp_path, monkeypatch)
    # Public admission creates the exact pending child before injecting a race.
    refused = await case.build(max_estimated_usd=1.0).continue_time_exhausted(
        "time-exhausted", case.payload, goal=case.goal, amendment=case.amendment)
    child = await case.engine.wait_coordinator.get(refused.wait_id)
    receipt = await case.engine.wait_coordinator.load_receipt(child.wait_id)
    delivery = {"wait_id": child.wait_id, "event_id": case.amendment["event_id"],
                "registration_id": receipt.registration_id, "wait_version": child.version + 1,
                "time_recovery": child.time_recovery.model_dump(mode="json")}
    journal = CompiledProgressJournal(case.engine.checkpoint_store)
    definition = case.engine._resolve("time-exhausted")

    def advance():
        raw = JsonlCheckpointStore(tmp_path / "progress.jsonl")
        saved = raw.latest(case.handle.run_id)
        data = {**saved.data, "race-marker": boundary}
        raw.save(saved.model_copy(update={"step_index": saved.step_index + 1, "data": data,
            "metadata": {"previous_content_sha256": saved.metadata["content_sha256"],
                         "content_sha256": journal._digest(data)}}))

    if boundary == "entry-proof":
        proof = journal.prepare_recovery(definition, case.snapshot, delivery)
        advance()
        with pytest.raises(NativeProgressError, match="revision changed"):
            journal.materialize_recovery(definition, proof, delivery)
    else:
        # S1 restore decodes no accepted body; its split boundary is the binding computation
        # between its manifest read and the ONE fresh revision recheck.
        name = "_get" if boundary == "compact-facts" else "_snapshot_bindings"
        operation = getattr(journal, name)
        advanced = []

        def changing(*args, **kwargs):
            result = operation(*args, **kwargs)
            if not advanced:
                advanced.append(True)
                advance()
            return result

        monkeypatch.setattr(journal, name, changing)
        with pytest.raises(NativeProgressError, match="revision changed"):
            if boundary == "compact-facts":
                journal.preflight_accounting(definition, case.handle.run_id, delivery,
                    limits_for_goal=lambda goal: RuntimeLimits(max_estimated_usd=1.0))
            else:
                journal.restore_progress(definition, case.snapshot)
        assert advanced
    assert case.calls == Counter({"prepare": 1, "a": 1, "b": 1})
    assert (await case.engine.wait_coordinator.get(child.wait_id)).resume_attempts == 0


@pytest.mark.asyncio
async def test_public_entry_proof_race_is_retryable_before_claim_or_dispatch(tmp_path, monkeypatch):
    case = await _time_exhausted_case(tmp_path, monkeypatch)
    prepare = CompiledProgressJournal.prepare_recovery
    advanced = []

    def changing(journal, definition, snapshot, delivery):
        proof = prepare(journal, definition, snapshot, delivery)
        if proof is not None and not advanced:
            raw = JsonlCheckpointStore(tmp_path / "progress.jsonl")
            saved = raw.latest(case.handle.run_id)
            data = {**saved.data, "race-marker": "after-proof"}
            raw.save(saved.model_copy(update={"step_index": saved.step_index + 1, "data": data,
                "metadata": {"previous_content_sha256": saved.metadata["content_sha256"],
                             "content_sha256": journal._digest(data)}}))
            advanced.append(True)
        return proof

    monkeypatch.setattr(CompiledProgressJournal, "prepare_recovery", changing)
    refused = await case.build().continue_time_exhausted(
        "time-exhausted", case.payload, goal=case.goal, amendment=case.amendment)
    assert advanced and refused.kind == "rejected" and refused.retryable
    assert refused.refusal_reason == "progress_unavailable" and refused.attempt == 0
    assert refused.wait_status == "pending"
    assert (await case.engine.wait_coordinator.get(case.handle.wait_id)) == case.record_before
    assert case.calls == Counter({"prepare": 1, "a": 1, "b": 1})


@pytest.mark.asyncio
async def test_exact_acknowledgement_cannot_bypass_corrupt_latest_body(tmp_path, monkeypatch):
    case = await _time_exhausted_case(tmp_path, monkeypatch)
    refused = await case.build(max_estimated_usd=1.0).continue_time_exhausted(
        "time-exhausted", case.payload, goal=case.goal, amendment=case.amendment)
    raw = JsonlCheckpointStore(tmp_path / "progress.jsonl")
    saved = raw.latest(case.handle.run_id)
    body = raw._values._path(case.handle.run_id, saved.data["machine"]["payload_ref"]["digest"])  # S1 reference
    body.write_bytes(b'{"corrupt":true}')
    before = {name: (tmp_path / name).read_bytes() for name in ("coordinator.json", "progress.jsonl", "calls.jsonl")}
    # The cheap refusal has no body authority and stays BEFORE claim (accounting fence unchanged).
    strict = await case.build(max_estimated_usd=1.0).continue_time_exhausted(
        "time-exhausted", case.payload, goal=case.goal, amendment=case.amendment)
    assert strict.refusal_reason == "accounting_unknown" and strict.accounting_uncertainty == refused.accounting_uncertainty
    assert before == {name: (tmp_path / name).read_bytes() for name in before}
    # Exact consent cannot convert corruption into ACCEPTED data. Ported transparently to agreed R3
    # timing (14 D0026). Observed (batch4-0048): the acknowledged continuation completes without
    # ever decoding the damaged latest body, so it stays latent after the claim. Every store read
    # re-hashes its bytes (no cache, no unverified path), so it can never be accepted on use.
    from ai_workflow_engine.engine import checkpoints

    damaged = saved.data["machine"]["payload_ref"]["digest"]
    decoded = []
    get = checkpoints._ImmutableValues.get

    def observed_get(owner, namespace, digest):
        decoded.append(digest)
        return get(owner, namespace, digest)

    monkeypatch.setattr(checkpoints._ImmutableValues, "get", observed_get)
    accepted = await case.build(max_estimated_usd=1.0).continue_time_exhausted(
        "time-exhausted", case.payload, goal=case.goal, amendment=case.amendment,
        acknowledge_uncertainty=refused.accounting_uncertainty)
    assert accepted.kind == "executed" and accepted.run_result.status == "completed", accepted
    assert decoded and damaged not in decoded  # latent: never decoded merely to resume
    with pytest.raises((ValueError, KeyError, OSError)):  # ...and never accepted on a verified read
        JsonlCheckpointStore(tmp_path / "progress.jsonl").load_value(case.handle.run_id, damaged)


async def _fresh_registered_unknown(root, *, prepared=False):
    """Real ordinary registration with unknown usage BEFORE its first delivery."""
    def seed(_context, payload):
        _log(root, "seed")
        record_usage_event(WorkflowUsageEvent(provider="fixture", model="fixture", operation="tool", node="seed",
            event_id="ordinary-unknown", usage_error="usage_event_missing", metadata={"usage_unknown": True}))
        return payload

    def gate(context, payload):
        return _Gate(status="answered" if context.metadata.get("resume_event") else "pending", data=payload)

    def build(capped):
        coordinator = FileWaitCoordinator(root, clock=lambda: _NOW)
        builder = WorkflowEngineBuilder().with_wait_coordinator(coordinator, clock=lambda: _NOW)
        builder.with_checkpoint_store(coordinator.checkpoint_store(JsonlCheckpointStore(root / "progress.jsonl")))
        if capped:
            builder.with_profile(WorkflowProfile(workflow_type="fresh-unknown",
                limits=RuntimeLimits(max_estimated_usd=1.0)))
        for name, handler in {"seed": seed, "gate": gate, "finish": lambda context, payload: payload,
                              "expired": lambda context, payload: payload}.items():
            builder.register_capability(name, handler, kind="deterministic")
        builder.register_workflow(WorkflowBuilder("fresh-unknown").step("seed")
            .wait("gate", wait_policy=DurableWaitPolicy(timeout_s=60), timeout_to="expired")
            .step("finish").step("expired").build())
        return builder.build()

    if not prepared:
        result = await build(False).run("fresh-unknown", {"ordinary": True}, goal=WorkflowGoal(
            workflow_type="fresh-unknown", objective="ordinary registered source",
            goal_id="fresh-goal", metadata={"run_id": "fresh-run"}))
        assert result.status == "requires_user_input", result
        (root / "handle.json").write_text(result.wait_handle.model_dump_json())
    handle = WaitHandle.model_validate_json((root / "handle.json").read_text())
    return await build(True).deliver_wait_event(handle, WaitEvent(kind="signal", event_id="fresh-delivery", payload=True))


def _seed_combined_pending_invocation(root, run_id):
    """Seed one valid unfinished native invocation in this synthetic fixture, retaining the
    real contained terminal outcome separately (shared by the candidate and released sides)."""
    raw = JsonlCheckpointStore(root / "progress.jsonl")
    saved = raw.latest(run_id)
    data = {**saved.data, "pending_invocations": {"units:2": {
        "recovery": "safe_retry", "kind": "external", "metered": True,
        "provider": "deterministic-fixture", "model": "fixture-v1", "node_id": "units",
        "worker_count_at_start": 3, "usage_event_ids": []}}}
    raw.save(saved.model_copy(update={"step_index": saved.step_index + 1, "data": data,
        "metadata": {"previous_content_sha256": saved.metadata["content_sha256"],
                     "content_sha256": CompiledProgressJournal._digest(data)}}))


def _released_preflight_refusal(root, mode, wheel):
    """The released 0.12.15 wheel's refusal for the SAME scenario, prepared by that wheel in
    its OWN root: current state (snapshot v0.15, journal v3) is unreadable to it by design, so a
    shared root would compare a format refusal, not refusal semantics."""
    script = r'''
import asyncio, importlib.util, json, sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
import ai_workflow_engine
assert ai_workflow_engine.__version__ == "0.12.15"
assert ai_workflow_engine.__file__.startswith(sys.argv[1])
import pytest
spec = importlib.util.spec_from_file_location(sys.argv[5], sys.argv[2])
fixture = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = fixture
spec.loader.exec_module(fixture)
async def main():
    root, mode = Path(sys.argv[3]), sys.argv[4]
    if mode in {"terminal", "combined"}:
        patch = pytest.MonkeyPatch()
        try:
            case = await fixture._time_exhausted_case(root, patch)
            if mode == "combined":
                fixture._seed_combined_pending_invocation(root, case.handle.run_id)
            outcome = await case.build(max_estimated_usd=1.0).continue_time_exhausted(
                "time-exhausted", case.payload, goal=case.goal, amendment=case.amendment)
            data = outcome.model_dump(mode="json")
        finally:
            patch.undo()
    elif mode == "fresh-registered":
        data = (await fixture._fresh_registered_unknown(root)).model_dump(mode="json")
    else:
        # Grandchild phases must import the same released wheel first.
        import os
        os.environ["PYTHONPATH"] = sys.argv[1] + os.pathsep + os.environ.get("PYTHONPATH", "")
        fixture._lost_capped_run(root)
        await fixture._phase(root, "continue", False)
        data = json.loads((root / "continue.json").read_text())["delivery"]
    fields = ("refusal_reason", "retryable", "attempt", "wait_status", "accounting_uncertainty")
    print("DIFFERENTIAL=" + json.dumps({key: data[key] for key in fields}, sort_keys=True))
asyncio.run(main())
'''
    result = subprocess.run([sys.executable, "-c", script, str(wheel), str(Path(__file__).resolve()),
        str(root), mode, __name__], capture_output=True, text=True, timeout=_CHILD_TIMEOUT_S)
    assert result.returncode == 0, result.stdout + result.stderr
    return json.loads(next(line.removeprefix("DIFFERENTIAL=") for line in result.stdout.splitlines()
                           if line.startswith("DIFFERENTIAL=")))


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["terminal", "pending", "combined", "fresh-registered"])
async def test_compact_refusal_equals_actual_v01215_wheel(tmp_path, monkeypatch, mode):
    wheel = Path(__file__).resolve().parents[3] / "infra/test-results/durable-continuation-20261016/release-published-v01215/ai_workflow_engine-0.12.15-py3-none-any.whl"
    if not wheel.exists():
        pytest.skip("actual0.12.15 wheel required in release qualification gate")
    assert hashlib.sha256(wheel.read_bytes()).hexdigest() == "da54c40c13c7b3ab7d3c7f53c995a081467bb484547ac1f30336d0e2d15d38c4"
    if mode in {"terminal", "combined"}:
        case = await _time_exhausted_case(tmp_path, monkeypatch)
        if mode == "combined":
            _seed_combined_pending_invocation(tmp_path, case.handle.run_id)
        outcome = await case.build(max_estimated_usd=1.0).continue_time_exhausted(
            "time-exhausted", case.payload, goal=case.goal, amendment=case.amendment)
        actual = outcome.model_dump(mode="json")
    elif mode == "pending":
        _lost_capped_run(tmp_path)
        actual = _run_phase(tmp_path, "continue")["delivery"]
    else:
        selections = []
        selection = CompiledProgressJournal._native_selection

        def observed(saved, delivery):
            result = selection(saved, delivery)
            selections.append(result[0])
            return result

        monkeypatch.setattr(CompiledProgressJournal, "_native_selection", staticmethod(observed))
        actual = (await _fresh_registered_unknown(tmp_path)).model_dump(mode="json")
        assert selections and not any(selections), "a fresh ordinary wait must retain its registered source"
    assert actual["refusal_reason"] == "accounting_unknown", actual
    fields = ("refusal_reason", "retryable", "attempt", "wait_status", "accounting_uncertainty")
    before = {name: (tmp_path / name).read_bytes() for name in ("coordinator.json", "progress.jsonl", "calls.jsonl")}
    released = tmp_path / "released-v01215"
    released.mkdir()
    def semantics(refusal, root_name):
        # Each version prepares its OWN state (S1 data is unreadable to 0.12.15), so per-instance
        # identities differ by construction: the random registration id and the successor wait id
        # derived from it, journal coordinates (progress revision/digest of a v2 vs v3 record), the
        # content-digest suffix of each unknown-usage event id, and (pending) a run id named after
        # its own root. Every field the SCENARIO defines must be identical, including the KIND and
        # number of unknown events.
        data = dict(refusal)
        uncertainty = data.get("accounting_uncertainty")
        if uncertainty:
            data["accounting_uncertainty"] = {key: uncertainty[key] for key in (
                "run_id", "event_id", "claim_version", "unknown_event_ids", "unknown_active_time",
                "unknown_cost", "historical_totals_uncertain") if key in uncertainty}
            kept = data["accounting_uncertainty"]
            if kept.get("run_id") == root_name:
                kept["run_id"] = "<own root>"
            kept["unknown_event_ids"] = sorted(re.sub(r"-[0-9a-f]{64}$", "-<instance digest>", event)
                                               for event in kept.get("unknown_event_ids", []))
        return data

    assert semantics(_released_preflight_refusal(released, mode, wheel), released.name) == semantics(
        {key: actual[key] for key in fields}, tmp_path.name)
    assert before == {name: (tmp_path / name).read_bytes() for name in before}


async def _measure_preflight_lifetime(root, state_mib):
    """Synthetic public File path; no retained application bodies or GC forcing."""
    import time
    import tracemalloc
    import weakref
    from ai_workflow_engine import MachineSnapshot

    patch = pytest.MonkeyPatch()
    try:
        case = await _time_exhausted_case(root, patch, state_bytes=state_mib * 1024 * 1024)
        # The setup fixture must not itself retain a setup snapshot during the
        # measured operation. Only public original input/goal remain caller-owned.
        del case.snapshot, case.saved, case.failed
        entries, phases, parses = [], [], []
        parse, load = MachineSnapshot.model_validate_json, CompiledProgressJournal.load_snapshot
        read_wire = FileWaitCoordinator.load_snapshot

        async def attributed_wire(coordinator, wait_id):
            wire = await read_wire(coordinator, wait_id)
            return wire.encode("utf-8").decode("utf-8") if wire is not None else None

        allocation_line = attributed_wire.__code__.co_firstlineno + 2

        def metrics():
            status = {}
            for line in Path("/proc/self/status").read_text().splitlines():
                if line.startswith(("VmRSS:", "RssAnon:")):
                    key, value, _unit = line.split()
                    status[key.rstrip(":")] = int(value) * 1024
            status["cgroup_current"] = int(Path("/sys/fs/cgroup/memory.current").read_text())
            status["typed_entries_alive"] = sum(entry() is not None for entry in entries)
            status["runtime_wire_bytes"] = sum(
                item.size for item in tracemalloc.take_snapshot().statistics("lineno")
                if item.traceback[0].filename == __file__ and item.traceback[0].lineno == allocation_line)
            frame = inspect.currentframe().f_back
            preflight = False
            try:
                while frame is not None:
                    if frame.f_code.co_name == "preflight" and frame.f_code.co_filename.endswith("/builder.py"):
                        preflight = True
                    if frame.f_code.co_name == "deliver" and frame.f_code.co_filename.endswith("/wait_runtime.py"):
                        status["delivery_phase"] = "pending" if preflight else "claimed"
                        break
                    frame = frame.f_back
            finally:
                del frame
            return status

        def parsed(cls, value, *args, **kwargs):
            entry = parse(value, *args, **kwargs)
            parses.append(len(value))
            entries.append(weakref.ref(entry))
            return entry

        def loaded(journal, run_id):
            phases.append({"edge": "before", **metrics()})
            result = load(journal, run_id)
            phases.append({"edge": "after", **metrics()})
            return result

        patch.setattr(MachineSnapshot, "model_validate_json", classmethod(parsed))
        patch.setattr(CompiledProgressJournal, "load_snapshot", loaded)
        patch.setattr(FileWaitCoordinator, "load_snapshot", attributed_wire)
        tracemalloc.start()
        started, cpu = time.perf_counter(), time.process_time()
        refused = await case.build(max_estimated_usd=1.0).continue_time_exhausted(
            "time-exhausted", case.payload, goal=case.goal, amendment=case.amendment)
        strict = {"parses": len(parses), "latest_loads": len(phases) // 2,
                  "cpu_s": time.process_time() - cpu, "wall_s": time.perf_counter() - started,
                  "phases": list(phases), "refusal_reason": refused.refusal_reason}
        assert refused.refusal_reason == "accounting_unknown" and refused.attempt == 0
        entries.clear()
        parses.clear()
        phases.clear()
        started, cpu = time.perf_counter(), time.process_time()
        result = await case.build().continue_time_exhausted(
            "time-exhausted", case.payload, goal=case.goal, amendment=case.amendment)
        assert result.kind == "executed" and result.run_result.status == "completed", result
        assert case.calls == Counter({"prepare": 1, "a": 1, "b": 1, "c": 1, "done": 1})
        return {"state_mib": state_mib, "strict": strict, "allocation_attribution_instrumented": True,
                "positive": {"parses": len(parses), "latest_loads": len(phases) // 2,
                    "cpu_s": time.process_time() - cpu, "wall_s": time.perf_counter() - started,
                    # Runs under the released 0.12.15 wheel too (its result has ``output``).
                    "phases": phases, "output": (result.run_result.read_output()
                        if hasattr(result.run_result, "read_output") else result.run_result.output)}}
    finally:
        tracemalloc.stop()
        patch.undo()


@pytest.mark.parametrize("state_mib", [1, 8])
def test_public_preflight_order_and_lifetime_cost_against_v01215(tmp_path, state_mib, request):
    selected = any("test_public_preflight_order_and_lifetime_cost_against_v01215" in str(arg)
                   for arg in request.config.invocation_params.args)
    if state_mib > 1 and not selected:
        pytest.skip("select the synthetic lifetime-cost node through ./test.sh")
    wheel = Path(__file__).resolve().parents[3] / "infra/test-results/durable-continuation-20261016/release-published-v01215/ai_workflow_engine-0.12.15-py3-none-any.whl"
    if not wheel.exists():
        pytest.skip("actual0.12.15 wheel required in release qualification gate")
    assert hashlib.sha256(wheel.read_bytes()).hexdigest() == "da54c40c13c7b3ab7d3c7f53c995a081467bb484547ac1f30336d0e2d15d38c4"
    script = r'''
import asyncio, importlib.util, json, sys
from pathlib import Path
if sys.argv[1]:
    sys.path.insert(0, sys.argv[1])
import ai_workflow_engine
assert bool(sys.argv[1]) == ai_workflow_engine.__file__.startswith(sys.argv[1] or "not-a-wheel")
spec = importlib.util.spec_from_file_location(sys.argv[5], sys.argv[2])
fixture = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = fixture
spec.loader.exec_module(fixture)
root = Path(sys.argv[3])
root.mkdir()
print("COST=" + json.dumps(asyncio.run(fixture._measure_preflight_lifetime(root, int(sys.argv[4])))))
'''
    reports = {}
    for name, archive in (("v01215", str(wheel)), ("candidate", "")):
        run = subprocess.run([sys.executable, "-c", script, archive, str(Path(__file__).resolve()),
            str(tmp_path / name), str(state_mib), __name__], capture_output=True, text=True, timeout=180)
        assert run.returncode == 0, run.stdout + run.stderr
        reports[name] = json.loads(next(line.removeprefix("COST=") for line in run.stdout.splitlines()
                                       if line.startswith("COST=")))
    old, new = reports["v01215"], reports["candidate"]
    assert old["strict"]["parses"] == old["strict"]["latest_loads"] == 1
    assert new["strict"]["parses"] == new["strict"]["latest_loads"] == 0
    assert old["positive"]["latest_loads"] == 3 and new["positive"]["latest_loads"] == 2
    assert old["positive"]["output"] == new["positive"]["output"]
    for phase in new["positive"]["phases"]:
        if phase["edge"] == "before":
            assert phase["typed_entries_alive"] == 0, phase
            assert phase["runtime_wire_bytes"] == 0, phase
    assert any(p["runtime_wire_bytes"] > 0 and p["delivery_phase"] == "claimed"
               for p in old["positive"]["phases"])
    destination = ((Path("infra/test-results/durable-continuation-20261016/measured-preflight")
                    if selected else tmp_path) / f"lifetime-cost-{state_mib}.json")
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_text(json.dumps(reports, indent=2))
    request.node.user_properties.append(("preflight_lifetime_cost", json.dumps(reports)))


@pytest.mark.asyncio
async def test_time_exhausted_total_and_unknown_fact_survive_later_ordinary_wait(tmp_path, monkeypatch):
    case = await _time_exhausted_case(tmp_path, monkeypatch, later_wait=True)
    first = await case.build().continue_time_exhausted("time-exhausted", case.payload, goal=case.goal,
                                                      amendment=case.amendment)
    assert first.kind == "executed" and first.run_result.status == "requires_user_input", first
    snapshot = CompiledProgressJournal(case.engine.checkpoint_store).load_snapshot(case.handle.run_id)[1]
    assert snapshot.run_timeout_s == 10.0 and snapshot.active_elapsed_s == 2.0
    original_fact = first.run_result.usage.terminal_uncertainties[0]
    finished = await case.build(timeout=1000.0).deliver_wait_event(first.run_result.wait_handle,
        WaitEvent(kind="signal", event_id="later-normal-resume", payload={"continue": True}))
    assert finished.kind == "executed" and finished.run_result.status == "completed", finished
    latest, snapshot = CompiledProgressJournal(case.engine.checkpoint_store).load_snapshot(case.handle.run_id)
    assert latest.data["limits"]["timeout_s"] == snapshot.run_timeout_s == 10.0
    assert original_fact in finished.run_result.usage.terminal_uncertainties
    assert Counter(row["stage"] for row in _calls(tmp_path)) == Counter({"prepare": 1, "a": 1, "b": 1,
                                                                     "c": 1, "done": 1, "finish": 1})


def _time_recovery_child(root, *, crash=None, later_wait=False, options=None):
    """ONE cold OS process running the public original command. ``options`` (JSON): ``case``
    kwargs for ``_time_exhausted_case``, ``build`` kwargs and an ``acknowledge`` uncertainty, or
    ``operation="adopt"`` with the source ``pair`` (a lost adoption reply retried); the child also
    reports its own capability invocations (names) and handler calls."""
    script = r'''
import asyncio, hashlib, importlib.util, json, os, sys
from pathlib import Path
import pytest
spec = importlib.util.spec_from_file_location("time_recovery_fixture", sys.argv[1])
fixture = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = fixture
spec.loader.exec_module(fixture)
from ai_workflow_engine.engine.capabilities import CapabilityRuntime
options = json.loads(sys.argv[5]) if len(sys.argv) > 5 else {}
async def main():
    patch = pytest.MonkeyPatch()
    invoked, invoke = [], CapabilityRuntime.invoke
    async def spied(runtime, name, payload, context, **kwargs):
        invoked.append(name)
        return await invoke(runtime, name, payload, context, **kwargs)
    patch.setattr(CapabilityRuntime, "invoke", spied)
    case = await fixture._time_exhausted_case(Path(sys.argv[2]), patch, prepared=False,
        crash=sys.argv[3] or None, later_wait=sys.argv[4] == "1", **options.get("case", {}))
    if options.get("operation") == "adopt":  # a lost reply/save retried by a fresh process: ORIGINAL pair
        receipt = await case.build().adopt_saved_run("time-exhausted", case.payload, goal=case.goal,
            amendment=case.amendment, **options["pair"])
        print(json.dumps({"kind": "adopted", "receipt": receipt.model_dump(mode="json"),
            "invoked": invoked, "calls": dict(case.calls), "pid": os.getpid()}))
        return
    consent = {"acknowledge_uncertainty": options["acknowledge"]} if "acknowledge" in options else {}
    result = await case.build(**options.get("build", {})).continue_time_exhausted("time-exhausted", case.payload,
        goal=case.goal, amendment=case.amendment, **consent)
    body = result.run_result.model_dump(mode="json") if result.run_result is not None else None
    print(json.dumps({"kind": result.kind, "wait_id": result.wait_id,
        "status": body["status"] if body else None,
        "output": result.run_result.read_output() if body and body["status"] == "completed" else None,  # S1
        "result_sha": hashlib.sha256(json.dumps(body, sort_keys=True).encode()).hexdigest() if body else None,
        "wait_handle": body.get("wait_handle") if body else None, "error": body.get("error") if body else None,
        "refusal_reason": getattr(result, "refusal_reason", None), "detail": getattr(result, "detail", None),
        "invoked": invoked, "calls": dict(case.calls), "pid": os.getpid()}))
asyncio.run(main())
'''
    return [sys.executable, "-c", script, str(Path(__file__).resolve()), str(root), crash or "", str(int(later_wait)),
            json.dumps(options or {})]


@pytest.mark.asyncio
async def test_time_exhausted_second_amendment_never_replays_completed_boundary_or_clears_unknown(tmp_path, monkeypatch):
    case = await _time_exhausted_case(tmp_path, monkeypatch)
    case.stopping[0], case.stop_index[0], case.clock_advance[0] = True, 2, 4.0
    first_command = {**case.amendment, "new_total_timeout_s": 4.0}
    failed = await case.build().continue_time_exhausted("time-exhausted", case.payload, goal=case.goal,
                                                       amendment=first_command)
    assert failed.kind == "executed" and failed.run_result.status == "failed", failed
    old_fact = failed.run_result.usage.terminal_uncertainties[0]
    latest, snapshot = CompiledProgressJournal(case.engine.checkpoint_store).load_snapshot(case.handle.run_id)
    assert latest.data["fanout_progress"]["units"]["phase"] == "completed"
    assert snapshot.active_elapsed_s == snapshot.run_timeout_s == 4.0
    case.stopping[0] = False
    command = {"event_id": "second-explicit-amendment", "source_wait_id": failed.wait_id,
               "source_event_id": first_command["event_id"], "expected_timeout_s": 4.0,
               "new_total_timeout_s": 6.0, "reason": "Finish downstream after the accepted collection"}
    reused = await case.build().continue_time_exhausted("time-exhausted", case.payload, goal=case.goal,
                                                        amendment={**command, "source_wait_id": case.handle.wait_id})
    assert reused.kind == "rejected"
    finished = await case.build().continue_time_exhausted("time-exhausted", case.payload, goal=case.goal, amendment=command)
    assert finished.kind == "executed" and finished.run_result.status == "completed", finished
    assert old_fact in finished.run_result.usage.terminal_uncertainties
    assert finished.run_result.usage.worker_call_count == 4
    assert Counter(row["stage"] for row in _calls(tmp_path)) == Counter({"prepare": 1, "a": 1, "b": 1, "c": 1, "done": 1})
    latest, snapshot = CompiledProgressJournal(case.engine.checkpoint_store).load_snapshot(case.handle.run_id)
    assert latest.data["limits"]["timeout_s"] == snapshot.run_timeout_s == 6.0


@pytest.mark.asyncio
async def test_time_exhausted_observation_preserves_failed_segment_and_appends_new_one(tmp_path, monkeypatch):
    from ai_workflow_viewer import FileEventSource

    case = await _time_exhausted_case(tmp_path, monkeypatch, observation=True)
    path = Path(case.failed.run_result.observation_bundle_path)
    old = {str(item.relative_to(path)): item.read_bytes() for item in path.rglob("*") if item.is_file()}
    finished = await case.build().continue_time_exhausted("time-exhausted", case.payload, goal=case.goal,
                                                         amendment=case.amendment)
    assert finished.kind == "executed" and finished.run_result.status == "completed", finished
    assert old == {str(item.relative_to(path)): item.read_bytes() for item in path.rglob("*") if item.is_file()}
    group = FileEventSource(tmp_path / "observation").read_group(case.handle.run_id)
    assert [segment.segment_index for segment in group.segments] == [0, 1, 2]
    assert [segment.status for segment in group.segments] == ["requires_user_input", "failed", "completed"]
    assert group.status == "completed"


@pytest.mark.asyncio
async def test_time_exhausted_actual_old_wheel_refuses_shared_store_without_mutation(tmp_path, monkeypatch):
    wheel = Path(__file__).resolve().parents[3] / "infra/test-results/durable-continuation-20261016/release-published-v01214/ai_workflow_engine-0.12.14-py3-none-any.whl"
    if not wheel.exists():
        pytest.skip("actual0.12.14 wheel required in the release qualification gate")
    assert hashlib.sha256(wheel.read_bytes()).hexdigest() == "d9e9c3f4563f3da2090bd90b1b3d33f3a2fe223106e309ea0a9616ae3ce239b2"
    case = await _time_exhausted_case(tmp_path, monkeypatch)
    neighbor = await case.build().run("time-exhausted", case.payload, goal=case.goal.model_copy(update={
        "goal_id": "neighbor-goal", "metadata": {"run_id": "neighbor-run"},
    }))
    finished = await case.build().continue_time_exhausted("time-exhausted", case.payload, goal=case.goal,
                                                         amendment=case.amendment)
    assert finished.kind == "executed"
    before = {name: (tmp_path / name).read_bytes() for name in ("coordinator.json", "progress.jsonl")}
    script = r'''
import asyncio, json, sys
from datetime import datetime, timezone
sys.path.insert(0, sys.argv[1])
import ai_workflow_engine
assert ai_workflow_engine.__version__ == "0.12.14"
coordinator = ai_workflow_engine.FileWaitCoordinator(sys.argv[2], clock=lambda: datetime(2026, 10, 16, tzinfo=timezone.utc))
async def main():
    for identity in sys.argv[3:]:
        try:
            await coordinator.get(identity)
        except ValueError as error:
            assert "time_recovery" in str(error), str(error)
        else:
            raise AssertionError("old reader accepted the recovery-bearing shared store")
    assert (await coordinator.health()).integrity_errors == 1
    print("OLD_READER_REFUSED_SUCCESSOR_AND_NEIGHBOR")
asyncio.run(main())
'''
    old = subprocess.run([sys.executable, "-c", script, str(wheel), str(tmp_path), finished.wait_id,
                          neighbor.wait_handle.wait_id], capture_output=True, text=True, timeout=_CHILD_TIMEOUT_S)
    assert old.returncode == 0, old.stdout + old.stderr
    assert "OLD_READER_REFUSED_SUCCESSOR_AND_NEIGHBOR" in old.stdout
    assert before == {name: (tmp_path / name).read_bytes() for name in before}
    coordinator = case.build().executor.wait_runtime.coordinator
    assert (await coordinator.get(neighbor.wait_handle.wait_id)).status == "pending"
    claimed = await coordinator.claim_event(neighbor.wait_handle.wait_id,
        WaitEvent(kind="signal", event_id="new-reader-neighbor", payload="yes"),
        registration_id=neighbor.wait_handle.registration_id, lease_until=_NOW + timedelta(seconds=60))
    assert claimed.kind == "claimed"


@pytest.mark.asyncio
@pytest.mark.parametrize("crash,expected", [("registration", 61), ("accepted-third", 62)])
async def test_time_exhausted_public_command_recovers_real_process_loss(tmp_path, monkeypatch, crash, expected):
    await _time_exhausted_case(tmp_path, monkeypatch)
    stopped = subprocess.run(_time_recovery_child(tmp_path, crash=crash), capture_output=True, text=True, timeout=_CHILD_TIMEOUT_S)
    assert stopped.returncode == expected, stopped.stdout + stopped.stderr
    (tmp_path / "now.txt").write_text((_NOW + timedelta(seconds=301)).isoformat())
    recovered = subprocess.run(_time_recovery_child(tmp_path), capture_output=True, text=True, timeout=_CHILD_TIMEOUT_S)
    assert recovered.returncode == 0, recovered.stdout + recovered.stderr
    result = json.loads(recovered.stdout.splitlines()[-1])
    assert result["status"] == "completed" and result["output"]["complete"]
    cold = subprocess.run(_time_recovery_child(tmp_path), capture_output=True, text=True, timeout=_CHILD_TIMEOUT_S)
    assert cold.returncode == 0, cold.stdout + cold.stderr
    duplicate = json.loads(cold.stdout.splitlines()[-1])
    assert duplicate["kind"] == "duplicate" and duplicate["result_sha"] == result["result_sha"]
    assert Counter(row["stage"] for row in _calls(tmp_path)) == Counter({"prepare": 1, "a": 1, "b": 1, "c": 1, "done": 1})


# ======================================================================================
# R1114 T6: a declared bounded loop outgrows the old shape-only graph guard ACROSS a real
# cold OS-process/store reopening, through both continuation doors (Continue, delivery).
# ======================================================================================

# Continue runs units + 41 spin + 41 spin_gate + done = 84 graph steps > 25 + 7 * 5 = 60 today.
_SPIN = 40


@pytest.mark.asyncio
async def test_cold_continue_runs_a_declared_loop_past_the_old_guard_without_replay(tmp_path, monkeypatch):
    """R1114 T6 (time-exhausted Continue): the paused run's unfinished work includes a declared
    40-traversal loop. A cold OS process reopens the store and continues to the declared escape
    without replaying accepted units; a second cold Continue is a pure duplicate."""
    # The existing timed-cost window (30s, amended to 120s) keeps 84 checkpointed steps clear of
    # the REAL wall failsafe on a slow host. It also makes the in-process preparation wait out
    # that real ~30s window (about 28s observed) instead of ~1.5s with the default 2s window.
    shape = {"spin": _SPIN, "timed_cost_fixture": True}
    await _time_exhausted_case(tmp_path, monkeypatch, **shape)
    command = _time_recovery_child(tmp_path, options={"case": shape})
    cold = subprocess.run(command, capture_output=True, text=True, timeout=_CHILD_TIMEOUT_S)
    assert cold.returncode == 0, cold.stdout + cold.stderr
    result = json.loads(cold.stdout.splitlines()[-1])
    assert result["status"] == "completed", result
    assert result["output"]["complete"] and result["pid"] != os.getpid()
    expected = Counter({"prepare": 1, "a": 1, "b": 1, "c": 1, "spin": _SPIN + 1, "done": 1})
    assert Counter(row["stage"] for row in _calls(tmp_path)) == expected

    again = subprocess.run(command, capture_output=True, text=True, timeout=_CHILD_TIMEOUT_S)
    assert again.returncode == 0, again.stdout + again.stderr
    duplicate = json.loads(again.stdout.splitlines()[-1])
    assert duplicate["kind"] == "duplicate" and duplicate["result_sha"] == result["result_sha"]
    assert Counter(row["stage"] for row in _calls(tmp_path)) == expected


# After the cold delivery: door + 56 draft + 56 gate + finish = 114 graph steps > 25 + 4 * 5 = 45.
_LOOP_ROUNDS, _LOOP_PAUSE = 60, 5


def _bounded_door_loop_process(root, phase):
    """ONE cold OS process over the reopened file store (R1114 T6, durable delivery):
    draft -> gate {again: draft (60, escape done), pause: door (1), done: finish}, and the
    durable door's answer loops back to draft. The guard reads the persisted effect log, so
    every process decides the same way: pause once after 5 gated rounds, otherwise again."""
    program = r'''
import asyncio, json, sys
from datetime import datetime, timezone
from pathlib import Path
from pydantic import BaseModel
from ai_workflow_engine import (
    DurableWaitPolicy, FileWaitCoordinator, JsonlCheckpointStore, WaitEvent, WaitHandle,
    WorkflowBuilder, WorkflowEngineBuilder, WorkflowGoal,
)
from ai_workflow_engine.workflow import Transition, WorkflowDefinition
root, phase, rounds, pause_after = Path(sys.argv[1]), sys.argv[2], int(sys.argv[3]), int(sys.argv[4])
now = lambda: datetime(2026, 11, 14, 12, tzinfo=timezone.utc)
coordinator = FileWaitCoordinator(root, clock=now)
builder = WorkflowEngineBuilder().with_wait_coordinator(coordinator, clock=now)
builder.with_checkpoint_store(coordinator.checkpoint_store(JsonlCheckpointStore(root / "progress.jsonl")))
def effects():
    path = root / "effects.jsonl"
    return [json.loads(row) for row in path.read_text().splitlines()] if path.exists() else []
def record(name):
    with (root / "effects.jsonl").open("a") as output:
        output.write(json.dumps(name) + "\n")
class Gate(BaseModel):
    status: str
def draft(context, payload):
    record("draft")
    return {"draft": effects().count("draft")}
def door(context, payload):
    record("door")
    return Gate(status="answered" if context.metadata.get("resume_event") else "pending")
def gate(payload):
    seen = effects()
    return "pause" if seen.count("draft") == pause_after + 1 and "door" not in seen else "again"
def finish(context, payload):
    record("finish")
    return {"finished": True}
builder.register_capability("draft", draft, kind="deterministic")
builder.register_capability("door", door, kind="human")
builder.register_capability("finish", finish, kind="deterministic")
builder.register_guard("gate", gate)
built = (WorkflowBuilder("bounded-door-loop").step("draft")
    .branch("gate", {"again": "draft", "pause": "door", "done": "finish"},
            bounds={"again": rounds, "pause": 1}, exhausted={"again": "done"})
    .wait("door", wait_policy=DurableWaitPolicy(timeout_s=600), timeout_to="finish")
    .step("finish").build())
raw = built.model_dump()  # the builder cannot declare a back edge: the answer re-enters at draft
raw["transitions"].append(Transition(source="door", target="draft").model_dump())
definition = WorkflowDefinition.model_validate(raw)
assert definition.validate_graph() == [], definition.validate_graph()
builder.register_workflow(definition)
engine = builder.build()
async def main():
    if phase in {"deliver", "duplicate"}:
        handle = WaitHandle.model_validate_json((root / "handle.json").read_text())
        outcome = await engine.deliver_wait_event(
            handle, WaitEvent(kind="signal", event_id="door-answer", payload={"continue": True}))
        data = json.loads(outcome.model_dump_json())
        if getattr(outcome, "run_result", None) is not None:
            data["run_result"] = outcome.run_result.export_full()
        print(json.dumps(data))
        return
    result = await engine.run("bounded-door-loop", {"seed": 1}, goal=WorkflowGoal(
        goal_id="bounded-door-loop", workflow_type="bounded-door-loop",
        objective="pause once inside a declared bounded loop", metadata={"run_id": root.name}))
    if result.wait_handle is not None:
        (root / "handle.json").write_text(result.wait_handle.model_dump_json())
    print(json.dumps({"status": result.status, "error": result.error}))
asyncio.run(main())
'''
    return subprocess.run([sys.executable, "-c", program, str(root), phase, str(_LOOP_ROUNDS), str(_LOOP_PAUSE)],
                          capture_output=True, text=True, timeout=_CHILD_TIMEOUT_S)


def test_cold_delivery_resumes_a_declared_loop_past_the_old_guard_with_consumed_counts(tmp_path):
    """R1114 T6 (durable delivery): 5 gated rounds run, then the door pauses. A cold process
    reopens the store and delivers: the restored count keeps the declared total at 60 (not
    5 + 60) while the remaining work alone outgrows the old guard; a duplicate replays nothing."""
    started = _bounded_door_loop_process(tmp_path, "run")
    assert started.returncode == 0, started.stdout + started.stderr
    assert json.loads(started.stdout.splitlines()[-1])["status"] == "requires_user_input"
    handle = WaitHandle.model_validate_json((tmp_path / "handle.json").read_text())
    journal = CompiledProgressJournal(JsonlCheckpointStore(tmp_path / "progress.jsonl"))
    _saved, snapshot = journal.load_snapshot(handle.run_id)
    assert snapshot.transition_counts == {"gate|again": _LOOP_PAUSE, "gate|pause": 1}

    delivered = _bounded_door_loop_process(tmp_path, "deliver")
    assert delivered.returncode == 0, delivered.stdout + delivered.stderr
    outcome = json.loads(delivered.stdout.splitlines()[-1])
    assert outcome["kind"] == "executed", outcome
    assert outcome["run_result"]["status"] == "completed", outcome["run_result"].get("error")

    duplicate = _bounded_door_loop_process(tmp_path, "duplicate")
    assert duplicate.returncode == 0, duplicate.stdout + duplicate.stderr
    assert json.loads(duplicate.stdout.splitlines()[-1])["kind"] in {"duplicate", "terminal"}
    effects = [json.loads(row) for row in (tmp_path / "effects.jsonl").read_text().splitlines()]
    # 1 + 5 gated rounds before the pause, 1 after the answer, then the remaining 55 of 60.
    assert Counter(effects) == {"draft": _LOOP_ROUNDS + 2, "door": 2, "finish": 1}


# ======================================================================================
# G1 (agreed P2 9a1b84c1 + A2 3e76cc30; D0750 origin): explicit public adoption of a saved
# engine-v0.12.x run whose time-recovery child was never exposed. Each fixture is the REAL old
# writer's output, generated once by that writer's own fixture code (see the opt-in generator):
# .16 is the ORIGINAL run's writer (RUN149), .18 the COPY writer (D0750).
# ======================================================================================

_G1_FIXTURES = Path(__file__).parent / "fixtures"
# The .18 run input carries every character class the registered entry's outer-string wire
# escapes (.16's fixture helper has no state_tail parameter).
_G1_TAIL = '"\\é\U0001F600\x01\n'
_G1_WRITERS = {
    "6832df92": {"commit": "6832df92a96d693c37d05159f74f212328ec4240", "engine": "0.12.16", "tail": None},
    "fbfab1e": {"commit": "fbfab1e048ce2eda55b6d2c392b477ca502aa53d", "engine": "0.12.18", "tail": _G1_TAIL},
}
# The child crash each oracle SHAPE records, per writer: ``time_recovery`` = the child committed the
# third accepted unit (a child-owned head); ``fresh_edge`` = the child died BEFORE committing any
# progress (the head is still the parent's terminal progress), with each writer's own crash point.
# The ``human_*`` shapes run the generator's human flow first (``_G1_GENERATE``): the time command's
# source is then the ``followup`` gate wait, and its fresh-edge child dies the same way.
# ``chain_unanswered`` is the old suites' OWN two-amendment flow (the first ask exhausts inside the
# time child's run; amendment 2's source is that failed time child), then the same crash.
# ``child_unfinished_after`` (D1730) is the consumer's collection shape: the fanout routes to ONE wait
# door; the time child's OWN delivery interrupts the unfinished third unit (output-free technical
# failure), commits its paused door ``after`` row and the process exits before any registration.
_G1_SHAPES = {
    "time_recovery": {"6832df92": ("accepted-third", 62, "claimed"), "fbfab1e": ("accepted-third", 62, "claimed")},
    "fresh_edge": {"6832df92": ("registration", 61, "pending"), "fbfab1e": ("claim", 63, "claimed")},
    "human_unanswered": {"6832df92": ("registration", 61, "pending"), "fbfab1e": ("claim", 63, "claimed")},
    "human_completed_after": {"6832df92": ("registration", 61, "pending"), "fbfab1e": ("claim", 63, "claimed")},
    "chain_unanswered": {"6832df92": ("registration", 61, "pending"), "fbfab1e": ("claim", 63, "claimed")},
    "child_unfinished_after": {"6832df92": ("door", 65, "claimed"), "fbfab1e": ("door", 65, "claimed")},
}
_G1_GENERATE = r'''
import asyncio, importlib.util, json, os, sys
from pathlib import Path
old, root, tail, crash = Path(sys.argv[1]), Path(sys.argv[2]), json.loads(sys.argv[3]), sys.argv[4]
flow = sys.argv[5] if len(sys.argv) > 5 else "edge"
gated = flow.startswith(("human_", "chain_"))
state = {"state_bytes": 8, **({} if tail is None else {"state_tail": tail}), **({"later_wait": True} if gated else {})}
import ai_workflow_engine
from ai_workflow_engine import WaitEvent
assert Path(ai_workflow_engine.__file__).resolve().is_relative_to(old.resolve()), ai_workflow_engine.__file__
spec = importlib.util.spec_from_file_location("legacy_writer_fixture", old / "tests" / "test_durable_continuation.py")
fixture = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = fixture
spec.loader.exec_module(fixture)
import pytest
def facts():
    head = json.loads((root / "progress.jsonl").read_text().splitlines()[-1])["data"]
    command = json.loads((root / "time-case.json").read_text())["amendment"]
    source = json.loads((root / "coordinator.json").read_text())["records"].get(command["source_wait_id"]) or {}
    units = (head.get("fanout_progress") or {}).get("units") or {}
    return {"command": command, "source": {key: source.get(key) for key in ("status", "failure_kind", "version")},
            "cursor": head["cursor"], "owner": {key: head["delivery"].get(key) for key in ("wait_id", "event_id")},
            "timeout_s": head["limits"].get("timeout_s"), "active_elapsed_s": head["machine"]["active_elapsed_s"],
            "node_status": head["machine"]["node_status"].get(head["cursor"]["node_id"]),
            "units": {"phase": units.get("phase"), "accepted": sorted(units.get("accepted") or {})}}
def door(patch):
    # The consumer's own collection shape (append_native_collection): an unfinished fanout routes to
    # ONE wait door whose answer loops back. Declared through the writer's public builder (its
    # workflow.py is byte-equal to the current one, so the definition digest binds both sides).
    class DoorBuilder(fixture.WorkflowBuilder):
        def step(self, node_id, *args, **kwargs):
            if node_id == "done":
                self.branch("units_route", {"ready": "done", "pending": "units_wait"}, decider="units_route")
                self.wait("units_wait", capability="units_pause", wait_policy=fixture.DurableWaitPolicy(timeout_s=600),
                          timeout_to="expired")
                self.branch("units_continue", {"continue": "units"}, decider="units_continue", bounds={"continue": 3})
            return super().step(node_id, *args, **kwargs)
    # Deciders are ASYNC like every handler of this finite-window case: the writer refuses a
    # synchronous (uninterruptible) handler under a finite run window before it runs (d1745-gen-1817).
    async def route(_context, payload):
        ids = [item.get("id") if isinstance(item, dict) else None for item in payload] if isinstance(payload, list) else None
        return "ready" if ids == ["a", "b", "c"] else "pending"
    async def proceed(_context, _payload):
        return "continue"
    # The door's own gate (the writer's native-plan ``pause`` shape): a wait has no input_key, so it
    # receives the collection's LIST output, which the dict-typed admission gate refuses (d1745-gen-1833).
    async def pause(context, _payload):
        return fixture._Gate(status="answered" if context.metadata.get("resume_event") else "pending", data={})
    register = fixture.WorkflowEngineBuilder.register_workflow
    def with_deciders(builder, definition, *args, **kwargs):
        for name, handler in {"units_route": route, "units_continue": proceed, "units_pause": pause}.items():
            builder.register_capability_spec(fixture.CapabilitySpec(
                name=name, kind="deterministic", recovery="safe_retry", metadata={"revision": "v1"}), handler)
        return register(builder, definition, *args, **kwargs)
    fixture.WorkflowBuilder = DoorBuilder
    patch.setattr(fixture.WorkflowEngineBuilder, "register_workflow", with_deciders)
def interrupted(patch):
    # The writer's OWN interruption doubles (its native-plan tests): an output-free technical failure
    # of the unfinished third unit, and an item gate that interrupts unaccepted work.
    register = fixture.WorkflowEngineBuilder.register_capability_spec
    def doubled(builder, spec, handler, *args, **kwargs):
        inner = handler
        if spec.name == "collect":
            async def handler(context, payload):
                if payload == "c":
                    return fixture.CapabilityResult(status="failed", error="temporary technical refusal")
                return await inner(context, payload)
        elif spec.name == "accept":
            async def handler(context, payload):
                return "interrupt" if payload["result"]["status"] != "accepted" else await inner(context, payload)
        return register(builder, spec, handler, *args, **kwargs)
    patch.setattr(fixture.WorkflowEngineBuilder, "register_capability_spec", doubled)
    class PausedDoorStop(fixture.JsonlCheckpointStore):
        def save(self, checkpoint):
            super().save(checkpoint)
            if (checkpoint.data.get("time_recovery")
                    and checkpoint.data["cursor"] == {"node_id": "units_wait", "position": "after"}
                    and checkpoint.data["machine"]["node_status"].get("units_wait") == "requires_user_input"):
                os._exit(65)  # the time child's OWN delivery committed its PAUSED door; no registration ran
    fixture.JsonlCheckpointStore = PausedDoorStop
async def chain(case):
    # The old suites' own two-amendment flow (test_time_exhausted_amendment_cannot_answer_an_unanswered_human_wait).
    case.stopping[0], case.stop_index[0], case.stop_node[0], case.clock_advance[0] = True, -1, "followup", 4.0
    first = {**case.amendment, "new_total_timeout_s": 4.0}
    failed = await case.build().continue_time_exhausted("time-exhausted", case.payload, goal=case.goal, amendment=first)
    assert failed.run_result.status == "failed", failed
    case.stopping[0] = False
    return {"event_id": "time-only-not-an-answer", "source_wait_id": failed.wait_id, "source_event_id": first["event_id"],
            "expected_timeout_s": 4.0, "new_total_timeout_s": 6.0, "reason": "More time is not a domain answer"}
async def human(case):
    # The fixture's followup clock hook fires only when the gate's INPUT carries ``complete``; a resumed
    # gate's input is its own previous envelope, so that envelope carries the same flag (test double only).
    class CompleteGate(fixture._Gate):
        complete: bool = True
    fixture._Gate = CompleteGate
    first = await case.build().continue_time_exhausted("time-exhausted", case.payload, goal=case.goal, amendment=case.amendment)
    assert first.run_result.status == "requires_user_input", first
    gate = first.run_result.wait_handle
    assert gate.suspended_node == "followup", gate
    case.stopping[0], case.stop_index[0], case.stop_node[0], case.clock_advance[0] = True, -1, "followup", 10.0
    answer, event_id = (None, "no-answer") if flow == "human_unanswered" else ("yes", "real-answer")
    failed = await case.build().deliver_wait_event(gate, WaitEvent(kind="signal", event_id=event_id, payload=answer))
    assert failed.run_result.status == "failed", failed
    case.stopping[0] = False
    return {"event_id": "time-after-" + flow, "source_wait_id": gate.wait_id, "source_event_id": event_id,
            "expected_timeout_s": case.amendment["new_total_timeout_s"], "new_total_timeout_s": 30.0,
            "reason": "More time is not a domain answer"}
async def main():
    patch = pytest.MonkeyPatch()
    if flow == "door":
        door(patch)
    if crash == "prepare":
        case = await fixture._time_exhausted_case(root, patch, **state)
        if gated:
            command = await (chain(case) if flow == "chain_unanswered" else human(case))
            (root / "time-case.json").write_text(json.dumps({"amendment": command}))
            print("G1FACTS=" + json.dumps(facts()), flush=True)
        return
    if flow == "door":
        interrupted(patch)
    case = await fixture._time_exhausted_case(root, patch, prepared=False, crash=crash, **state)
    outcome = await case.build().continue_time_exhausted("time-exhausted", case.payload, goal=case.goal, amendment=case.amendment)
    print("G1OUTCOME=" + json.dumps({key: getattr(outcome, key, None) for key in
                                     ("kind", "refusal_reason", "detail", "wait_id", "wait_status", "attempt")}, default=str), flush=True)
    print("G1FACTS=" + json.dumps(facts()), flush=True)
    sys.exit(64)  # the shape's crash point was not reached: the public outcome above says why
asyncio.run(main())
'''


@pytest.mark.parametrize("shape", sorted(_G1_SHAPES))
@pytest.mark.parametrize("writer", sorted(_G1_WRITERS))
def test_g1_generate_legacy_saved_child_fixture(tmp_path, request, writer, shape):
    """G1 independent old-wire oracle per WRITER, generated ONCE (opt-in; select it explicitly
    through ./test.sh).

    The operator first extracts that writer's tree read-only from Git history into
    ``infra/test-results/legacy-<writer>/`` (``git archive``; nothing is installed or committed
    as source). Fresh processes whose import path holds ONLY that tree run the writer's OWN
    fixture code: the prepared time-exhausted run, then the public ``continue_time_exhausted``
    child that dies (exit 62) after committing the third accepted unit (``time_recovery``), or the
    shape's own fresh-edge crash; ``human_*`` shapes first run the generator's human flow, and
    ``child_unfinished_after`` declares the wait door in BOTH processes and dies (exit 65) after the
    child commits its paused door. The output (store + PROVENANCE.json) becomes the static fixture;
    tests never run old code."""
    import shutil
    from importlib import metadata

    selected = any("test_g1_generate_legacy_saved_child_fixture" in str(arg)
                   for arg in request.config.invocation_params.args)
    if not selected:
        pytest.skip("select the G1 legacy fixture generator explicitly through ./test.sh")
    spec = _G1_WRITERS[writer]
    repo = Path(__file__).resolve().parents[3]
    old = repo / f"infra/test-results/legacy-{writer}/packages/ai_workflow_engine"
    assert (old / "ai_workflow_engine" / "__init__.py").is_file(), f"extract {writer} into infra/test-results/legacy-{writer} first"
    crash, exit_code, child_status = _G1_SHAPES[shape][writer]
    flow = "door" if shape == "child_unfinished_after" else shape if shape.startswith(("human_", "chain_")) else "edge"
    # A changed generator never reuses an attempted output: flow shapes carry the script's own sha.
    suffix = {"time_recovery": "", "fresh_edge": "-fresh_edge"}.get(
        shape, f"-{shape}-g{hashlib.sha256(_G1_GENERATE.encode()).hexdigest()[:8]}")
    out = repo / f"infra/test-results/legacy-{writer}{suffix}-out"
    out.mkdir(parents=True, exist_ok=False)  # one generation; never overwrite a recorded oracle
    root = out / "store"
    root.mkdir()
    env = {**os.environ, "PYTHONPATH": str(old)}
    for crash, expected in (("prepare", 0), (crash, exit_code)):
        run = subprocess.run([sys.executable, "-c", _G1_GENERATE, str(old), str(root), json.dumps(spec["tail"]), crash, flow],
                             env=env, cwd=tmp_path, capture_output=True, text=True, timeout=120)
        (out / f"{crash}.log").write_text(run.stdout + run.stderr)
        assert run.returncode == expected, (crash, run.stdout[-4000:], run.stderr[-8000:])
    (root / "now.txt").write_text((_NOW + timedelta(seconds=301)).isoformat())  # the claimant's lease has expired
    amendment = json.loads((root / "time-case.json").read_text())["amendment"]
    control = json.loads((root / "coordinator.json").read_text())
    head = json.loads((root / "progress.jsonl").read_text().splitlines()[-1])
    child = next(record for record in control["records"].values()
                 if (record.get("time_recovery") or {}).get("amendment", {}).get("event_id") == amendment["event_id"])
    files = {str(path.relative_to(root)): hashlib.sha256(path.read_bytes()).hexdigest()
             for path in sorted(root.rglob("*")) if path.is_file()}
    provenance = {
        "writer": {"commit": spec["commit"], "engine": spec["engine"],
                   "tests_sha256": hashlib.sha256((old / "tests/test_durable_continuation.py").read_bytes()).hexdigest(),
                   "engine_init_sha256": hashlib.sha256((old / "ai_workflow_engine/__init__.py").read_bytes()).hexdigest(),
                   "generator_sha256": hashlib.sha256(_G1_GENERATE.encode()).hexdigest(),
                   "python": sys.version.split()[0], "pydantic": metadata.version("pydantic")},
        "amendment": amendment, "tail": spec["tail"],
        "head": {"step_index": head["step_index"], "content_sha256": head["metadata"]["content_sha256"],
                 "schema_version": head["data"]["schema_version"], "cursor": head["data"]["cursor"],
                 "node_status": head["data"]["machine"]["node_status"].get(head["data"]["cursor"]["node_id"]),
                 "owner": (head["data"].get("delivery") or {}).get("wait_id")},
        "units": {"phase": ((head["data"].get("fanout_progress") or {}).get("units") or {}).get("phase"),
                  "accepted": sorted(((head["data"].get("fanout_progress") or {}).get("units") or {}).get("accepted") or {})},
        "entry": {"wait_id": amendment["source_wait_id"], **control["snapshots"][amendment["source_wait_id"]]},
        "child": {key: child[key] for key in ("wait_id", "status", "version", "resume_attempts")},
        "files": files,
    }
    (out / "PROVENANCE.json").write_text(json.dumps(provenance, indent=2, sort_keys=True) + "\n")
    assert provenance["head"]["schema_version"] == "compiled-progress-v2" and provenance["child"]["status"] == child_status
    node = {"edge": "units", "door": "units_wait"}.get(flow, "followup")
    assert provenance["head"]["cursor"] == {"node_id": node, "position": "after"}
    if flow in {"human_unanswered", "chain_unanswered", "door"}:
        assert provenance["head"]["node_status"] == "requires_user_input", provenance["head"]
    elif flow == "human_completed_after":
        assert provenance["head"]["node_status"] in {"accepted", "completed"}, provenance["head"]
    if flow == "door":  # CHILD-owned paused door over unfinished collection with accepted units kept
        assert provenance["head"]["owner"] == provenance["child"]["wait_id"], provenance["head"]
        assert provenance["units"] == {"phase": "interrupted", "accepted": ["0", "1"]}, provenance["units"]
        assert not [record["wait_id"] for record in control["records"].values()
                    if record.get("suspended_node") == "units_wait"], "the paused door was registered"
    shutil.rmtree(tmp_path, ignore_errors=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("writer", sorted(_G1_WRITERS))
async def test_g1_public_handleless_adoption_continues_a_real_saved_child(tmp_path, monkeypatch, writer):
    """G1 F1, per writer (.16 original, .18 COPY): ONLY public inputs, fresh engines, the real old store (entry W0 differs from the
    later child-owned head; recovery child W1 claimed then lost; retained unknown usage).

    Head read -> adopt -> lost reply/SQL save -> same-command retry returns the SAME receipt ->
    the cold ORIGINAL saved command refuses strictly without consent, then with fixture-only
    exact consent executes ONE pending effect, redispatches no accepted unit, keeps accounting/
    history, and the receipt's full handle is the duplicate-equivalent explicit door."""
    import shutil

    from ai_workflow_engine import TimeExhaustionAmendment

    fixture = _G1_FIXTURES / f"legacy_{writer}_time_recovery"
    provenance = json.loads((fixture / "PROVENANCE.json").read_text())
    assert provenance["writer"]["commit"] == _G1_WRITERS[writer]["commit"]
    root = tmp_path / "store"
    shutil.copytree(fixture / "store", root)
    assert {str(path.relative_to(root)): hashlib.sha256(path.read_bytes()).hexdigest()
            for path in sorted(root.rglob("*")) if path.is_file()} == provenance["files"]  # the exact old bytes
    case = await _time_exhausted_case(root, monkeypatch, prepared=False, state_bytes=8,
                                      state_tail=_G1_WRITERS[writer]["tail"] or "")
    request = dict(goal=case.goal, amendment=case.amendment)
    assert case.amendment == provenance["amendment"]

    # Current-only: the unchanged saved command cannot run old state, and nothing executes.
    old = await case.build().continue_time_exhausted("time-exhausted", case.payload, **request)
    assert old.kind == "rejected" and old.refusal_reason == "progress_unavailable", old
    source = await case.build().saved_run_adoption_source("time-exhausted", case.payload, **request)
    pair = dict(source_revision=source.source_revision, source_digest=source.source_digest)
    assert pair == {"source_revision": provenance["head"]["step_index"], "source_digest": provenance["head"]["content_sha256"]}
    receipt = await case.build().adopt_saved_run("time-exhausted", case.payload, **request, **pair)
    # Lost reply / lost SQL save: a fresh engine, the ORIGINAL pair, the SAME engine-issued receipt.
    assert await case.build().adopt_saved_run("time-exhausted", case.payload, **request, **pair) == receipt
    entry = receipt.command.source.entry
    assert entry.digest == provenance["entry"]["digest"]  # the old outer-string wire, independently recorded
    assert entry.registration_revision != receipt.command.source.journal_head  # entry is not the later head
    assert receipt.command.source.wait_id == provenance["child"]["wait_id"] != receipt.target.wait_id
    assert case.calls == Counter()

    # Retained unknown usage: strict refusal without consent, zero execution. The refusal reports
    # the PRESERVED historical attempt count and makes no NEW claim or control mutation.
    successor = await case.build().wait_coordinator.get(receipt.target.wait_id)
    strict = await case.build(max_estimated_usd=1.0).continue_time_exhausted("time-exhausted", case.payload, **request)
    assert strict.refusal_reason == "accounting_unknown", strict
    assert strict.attempt == provenance["child"]["resume_attempts"] == successor.resume_attempts
    assert await case.build().wait_coordinator.get(receipt.target.wait_id) == successor
    assert case.calls == Counter()
    # Fixture-only exact consent (never consent for the preserved audit): ONE pending effect runs.
    done = await case.build(max_estimated_usd=1.0).continue_time_exhausted(
        "time-exhausted", case.payload, **request, acknowledge_uncertainty=strict.accounting_uncertainty)
    assert done.kind == "executed" and done.run_result.status == "completed", done
    assert case.calls == Counter({"done": 1})  # zero accepted redispatch
    assert Counter(row["stage"] for row in _calls(root)) == Counter({"prepare": 1, "a": 1, "b": 1, "c": 1, "done": 1})
    assert done.run_result.usage.terminal_uncertainties  # unknown usage stays unknown
    # The receipt's full handle names the same accepted command: duplicate-equivalent, no second run.
    command = TimeExhaustionAmendment.model_validate(case.amendment)
    duplicate = await case.build().deliver_wait_event(
        receipt.target, WaitEvent(kind="signal", event_id=command.event_id, payload=command.model_dump(mode="json")))
    assert duplicate.kind == "duplicate", duplicate
    assert case.calls == Counter({"done": 1})


@pytest.mark.asyncio
@pytest.mark.parametrize("writer", sorted(_G1_WRITERS))
async def test_g1_adoption_reenters_a_fresh_edge_saved_child(tmp_path, monkeypatch, writer):
    """G1 fresh edge: the saved child died BEFORE committing progress (6832df92 ``registration``,
    fbfab1e ``claim``), so the head is still the parent's terminal progress, whose native round is
    UNFINISHED (a and b accepted). Adoption applies the child's first-delivery re-entry; the cold
    ORIGINAL command refuses strictly without consent, then with fixture-only exact consent
    dispatches ONLY the unaccepted unit c, redispatches no accepted unit and runs ``done`` once."""
    import shutil

    fixture = _G1_FIXTURES / f"legacy_{writer}_fresh_edge"
    provenance = json.loads((fixture / "PROVENANCE.json").read_text())
    assert provenance["writer"]["commit"] == _G1_WRITERS[writer]["commit"]
    assert provenance["child"]["status"] == _G1_SHAPES["fresh_edge"][writer][2]
    root = tmp_path / "store"
    shutil.copytree(fixture / "store", root)
    assert {str(path.relative_to(root)): hashlib.sha256(path.read_bytes()).hexdigest()
            for path in sorted(root.rglob("*")) if path.is_file()} == provenance["files"]
    case = await _time_exhausted_case(root, monkeypatch, prepared=False, state_bytes=8,
                                      state_tail=_G1_WRITERS[writer]["tail"] or "")
    request = dict(goal=case.goal, amendment=case.amendment)
    source = await case.build().saved_run_adoption_source("time-exhausted", case.payload, **request)
    pair = dict(source_revision=source.source_revision, source_digest=source.source_digest)
    receipt = await case.build().adopt_saved_run("time-exhausted", case.payload, **request, **pair)
    assert await case.build().adopt_saved_run("time-exhausted", case.payload, **request, **pair) == receipt
    assert receipt.command.source.entry.digest == provenance["entry"]["digest"]
    strict = await case.build(max_estimated_usd=1.0).continue_time_exhausted("time-exhausted", case.payload, **request)
    assert strict.refusal_reason == "accounting_unknown", strict
    assert case.calls == Counter()
    done = await case.build(max_estimated_usd=1.0).continue_time_exhausted(
        "time-exhausted", case.payload, **request, acknowledge_uncertainty=strict.accounting_uncertainty)
    assert done.kind == "executed" and done.run_result.status == "completed", done
    assert case.calls == Counter({"c": 1, "done": 1})  # only the unaccepted unit, then done
    assert Counter(row["stage"] for row in _calls(root)) == Counter({"prepare": 1, "a": 1, "b": 1, "c": 1, "done": 1})


async def _g1_adopted_human(tmp_path, monkeypatch, writer, shape):
    """Copy one human-shape legacy oracle, verify its exact bytes, adopt it (public, handleless)."""
    import shutil

    fixture = _G1_FIXTURES / f"legacy_{writer}_{shape}"
    provenance = json.loads((fixture / "PROVENANCE.json").read_text())
    assert provenance["writer"]["commit"] == _G1_WRITERS[writer]["commit"]
    assert provenance["head"]["cursor"] == {"node_id": "followup", "position": "after"}
    root = tmp_path / "store"
    shutil.copytree(fixture / "store", root)
    assert {str(path.relative_to(root)): hashlib.sha256(path.read_bytes()).hexdigest()
            for path in sorted(root.rglob("*")) if path.is_file()} == provenance["files"]
    legacy_waits = set(json.loads((root / "coordinator.json").read_text())["records"])
    case = await _time_exhausted_case(root, monkeypatch, prepared=False, later_wait=True, state_bytes=8,
                                      state_tail=_G1_WRITERS[writer]["tail"] or "")
    request = dict(goal=case.goal, amendment=case.amendment)
    source = await case.build().saved_run_adoption_source("time-exhausted", case.payload, **request)
    pair = dict(source_revision=source.source_revision, source_digest=source.source_digest)
    receipt = await case.build().adopt_saved_run("time-exhausted", case.payload, **request, **pair)
    # Lost reply: a fresh engine with the ORIGINAL pair returns the SAME engine-issued receipt.
    assert await case.build().adopt_saved_run("time-exhausted", case.payload, **request, **pair) == receipt
    assert receipt.command.source.entry.digest == provenance["entry"]["digest"]
    assert receipt.command.source.wait_id == provenance["child"]["wait_id"]
    assert receipt.command.source.resume_attempts == provenance["child"]["resume_attempts"]
    return root, case, request, receipt, legacy_waits


@pytest.mark.asyncio
@pytest.mark.parametrize("writer", sorted(_G1_WRITERS))
async def test_g1_adopted_unfinished_human_asks_again_then_takes_a_real_answer(tmp_path, monkeypatch, writer):
    """G1 H1, unfinished adopted human: time ran out while the followup gate asked again, and the
    command's fresh-edge child died. The adopted command is control, never the gate's answer: W2
    re-enters the gate, which asks again under a NEW wait (no ``finish``); an ordinary real answer
    then completes the run."""
    root, case, request, receipt, legacy_waits = await _g1_adopted_human(tmp_path, monkeypatch, writer, "human_unanswered")
    waiting = await case.build().continue_time_exhausted("time-exhausted", case.payload, **request)
    assert waiting.kind == "executed" and waiting.run_result.status == "requires_user_input", waiting
    gate = waiting.run_result.wait_handle
    assert gate.suspended_node == "followup" and gate.wait_id not in legacy_waits | {receipt.target.wait_id}
    assert "finish" not in {row["stage"] for row in _calls(root)}
    answered = await case.build().deliver_wait_event(
        gate, WaitEvent(kind="signal", event_id="real-answer-after-adoption", payload="yes"))
    assert answered.kind == "executed" and answered.run_result.status == "completed", answered
    assert Counter(row["stage"] for row in _calls(root)) == Counter(
        {"prepare": 1, "a": 1, "b": 1, "c": 1, "done": 1, "finish": 1})


@pytest.mark.asyncio
async def test_g1_ordinary_human_gate_takes_an_amendment_shaped_payload_as_its_answer(tmp_path):
    """G1 A2b negative control: payload SHAPE is never authority. An ordinary, never adopted
    durable human gate with native progress receives a payload shaped exactly like a
    ``TimeExhaustionAmendment`` as its answer; only the committed adoption row (through this
    resume's own validated proof) makes a delivery control."""
    from ai_workflow_engine import (DurableWaitPolicy, FileWaitCoordinator, JsonlCheckpointStore,
                                    TimeExhaustionAmendment, WaitEvent, WorkflowBuilder,
                                    WorkflowEngineBuilder, WorkflowGoal)

    seen = []

    def gate(context, _payload):
        event = context.metadata.get("resume_event")
        if event is None:
            return _Gate(status="pending", data={})
        seen.append(event)
        return _Gate(status="answered", data={"answer": event})

    def finish(_context, payload):
        return payload

    coordinator = FileWaitCoordinator(tmp_path, clock=lambda: _clock(tmp_path))
    builder = WorkflowEngineBuilder().with_wait_coordinator(coordinator, clock=lambda: _clock(tmp_path))
    builder.with_checkpoint_store(coordinator.checkpoint_store(JsonlCheckpointStore(tmp_path / "progress.jsonl")))
    for name, handler in {"gate": gate, "finish": finish, "expired": finish}.items():
        builder.register_capability(name, handler)
    builder.register_workflow(WorkflowBuilder("ordinary-gate")
                              .wait("gate", wait_policy=DurableWaitPolicy(timeout_s=600), timeout_to="expired")
                              .step("finish").step("expired").build())
    engine = builder.build()
    paused = await engine.run("ordinary-gate", {"ask": "?"}, goal=WorkflowGoal(
        goal_id="ordinary-goal", workflow_type="ordinary-gate", objective="an ordinary durable gate",
        metadata={"run_id": "ordinary-run"}))
    assert paused.status == "requires_user_input", paused
    shaped = TimeExhaustionAmendment(
        event_id="looks-like-control", source_wait_id=paused.wait_handle.wait_id, source_event_id="none",
        expected_timeout_s=1.0, new_total_timeout_s=2.0, reason="shape only, never authority",
    ).model_dump(mode="json")
    done = await engine.deliver_wait_event(paused.wait_handle, WaitEvent(
        kind="signal", event_id="looks-like-control", payload=shaped))
    assert done.kind == "executed" and done.run_result.status == "completed", done
    assert seen == [shaped]  # delivered as the gate's answer, not suppressed


@pytest.mark.asyncio
@pytest.mark.parametrize("adapter", ["memory", "file"])
async def test_g1_registered_entry_resolves_a_deep_chain_to_its_body_owner(tmp_path, monkeypatch, adapter):
    """G1 C1 on BOTH adapters, current public flow: W0 (the original wait) -> W1 (time child,
    exhausted again at the followup gate's ask) -> W2 (time child of W1, exhausted again). Every
    hop's ``registered_entry`` is W0's exact entry (owner, registration, digest); a one-parent
    resolution would name W1. A forged parent receipt, a child body/reference that differs from
    its parent's, and a self-cycle each refuse."""
    import copy

    from ai_workflow_engine import InMemoryWaitCoordinator

    case = await _time_exhausted_case(tmp_path, monkeypatch, later_wait=True, adapter=adapter)
    case.stopping[0], case.stop_index[0], case.stop_node[0], case.clock_advance[0] = True, -1, "followup", 4.0
    first = {**case.amendment, "new_total_timeout_s": 4.0}
    one = await case.build().continue_time_exhausted("time-exhausted", case.payload, goal=case.goal, amendment=first)
    assert one.run_result.status == "failed", one
    second = {"event_id": "time-again", "source_wait_id": one.wait_id, "source_event_id": first["event_id"],
              "expected_timeout_s": 4.0, "new_total_timeout_s": 8.0, "reason": "More time is not a domain answer"}
    two = await case.build().continue_time_exhausted("time-exhausted", case.payload, goal=case.goal, amendment=second)
    assert two.run_result.status == "failed", two
    coordinator = case.build().wait_coordinator
    owner = case.amendment["source_wait_id"]
    entry = await coordinator.registered_entry(owner)
    assert entry["wait_id"] == owner
    for hop in (one.wait_id, two.wait_id):
        assert await coordinator.registered_entry(hop) == entry, hop

    async def refuses(mutate, wait_id):
        if adapter == "memory":
            state = copy.deepcopy(coordinator._state)
            mutate(state)
            probe = InMemoryWaitCoordinator(clock=lambda: _clock(tmp_path), shared_state=state)
            with pytest.raises(ValueError):
                await probe.registered_entry(wait_id)
            return
        path = tmp_path / "coordinator.json"
        original = path.read_bytes()
        state = json.loads(original)
        mutate(state)
        path.write_text(json.dumps(state))
        try:
            with pytest.raises(ValueError):
                await FileWaitCoordinator(tmp_path, clock=lambda: _clock(tmp_path)).registered_entry(wait_id)
        finally:
            path.write_bytes(original)

    def forged_receipt(state):
        receipt = state["receipts"][one.wait_id]
        state["receipts"][one.wait_id] = (receipt.model_copy(update={"registration_id": "reg-forged"})
                                          if adapter == "memory" else {**receipt, "registration_id": "reg-forged"})

    def foreign_body(state):
        body = state["snapshots"][two.wait_id]
        state["snapshots"][two.wait_id] = body + " " if adapter == "memory" else {**body, "digest": "0" * 64}

    def self_cycle(state):
        record, link = state["records"][one.wait_id], state["records"][two.wait_id]
        state["records"][one.wait_id] = (record.model_copy(update={"time_recovery": link.time_recovery})
                                         if adapter == "memory" else {**record, "time_recovery": link["time_recovery"]})

    await refuses(forged_receipt, two.wait_id)
    await refuses(foreign_body, two.wait_id)
    await refuses(self_cycle, one.wait_id)


@pytest.mark.asyncio
@pytest.mark.parametrize("writer", sorted(_G1_WRITERS))
async def test_g1_adopted_two_amendment_chain_asks_again_then_takes_a_real_answer(tmp_path, monkeypatch, writer):
    """G1 C1 + H1 on the old suites' OWN two-amendment flow: amendment 2's source is the FAILED time
    child of amendment 1 (its run exhausted at the followup gate's first ask), and amendment 2's
    child died before committing. The registered entry is the chain's immutable body owner (the
    original wait), while the command/child lineage stays amendment 2's. Adoption is handleless and
    idempotent; the cold original command re-enters the gate, which asks again under a NEW wait
    (control is never an answer); accepted work is not redispatched, unknown usage is retained, and
    a real answer then completes the run."""
    root, case, request, receipt, legacy_waits = await _g1_adopted_human(tmp_path, monkeypatch, writer, "chain_unanswered")
    provenance = json.loads((_G1_FIXTURES / f"legacy_{writer}_chain_unanswered" / "PROVENANCE.json").read_text())
    command = receipt.command.source
    assert command.entry.wait_id == provenance["entry"]["wait_id"] != command.amendment.source_wait_id
    waiting = await case.build().continue_time_exhausted("time-exhausted", case.payload, **request)
    assert waiting.kind == "executed" and waiting.run_result.status == "requires_user_input", waiting
    gate = waiting.run_result.wait_handle
    assert gate.suspended_node == "followup" and gate.wait_id not in legacy_waits | {receipt.target.wait_id}
    assert Counter(row["stage"] for row in _calls(root)) == Counter({"prepare": 1, "a": 1, "b": 1, "c": 1, "done": 1})
    answered = await case.build().deliver_wait_event(
        gate, WaitEvent(kind="signal", event_id="real-answer-after-chain-adoption", payload="yes"))
    assert answered.kind == "executed" and answered.run_result.status == "completed", answered
    assert answered.run_result.usage.terminal_uncertainties  # unknown usage stays unknown
    assert Counter(row["stage"] for row in _calls(root)) == Counter(
        {"prepare": 1, "a": 1, "b": 1, "c": 1, "done": 1, "finish": 1})


@pytest.mark.asyncio
@pytest.mark.parametrize("writer", sorted(_G1_WRITERS))
async def test_g1_adopted_completed_after_human_stays_completed(tmp_path, monkeypatch, writer):
    """G1 H1, completed-after adopted human: a real answer completed the followup gate and time ran
    out right after its commit; the command's fresh-edge child died. Adoption keeps that committed
    boundary: the gate is skipped without re-execution and only ``finish`` runs."""
    root, case, request, _receipt, _legacy = await _g1_adopted_human(tmp_path, monkeypatch, writer, "human_completed_after")
    done = await case.build().continue_time_exhausted("time-exhausted", case.payload, **request)
    assert done.kind == "executed" and done.run_result.status == "completed", done
    skips = {event.metadata.get("skip_reason") for event in done.run_result.trace
             if event.node == "followup" and event.phase == "node:execution:skip"}
    assert skips == {"resume_committed_after"}, skips
    assert Counter(row["stage"] for row in _calls(root)) == Counter(
        {"prepare": 1, "a": 1, "b": 1, "c": 1, "done": 1, "finish": 1})


@pytest.mark.asyncio
@pytest.mark.parametrize("writer", sorted(_G1_WRITERS))
async def test_g1_adopted_child_paused_door_asks_again_then_finishes_unfinished_work(tmp_path, monkeypatch, writer):
    """G1 D1730, the consumer's collection shape per writer: the time child's OWN delivery
    interrupted the unfinished third unit (output-free technical failure), routed to the ONE wait
    door, committed the door's paused ``after`` row and died before registering it (a, b accepted;
    c unfinished; usage unknown). Public source -> adopt -> lost reply -> the SAME receipt -> the
    cold ORIGINAL command refuses strictly without consent, then, in ONE cold OS process with
    fixture-only exact consent: the adopted command is control, never the door's answer, so the
    door asks again under a NEW ordinary full wait whose sealed identity is the registered one (no
    unit/done runs; attempts retained). The same command in another cold process is a duplicate.
    Each later real answer is first refused strictly with nothing changed, then acknowledged with
    ITS OWN fresh uncertainty: it re-enters the unfinished round, an output-free technical failure
    of c yields another valid ordinary door handle, and the next answer finishes with a and b
    never redispatched."""
    import shutil

    from ai_workflow_engine import TimeExhaustionAmendment
    from ai_workflow_engine.engine.capabilities import CapabilityRuntime

    fixture = _G1_FIXTURES / f"legacy_{writer}_child_unfinished_after"
    provenance = json.loads((fixture / "PROVENANCE.json").read_text())
    assert provenance["writer"]["commit"] == _G1_WRITERS[writer]["commit"]
    assert provenance["head"]["cursor"] == {"node_id": "units_wait", "position": "after"}
    assert provenance["head"]["node_status"] == "requires_user_input"
    assert provenance["head"]["owner"] == provenance["child"]["wait_id"]  # CHILD-owned, not a fresh edge
    assert provenance["units"] == {"phase": "interrupted", "accepted": ["0", "1"]}
    root = tmp_path / "store"
    shutil.copytree(fixture / "store", root)
    assert {str(path.relative_to(root)): hashlib.sha256(path.read_bytes()).hexdigest()
            for path in sorted(root.rglob("*")) if path.is_file()} == provenance["files"]
    legacy_waits = set(json.loads((root / "coordinator.json").read_text())["records"])
    invoked = []
    invoke = CapabilityRuntime.invoke

    async def spied(runtime, name, payload, context, **kwargs):  # invocation witness (names only)
        invoked.append(name)
        return await invoke(runtime, name, payload, context, **kwargs)

    monkeypatch.setattr(CapabilityRuntime, "invoke", spied)
    case = await _time_exhausted_case(root, monkeypatch, prepared=False, door=True, state_bytes=8,
                                      state_tail=_G1_WRITERS[writer]["tail"] or "")
    request = dict(goal=case.goal, amendment=case.amendment)
    assert case.amendment == provenance["amendment"]
    source = await case.build().saved_run_adoption_source("time-exhausted", case.payload, **request)
    pair = dict(source_revision=source.source_revision, source_digest=source.source_digest)
    assert pair == {"source_revision": provenance["head"]["step_index"], "source_digest": provenance["head"]["content_sha256"]}
    receipt = await case.build().adopt_saved_run("time-exhausted", case.payload, **request, **pair)
    # Lost reply / lost SQL save: a COLD OS process (then a fresh engine here) retries with the
    # ORIGINAL pair and receives the SAME engine-issued receipt; nothing runs.
    case_options = {"door": True, "state_bytes": 8, "state_tail": _G1_WRITERS[writer]["tail"] or ""}
    lost = subprocess.run(_time_recovery_child(root, options={"case": case_options, "operation": "adopt", "pair": pair}),
                          capture_output=True, text=True, timeout=_CHILD_TIMEOUT_S)
    assert lost.returncode == 0, lost.stdout[-4000:] + lost.stderr[-8000:]
    retried = json.loads(lost.stdout.splitlines()[-1])
    assert retried["receipt"] == receipt.model_dump(mode="json") and retried["pid"] != os.getpid(), retried
    assert retried["invoked"] == [] and retried["calls"] == {}, retried
    assert await case.build().adopt_saved_run("time-exhausted", case.payload, **request, **pair) == receipt
    assert receipt.command.source.entry.digest == provenance["entry"]["digest"]
    assert receipt.command.source.wait_id == provenance["child"]["wait_id"] != receipt.target.wait_id
    assert case.calls == Counter() and invoked == []

    def native():  # native-record witness: the latest committed row and its sealed pause identity
        latest, snapshot = CompiledProgressJournal(case.build().checkpoint_store).load_snapshot(receipt.target.run_id)
        return {"step": latest.step_index, "cursor": latest.data["cursor"],
                "owner": (latest.data.get("delivery") or {}).get("wait_id"),
                "sealed": snapshot.durable_wait_id, "suspended": snapshot.suspended_node}

    adopted = native()
    assert adopted["sealed"] == receipt.target.wait_id, adopted
    successor = await case.build().wait_coordinator.get(receipt.target.wait_id)
    strict = await case.build(max_estimated_usd=1.0).continue_time_exhausted("time-exhausted", case.payload, **request)
    assert strict.refusal_reason == "accounting_unknown", strict
    assert strict.attempt == provenance["child"]["resume_attempts"] == successor.resume_attempts
    assert await case.build().wait_coordinator.get(receipt.target.wait_id) == successor
    assert case.calls == Counter() and invoked == []
    # The positive Continue and its duplicate each run in ONE cold OS process (fresh interpreter,
    # nothing shared with this one but the store files); fixture-only exact consent.
    cold = dict(options={"case": case_options, "build": {"max_estimated_usd": 1.0},
                         "acknowledge": strict.accounting_uncertainty.model_dump(mode="json")})
    run = subprocess.run(_time_recovery_child(root, **cold), capture_output=True, text=True, timeout=_CHILD_TIMEOUT_S)
    assert run.returncode == 0, run.stdout[-4000:] + run.stderr[-8000:]
    waiting = json.loads(run.stdout.splitlines()[-1])
    asked = native()
    assert waiting["kind"] == "executed" and waiting["status"] == "requires_user_input", (
        waiting, {"adopted": adopted, "after_continue": asked})
    door = WaitHandle.model_validate(waiting["wait_handle"])
    assert door.suspended_node == "units_wait" and door.wait_id not in legacy_waits | {receipt.target.wait_id}, door
    # The door asked again (its own capability ran once); no unit, gate or done ran.
    assert waiting["invoked"] == ["units_pause"] and waiting["calls"] == {} and waiting["pid"] != os.getpid(), waiting
    assert asked["cursor"] == {"node_id": "units_wait", "position": "after"}, asked
    assert asked["sealed"] == door.wait_id and asked["owner"] == receipt.target.wait_id, asked
    again_run = subprocess.run(_time_recovery_child(root, **cold), capture_output=True, text=True, timeout=_CHILD_TIMEOUT_S)
    assert again_run.returncode == 0, again_run.stdout[-4000:] + again_run.stderr[-8000:]
    repeated = json.loads(again_run.stdout.splitlines()[-1])
    assert repeated["kind"] == "duplicate" and repeated["invoked"] == [] and repeated["calls"] == {}, repeated
    assert repeated["result_sha"] == waiting["result_sha"] and native() == asked
    command = TimeExhaustionAmendment.model_validate(case.amendment)
    duplicate = await case.build().deliver_wait_event(
        receipt.target, WaitEvent(kind="signal", event_id=command.event_id, payload=command.model_dump(mode="json")))
    assert duplicate.kind == "duplicate", duplicate
    assert invoked == [] and case.calls == Counter()

    async def answer(handle, event_id):
        """Fixture-only exact consent PER delivery: the strict refusal changes nothing (no attempt, no
        work, no bytes), then THIS wait/event's fresh uncertainty is acknowledged, never an earlier one."""
        event = WaitEvent(kind="signal", event_id=event_id, payload={"continue": True})
        before = {name: (root / name).read_bytes() for name in ("coordinator.json", "progress.jsonl", "calls.jsonl")}
        calls = Counter(case.calls)
        refused = await case.build().deliver_wait_event(handle, event)
        assert refused.kind == "rejected" and refused.refusal_reason == "accounting_unknown" and refused.retryable, refused
        assert refused.attempt == 0 and case.calls == calls, refused
        assert before == {name: (root / name).read_bytes() for name in before}
        consent = refused.accounting_uncertainty
        outcome = await case.build().deliver_wait_event(handle, event, acknowledge_uncertainty=consent)
        assert outcome.kind == "executed", outcome
        assert consent in outcome.run_result.usage.accounting_acknowledgements, outcome.run_result.usage
        return outcome

    case.technical.append("c")
    retry = await answer(door, "real-continue-after-adoption")
    assert retry.run_result.status == "requires_user_input", retry
    again = retry.run_result.wait_handle
    assert again.suspended_node == "units_wait" and again.wait_id not in legacy_waits | {receipt.target.wait_id, door.wait_id}
    assert native()["sealed"] == again.wait_id
    assert case.calls == Counter({"c": 1})  # only the unfinished unit; a and b stay accepted
    finished = await answer(again, "real-continue-after-technical-failure")
    assert finished.run_result.status == "completed", finished
    assert case.calls == Counter({"c": 2, "done": 1})
    assert Counter(row["stage"] for row in _calls(root)) == Counter({"prepare": 1, "a": 1, "b": 1, "c": 2, "done": 1})
    assert finished.run_result.usage.terminal_uncertainties


# G1 B4 (P2 B4; rules declared before any result): a two-point memory fit of adoption on each
# writer's OWN legacy stores, opt-in, every phase a fresh process. N axis: N accepted native items
# of B = 1 MiB in an unfinished gated round (largest value 1 MiB); L axis: N = 32 plus ONE run-input
# value of L bytes. Each point is generated once and measured twice.
_B4_MIB = 1024 * 1024
_B4_POINTS = {"N32": (32, 8), "N128": (128, 8), "L16": (32, 16 * _B4_MIB), "L128": (32, 128 * _B4_MIB)}
_B4_LMAX, _B4_NREAL = 121_773_150, 5_246  # PRESTAGE largest value / value count of the preserved corpus
_B4_DRIVE = r"""
import asyncio, importlib.util, json, os, sys, time
from pathlib import Path
old, root, mode = Path(sys.argv[1]), Path(sys.argv[2]), sys.argv[3]
n, input_bytes, timeout = int(sys.argv[4]), int(sys.argv[5]), float(sys.argv[6])
import ai_workflow_engine
assert Path(ai_workflow_engine.__file__).resolve().is_relative_to(old.resolve()), ai_workflow_engine.__file__
spec = importlib.util.spec_from_file_location("legacy_writer_fixture", old / "tests" / "test_durable_continuation.py")
fx = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = fx
spec.loader.exec_module(fx)
import pytest
from ai_workflow_engine.run_session import WorkflowRunSession
# The writer's OWN public API with the fixture's time-exhausted definition and goal, scaled: units
# u0000..u{n} with max_parallel=2 and an L-byte run input. The round is stopped INSIDE itself, so no
# combined output value is ever stored (A1): collect(u{n-1}) returns only after collect(u{n}) has
# ENTERED (a handler barrier, never inside the acceptance gate), u{n} then stays in flight, and the
# n-th acceptance consumes the total; the real graph failsafe contains the run mid-round.
units = [f"u{i:04}" for i in range(n + 1)]
payload = {"units": units, **({"synthetic_state": "x" * input_bytes} if input_bytes else {})}
goal = fx.WorkflowGoal(workflow_type="time-exhausted", objective="Finish the same exact three units",
                       goal_id="time-exhausted-goal", metadata={"run_id": "same-time-exhausted-run"})
ticks, stopping = [0.0], [mode == "prepare"]
patch = pytest.MonkeyPatch()
start_window = WorkflowRunSession.start_execution_window
patch.setattr(WorkflowRunSession, "start_execution_window",
              lambda session, **kwargs: start_window(session, **{**kwargs, "clock": lambda: ticks[0]}))
last_entered = asyncio.Event()
async def admission(context, data):
    return fx._Gate(status="answered" if context.metadata.get("resume_event") else "pending", data=data)
async def prepare(_context, data):
    return data
async def collect(context, item):
    if stopping[0] and item == units[n]:
        last_entered.set()
        await asyncio.Event().wait()  # in flight until the failsafe contains the run
    if stopping[0] and item == units[n - 1]:
        await last_entered.wait()  # the handler barrier, BEFORE this handler returns
    fx.record_usage_event(fx.WorkflowUsageEvent(
        provider=context.model_profile.provider, model=context.model_profile.model, operation="chat",
        node="units", estimated_usd=0.01, event_id=f"usage-{item}"))
    return {"id": item, "run_id": context.run_context.workflow_id, "body": "u" * (1024 * 1024 - 256)}
async def accept(_context, data):
    if data["result"]["status"] != "accepted":
        return "reject"
    if stopping[0] and data["index"] == n - 1:
        ticks[0] += timeout
    return "accept"
async def done(_context, data):
    return {"units": len(data), "complete": True}
async def finish(_context, data):
    return data
async def expired(_context, data):
    raise AssertionError("no wait-timeout route")
def build(crash=None):
    class Interrupted(fx.FileWaitCoordinator):
        async def register_recovery(self, record, **kwargs):
            receipt = await super().register_recovery(record, **kwargs)
            if crash == "registration":
                os._exit(61)
            return receipt
    coordinator = Interrupted(root, clock=lambda: fx._clock(root))
    builder = fx.WorkflowEngineBuilder().with_wait_coordinator(coordinator, clock=lambda: fx._clock(root))
    builder.with_model_profile(fx.ModelProfile(name="time-selected", provider="deterministic-fixture",
                                               model="fixture-v1", metadata={"effort": "max"}))
    builder.with_checkpoint_store(coordinator.checkpoint_store(fx.JsonlCheckpointStore(root / "progress.jsonl")))
    builder.with_profile(fx.WorkflowProfile(workflow_type="time-exhausted", limits=fx.RuntimeLimits(
        timeout_s=timeout, max_worker_calls=4 * n + 8, max_estimated_usd=None)))
    for name, handler in {"admission": admission, "prepare": prepare, "collect": collect, "accept": accept,
                          "done": done, "finish": finish, "expired": expired}.items():
        builder.register_capability_spec(fx.CapabilitySpec(
            name=name, kind="external" if name == "collect" else "deterministic",
            recovery="safe_retry", metered=name == "collect", metadata={"revision": "v1"}), handler)
    workflow = (fx.WorkflowBuilder("time-exhausted")
        .wait("admission", wait_policy=fx.DurableWaitPolicy(timeout_s=600), timeout_to="expired")
        .step("prepare", input_key="__input__")
        .fanout("units", capability="collect", item_gate="accept", items_key="prepare.units", max_parallel=2,
                model_profile="time-selected")
        .step("done", input_key="units"))
    workflow.step("expired")
    return builder.register_workflow(workflow.build()).build()
def facts(started=None):
    head = json.loads((root / "progress.jsonl").read_text().splitlines()[-1])
    data, machine = head["data"], head["data"]["machine"]
    native = data.get("fanout_progress", {}).get("units", {})
    values = [path.stat().st_size for folder in ("progress.jsonl.values", "wait-values")
              for path in (root / folder).rglob("*") if path.is_file()]
    return {"wall_s": None if started is None else time.monotonic() - started, "step": head["step_index"],
            "cursor": data["cursor"], "owner": {key: data["delivery"].get(key) for key in ("wait_id", "event_id")},
            "timeout_s": data["limits"].get("timeout_s"), "active_elapsed_s": machine["active_elapsed_s"],
            "accepted": sorted(native.get("accepted", {}), key=int), "phase": native.get("phase"),
            "pending": {key: {k: item.get(k) for k in ("node_id", "recovery", "kind")} for key, item in data.get("pending_invocations", {}).items()},
            "units_aggregate": "units" in machine.get("node_outputs", {}) or any(row.get("node_id") == "units" for row in machine.get("node_results", [])),
            "largest_value_bytes": max(values, default=0)}
async def main():
    if mode == "prepare":
        started = time.monotonic()
        engine = build()
        first = await engine.run("time-exhausted", payload, goal=goal)
        event = fx.WaitEvent(kind="signal", event_id="original-continue", payload={"continue": True})
        failed = await engine.deliver_wait_event(first.wait_handle, event)
        amendment = {"event_id": "explicit-time-amendment", "source_wait_id": first.wait_handle.wait_id,
                     "source_event_id": event.event_id, "expected_timeout_s": timeout,
                     "new_total_timeout_s": 4 * timeout, "reason": "Finish only the remaining unit"}
        (root / "time-case.json").write_text(json.dumps({"amendment": amendment}))
        observed = facts(started)
        print("G1FACTS=" + json.dumps(observed), flush=True)
        assert failed.run_result.status == "failed", failed.run_result.status
        assert any(item.phase == "run:failsafe" and item.metadata["graph_failsafe"]["containment_failed"] is False
                   for item in failed.run_result.trace)
        assert observed["cursor"] == {"node_id": "units", "position": "before"} and observed["phase"] == "running", observed
        assert observed["accepted"] == [str(i) for i in range(n)] and len(observed["pending"]) == 1, observed
        assert all(item["node_id"] == "units" for item in observed["pending"].values()), observed
        assert observed["active_elapsed_s"] >= observed["timeout_s"] == timeout and not observed["units_aggregate"], observed
        return
    amendment = json.loads((root / "time-case.json").read_text())["amendment"]
    outcome = await build(crash="registration").continue_time_exhausted("time-exhausted", payload, goal=goal, amendment=amendment)
    print("G1OUTCOME=" + json.dumps({key: getattr(outcome, key, None) for key in
                                     ("kind", "refusal_reason", "detail", "wait_id", "wait_status", "attempt")}, default=str), flush=True)
    print("G1FACTS=" + json.dumps(facts()), flush=True)
    sys.exit(64)  # the registration crash point was not reached: the public outcome above says why
asyncio.run(main())
"""


async def _g1_b4_case(root, mode, n, input_bytes):
    """ONE fresh-process B4 run on a legacy store (P2 B4 method). ``adopt``: entry check,
    conversion and commit of the public handleless adoption; ``bind``: the cold same-command
    bind/read; ``resume``: the cold original command up to the synthetic stop at the first pending
    unit; ``cancel``: cancellation at conversion start. H0 = VmHWM after import, store opening and
    coordinator load. Per phase: cumulative ΔPeak = VmHWM - H0 (the predeclared measure), VmHWM
    growth, sampled smaps_rollup anon+swap peak, /proc/self/io write bytes, store disk bytes, wall."""
    import threading
    import time

    from ai_workflow_engine.engine import adoption as adoption_module

    def proc_status(field):
        for line in Path("/proc/self/status").read_text().splitlines():
            if line.startswith(field + ":"):
                return int(line.split()[1]) * 1024
        raise AssertionError(f"{field} unavailable")

    def io_written():
        try:
            return next(int(line.split()[1]) for line in Path("/proc/self/io").read_text().splitlines()
                        if line.startswith("write_bytes:"))
        except (OSError, StopIteration):
            return None

    def disk():
        return sum(path.stat().st_size for path in root.rglob("*") if path.is_file())

    sampled = {"peak": 0, "available": True}
    stop = threading.Event()

    def sampler():
        while not stop.is_set():
            try:
                values = {line.split(":")[0]: int(line.split()[1]) * 1024
                          for line in Path("/proc/self/smaps_rollup").read_text().splitlines()
                          if line.startswith(("Anonymous:", "Swap:"))}
            except OSError:
                sampled["available"] = False
                return
            sampled["peak"] = max(sampled["peak"], values.get("Anonymous", 0) + values.get("Swap", 0))
            stop.wait(0.01)

    threading.Thread(target=sampler, daemon=True).start()
    report = {"mode": mode, "n": n, "input_bytes": input_bytes, "phases": {}, "loads": [], "puts": []}
    opened = {}

    def begin(name):
        sampled["peak"] = 0
        opened[name] = {"wall": time.monotonic(), "hwm": proc_status("VmHWM"), "io": io_written(), "disk": disk()}

    def end(name):
        start, hwm, io = opened.pop(name), proc_status("VmHWM"), io_written()
        report["phases"][name] = {
            "wall_s": time.monotonic() - start["wall"], "delta_peak_cumulative": hwm - report["H0"],
            "vmhwm_growth": hwm - start["hwm"], "anon_swap_sampled_peak": sampled["peak"] if sampled["available"] else None,
            "io_write_bytes": None if io is None or start["io"] is None else io - start["io"],
            "disk_bytes": disk() - start["disk"]}

    patch = pytest.MonkeyPatch()
    units = [f"u{i:04}" for i in range(n + 1)]
    case = await _time_exhausted_case(root, patch, prepared=False, state_bytes=input_bytes, units=units, max_parallel=2)
    engine = case.build(max_worker_calls=4 * n + 8)
    request = dict(goal=case.goal, amendment=case.amendment)
    assert await engine.wait_coordinator.get(case.amendment["source_wait_id"]) is not None
    report["H0"] = proc_status("VmHWM")
    coordinator_type, store_type = type(engine.wait_coordinator), type(engine.checkpoint_store)
    load_value, put_value = store_type.load_value, store_type.put_value

    def timed_load(self, *args, **kwargs):
        started = time.monotonic()
        try:
            return load_value(self, *args, **kwargs)
        finally:
            report["loads"].append(time.monotonic() - started)

    def timed_put(self, *args, **kwargs):
        started = time.monotonic()
        try:
            return put_value(self, *args, **kwargs)
        finally:
            report["puts"].append(time.monotonic() - started)

    patch.setattr(store_type, "load_value", timed_load)
    patch.setattr(store_type, "put_value", timed_put)
    try:
        if mode in {"adopt", "cancel"}:
            begin("source-read")
            source = await engine.saved_run_adoption_source("time-exhausted", case.payload, **request)
            end("source-read")
            pair = dict(source_revision=source.source_revision, source_digest=source.source_digest)
            registered_entry, find_reverse = coordinator_type.registered_entry, store_type.find_reverse
            convert_head, reentry = adoption_module.convert_head, adoption_module.reentry
            register_adoption = coordinator_type.register_adoption

            async def timed_entry(self, wait_id):
                begin("entry")
                return await registered_entry(self, wait_id)

            def timed_find(self, run_id, predicate):
                try:
                    return find_reverse(self, run_id, predicate)
                finally:
                    if "entry" in opened:
                        end("entry")

            def timed_convert(*args, **kwargs):
                begin("conversion")
                if mode == "cancel":
                    report["cancel_requested_at"] = time.monotonic()
                    asyncio.current_task().cancel()  # observable only at the next value/await boundary
                return convert_head(*args, **kwargs)

            def timed_reentry(*args, **kwargs):
                try:
                    return reentry(*args, **kwargs)
                finally:
                    end("conversion")

            async def timed_commit(self, *args, **kwargs):
                begin("commit")
                try:
                    return await register_adoption(self, *args, **kwargs)
                finally:
                    end("commit")

            patch.setattr(coordinator_type, "registered_entry", timed_entry)
            patch.setattr(store_type, "find_reverse", timed_find)
            patch.setattr(adoption_module, "convert_head", timed_convert)
            patch.setattr(adoption_module, "reentry", timed_reentry)
            patch.setattr(coordinator_type, "register_adoption", timed_commit)
            if mode == "cancel":
                try:
                    await engine.adopt_saved_run("time-exhausted", case.payload, **request, **pair)
                    report["cancel"] = {"acknowledged": False}  # no suspension point reached the request
                    await asyncio.sleep(0)  # deliver a still-pending request here, never at task end
                except asyncio.CancelledError:
                    report.setdefault("cancel", {"acknowledged": True,
                                                 "cancel_to_ack_s": time.monotonic() - report["cancel_requested_at"]})
                    asyncio.current_task().uncancel()
                    for name in list(opened):  # a phase cancelled at a value boundary ends at the acknowledgement
                        end(name)
                report["cancel"]["committed"] = adoption_module.committed_adoption(
                    engine.checkpoint_store, source.run_id) is not None
            else:
                receipt = await engine.adopt_saved_run("time-exhausted", case.payload, **request, **pair)
                (root / "b4-adoption.json").write_text(json.dumps(
                    {"pair": pair, "receipt": receipt.model_dump(mode="json")}))
        elif mode == "bind":
            stored = json.loads((root / "b4-adoption.json").read_text())
            begin("bind")
            receipt = await engine.adopt_saved_run("time-exhausted", case.payload, **request, **stored["pair"])
            record = await engine.wait_coordinator.get(receipt.target.wait_id)
            end("bind")
            assert receipt.model_dump(mode="json") == stored["receipt"] and record is not None
        else:
            assert mode == "resume", mode
            original_log = globals()["_log"]

            from ai_workflow_engine.machine_compiler import WorkflowMachineCompiler

            compile_once = WorkflowMachineCompiler.compile

            def first_compile(compiler, definition):
                # Agreed discriminator: VmHWM/RssAnon at the FIRST compile's entry and exit. HWM
                # growth across it is the high-water growth REACHED during compile, not its total
                # allocations; values are reported separately, never added or subtracted.
                if "compile" in report:
                    return compile_once(compiler, definition)
                entry = {"hwm": proc_status("VmHWM"), "anon": proc_status("RssAnon"), "wall": time.monotonic()}
                try:
                    return compile_once(compiler, definition)
                finally:
                    exit_hwm = proc_status("VmHWM")
                    report["compile"] = {
                        "precompile_cumulative": entry["hwm"] - report["H0"],
                        "compile_hwm_growth": exit_hwm - entry["hwm"],
                        "compile_exit_cumulative": exit_hwm - report["H0"],
                        "rss_anon_entry": entry["anon"], "rss_anon_exit": proc_status("RssAnon"),
                        "wall_s": time.monotonic() - entry["wall"]}

            patch.setattr(WorkflowMachineCompiler, "compile", first_compile)

            def synthetic_stop(log_root, stage, **values):
                if stage in units[:n]:
                    raise AssertionError(f"accepted unit {stage} was redispatched")
                if stage == units[n]:
                    end("resume")
                    if "compile" in report:
                        stop_hwm = report["H0"] + report["phases"]["resume"]["delta_peak_cumulative"]
                        report["compile"]["postcompile_hwm_growth"] = (
                            stop_hwm - report["H0"] - report["compile"]["compile_exit_cumulative"])
                        report["compile"]["rss_anon_at_stop"] = proc_status("RssAnon")
                    report["synthetic_stop"] = stage
                    print("G1B4=" + json.dumps(report), flush=True)
                    os._exit(0)
                return original_log(log_root, stage, **values)

            patch.setitem(globals(), "_log", synthetic_stop)
            begin("resume")
            # u{n} was in flight at containment: its unknown usage refuses the strict command; the
            # exact synthetic consent continues it. Both calls are ONE cumulative measurement.
            strict = await engine.continue_time_exhausted("time-exhausted", case.payload, **request)
            report["resume_strict"] = {"kind": strict.kind, "refusal_reason": strict.refusal_reason}
            outcome = strict
            if strict.refusal_reason == "accounting_unknown":
                outcome = await engine.continue_time_exhausted(
                    "time-exhausted", case.payload, **request, acknowledge_uncertainty=strict.accounting_uncertainty)
            raise AssertionError(f"the resumed run never reached the first pending unit: {outcome}")
    finally:
        stop.set()
        patch.undo()
    try:
        report["cgroup_memory_peak"] = int(Path("/sys/fs/cgroup/memory.peak").read_text())
    except (OSError, ValueError):
        report["cgroup_memory_peak"] = None
    return report


def _g1_b4_verdicts(points):
    """The P2 B4 rules exactly as declared before any run; a rule's verdict is the worse of its
    two runs (REFUSE > UNPROVEN > PASS). ΔPeak is cumulative VmHWM - H0 at the phase's end."""
    mib, rules, order = _B4_MIB, {}, {"PASS": 0, "UNPROVEN": 1, "REFUSE": 2}

    def peak(label, run, mode, phase):
        return points[label]["runs"][run][mode]["phases"][phase]["delta_peak_cumulative"]

    def rule(name, values, verdict_of):
        verdicts = [verdict_of(value) for value in values]
        rules[name] = {"values": values, "runs": verdicts, "verdict": max(verdicts, key=order.get)}

    runs = (0, 1)
    rule("N: retained bodies, conversion dN = dPeak(N128) - dPeak(N32)",
         [peak("N128", r, "adopt", "conversion") - peak("N32", r, "adopt", "conversion") for r in runs],
         lambda d: "PASS" if d <= 24 * mib else "REFUSE" if d >= 48 * mib else "UNPROVEN")
    for phase in ("entry", "conversion"):
        rule(f"L: largest value, {phase} dL = dPeak(L128) - dPeak(L16)",
             [peak("L128", r, "adopt", phase) - peak("L16", r, "adopt", phase) for r in runs],
             lambda d: "PASS" if d <= 4 * 112 * mib else "REFUSE" if d > 6 * 112 * mib else "UNPROVEN")
    for label in ("N32", "N128"):
        rule(f"cold bind/read dPeak <= 16 MiB ({label})", [peak(label, r, "bind", "bind") for r in runs],
             lambda d: "PASS" if d <= 16 * mib else "REFUSE")
        rule(f"first resumed operation dPeak <= 4 MiB + 16 MiB ({label})",
             [peak(label, r, "resume", "resume") for r in runs],
             lambda d: "PASS" if d <= 20 * mib else "REFUSE")
    forecast, disk = [], []
    for r in runs:
        k = (peak("L128", r, "adopt", "conversion") - peak("L16", r, "adopt", "conversion")) / (112 * mib)
        m = (peak("N128", r, "adopt", "conversion") - peak("N32", r, "adopt", "conversion")) / 96
        h0 = points["L16"]["runs"][r]["adopt"]["H0"]
        forecast.append(h0 + peak("L16", r, "adopt", "commit") + k * (_B4_LMAX - 16 * mib) + m * (_B4_NREAL - 32))
        written = {label: sum(phase["disk_bytes"] for phase in points[label]["runs"][r]["adopt"]["phases"].values())
                   for label in _B4_POINTS}
        disk.append(written["L16"] + (written["L128"] - written["L16"]) / (112 * mib) * (_B4_LMAX - 16 * mib)
                    + (written["N128"] - written["N32"]) / 96 * (_B4_NREAL - 32))
    return {"rules": rules,
            "forecast_peak_bytes": {"interval": [min(forecast), max(forecast)], "runs": forecast,
                                    "formula": "H0 + dPeak_adoption(L16) + k(Lmax - L16) + m(Nreal - N32); k = dL_conv/112MiB, m = dN/96",
                                    "Lmax": _B4_LMAX, "Lmax_basis": "PRESTAGE maximum; latest-reachable UNKNOWN",
                                    "Nreal": _B4_NREAL, "envelope": "judged by Owner14 with the agreed reserve"},
            "forecast_converted_disk_bytes": {"interval": [min(disk), max(disk)], "runs": disk}}


@pytest.mark.parametrize("writer", sorted(_G1_WRITERS))
def test_g1_b4_two_point_fit_on_legacy_saved_runs(tmp_path, request, writer):
    """G1 B4 (P2 B4, rules declared in the agreed plan before any result; no tuning after).

    Per point (N32, N128 at 1 MiB items; L16, L128 MiB run input at N32) the writer's OWN tree
    generates ONE legacy fresh-edge store, stopped INSIDE its gated round (A1): n accepted ~1 MiB
    outputs stored separately, the first pending unit in flight, NO combined output value, committed
    elapsed >= total (asserted on the actual head); the child is registered then lost. The largest
    stored value is recorded by stat. Completed points persist before a later point can fail.
    Each point is then measured
    TWICE, every phase a fresh process on its own copy: adopt (entry check, conversion, commit),
    cold bind/read, and the cold original command to the synthetic stop at the first pending unit.
    L128 also reports cancel-to-acknowledge at conversion start against the largest single-value
    load/put times. Judged: dN, dL (entry and conversion), cold bind/read and first resumed
    operation at the N points (the 1 MiB-selected-object rule; L points are reported). Evidence:
    comparison.json + per-process logs; the forecast interval is the two-run spread."""
    import shutil
    import tempfile
    import time

    selected = any("test_g1_b4_two_point_fit_on_legacy_saved_runs" in str(arg)
                   for arg in request.config.invocation_params.args)
    if not selected:
        pytest.skip("select the G1 B4 fresh-process fit explicitly through ./test.sh")
    repo = Path(__file__).resolve().parents[3]
    old = repo / f"infra/test-results/legacy-{writer}/packages/ai_workflow_engine"
    assert (old / "ai_workflow_engine" / "__init__.py").is_file(), f"extract {writer} into infra/test-results/legacy-{writer} first"
    evidence = repo / "infra/test-results/durable-continuation-20261016/g1-b4"
    evidence.mkdir(parents=True, exist_ok=True)
    destination = Path(tempfile.mkdtemp(prefix=f"{writer}-", dir=evidence))
    measure = r"""
import asyncio, importlib.util, json, sys
from pathlib import Path
spec = importlib.util.spec_from_file_location(sys.argv[2], sys.argv[1])
fixture = importlib.util.module_from_spec(spec); sys.modules[spec.name] = fixture; spec.loader.exec_module(fixture)
print("G1B4=" + json.dumps(asyncio.run(fixture._g1_b4_case(Path(sys.argv[3]), sys.argv[4], int(sys.argv[5]), int(sys.argv[6])))), flush=True)
"""

    def fresh(label, args, timeout_s):
        run = subprocess.run(args, capture_output=True, text=True, timeout=timeout_s, cwd=tmp_path,
                             env={**os.environ, **({"PYTHONPATH": str(old)} if args[2] == _B4_DRIVE else {})})
        (destination / f"{label}.log").write_text(run.stdout + run.stderr)
        return run

    points = {}

    def persist(verdicts=None):  # completed points survive a later point's failure
        (destination / "comparison.json").write_text(json.dumps(
            {"writer": _G1_WRITERS[writer], "points": points, "verdicts": verdicts}, indent=2))

    for label, (n, input_bytes) in _B4_POINTS.items():
        timeout = 60.0 + 3.0 * input_bytes / _B4_MIB  # agreed synthetic real-failsafe wait: N 60, L16 108, L128 444 s
        source = tmp_path / f"{label}-legacy"
        source.mkdir()
        started = time.monotonic()
        for mode, expected in (("prepare", 0), ("crash", 61)):
            run = fresh(f"{label}-generate-{mode}", [sys.executable, "-c", _B4_DRIVE, str(old), str(source), mode,
                                                     str(n), str(input_bytes), str(timeout)], 4 * timeout + 900)
            assert run.returncode == expected, (label, mode, run.stdout[-4000:], run.stderr[-8000:])
        (source / "now.txt").write_text((_NOW + timedelta(seconds=301)).isoformat())
        head = json.loads((source / "progress.jsonl").read_text().splitlines()[-1])
        data, machine = head["data"], head["data"]["machine"]
        native = data["fanout_progress"]["units"]
        aggregate = "units" in machine["node_outputs"] or any(row["node_id"] == "units" for row in machine["node_results"])
        # A1: the ACTUAL committed head, never inferred from the concurrency setting.
        assert data["schema_version"] == "compiled-progress-v2", data["schema_version"]
        assert data["cursor"] == {"node_id": "units", "position": "before"} and native["phase"] == "running", data["cursor"]
        assert sorted(native["accepted"], key=int) == [str(i) for i in range(n)] and len(data["pending_invocations"]) == 1
        assert machine["active_elapsed_s"] >= data["limits"]["timeout_s"] and not aggregate
        files = [path for path in source.rglob("*") if path.is_file()]
        values = [path.stat().st_size for folder in ("progress.jsonl.values", "wait-values")
                  for path in (source / folder).rglob("*") if path.is_file()]
        control = json.loads((source / "coordinator.json").read_text())
        roles = {}
        for table in ("snapshots", "definitions", "outcomes"):
            for wait_id, reference in (control.get(table) or {}).items():
                if isinstance(reference, dict) and "digest" in reference:
                    roles.setdefault(reference["digest"], []).append(f"{table}:{wait_id}")
        stored = sorted(((path.stat().st_size, folder, path.name) for folder in ("progress.jsonl.values", "wait-values")
                         for path in (source / folder).rglob("*") if path.is_file()), reverse=True)
        largest = stored[0]
        largest_role = roles.get(largest[2]) or (["progress value"] if largest[1] == "progress.jsonl.values" else ["unreferenced"])
        points[label] = {"n": n, "input_bytes": input_bytes, "item_body_bytes": 1024 * 1024 - 256, "runs": [],
                         "generated": {"wall_s": time.monotonic() - started, "real_failsafe_budget_s": timeout,
                                       "files": len(files), "store_bytes": sum(path.stat().st_size for path in files),
                                       "largest_value_bytes_stat": max(values), "units_aggregate_stored": aggregate,
                                       "largest_value": {"bytes": largest[0], "folder": largest[1], "name": largest[2],
                                                         "role": largest_role},
                                       "largest_progress_value_bytes": max((size for size, folder, _ in stored
                                                                            if folder == "progress.jsonl.values"), default=0),
                                       "pending_invocations": sorted(data["pending_invocations"]),
                                       "head_step": head["step_index"]}}
        persist()
        modes = ("adopt", "bind", "resume")
        for attempt in (1, 2):
            root = tmp_path / f"{label}-run{attempt}"
            shutil.copytree(source, root)
            reports = {}
            for mode in modes:
                run = fresh(f"{label}-run{attempt}-{mode}", [sys.executable, "-c", measure, str(Path(__file__).resolve()),
                                                            __name__, str(root), mode, str(n), str(input_bytes)], 1800)
                assert run.returncode == 0, (label, attempt, mode, run.stdout[-4000:], run.stderr[-8000:])
                reports[mode] = json.loads(next(line[5:] for line in run.stdout.splitlines() if line.startswith("G1B4=")))
            points[label]["runs"].append(reports)
            persist()
            shutil.rmtree(root)
        if label == "L128":
            root = tmp_path / f"{label}-cancel"
            shutil.copytree(source, root)
            run = fresh(f"{label}-cancel", [sys.executable, "-c", measure, str(Path(__file__).resolve()), __name__,
                                            str(root), "cancel", str(n), str(input_bytes)], 1800)
            assert run.returncode == 0, (label, "cancel", run.stdout[-4000:], run.stderr[-8000:])
            cancel = json.loads(next(line[5:] for line in run.stdout.splitlines() if line.startswith("G1B4=")))
            points[label]["cancel"] = {**cancel["cancel"], "conversion_wall_s": cancel["phases"]["conversion"]["wall_s"],
                                       "largest_single_load_s": max(cancel["loads"], default=None),
                                       "largest_single_put_s": max(cancel["puts"], default=None)}
            persist()
            shutil.rmtree(root)
        shutil.rmtree(source)
    verdicts = _g1_b4_verdicts(points)
    persist(verdicts)
    assert all(item["verdict"] == "PASS" for item in verdicts["rules"].values()), verdicts["rules"]


@pytest.mark.asyncio
@pytest.mark.parametrize("scenario", ["corrupt_value", "changed_request", "changed_goal", "stale_head",
                                      "live_lease", "crash_before_append", "crash_between_writes",
                                      "violating_claimant", "changed_retry", "completed_changed_request",
                                      "completed_changed_goal", "completed_changed_definition",
                                      "half_commit_changed_definition"])
async def test_g1_adoption_refuses_or_retries_exactly_on_the_same_old_store(tmp_path, monkeypatch, scenario):
    """G1 F2 (P2 B1/B2 + A2a): every refusal happens before any commit and leaves the old store
    byte-exact; a crash at either write is completed by the SAME command with the SAME receipt;
    ordinary operations refuse a half-adopted run; a claimant violating the caller-owned
    quiescence precondition is refused (never a silent success) and overwrites no history.
    B5: a COMMITTED adoption still binds the presented input/goal/definition — a changed request
    refuses on the lost-reply retry and the read-only source, and a changed definition refuses a
    half-commit completion BEFORE any target exists; the original request then completes it."""
    import shutil

    from ai_workflow_engine import WorkflowGoal
    from ai_workflow_engine.engine import checkpoints as checkpoints_module
    from ai_workflow_engine.file_waits import FileWaitCoordinator

    fixture = _G1_FIXTURES / "legacy_fbfab1e_time_recovery"
    root = tmp_path / "store"
    shutil.copytree(fixture / "store", root)
    case = await _time_exhausted_case(root, monkeypatch, prepared=False, state_bytes=8, state_tail=_G1_TAIL)
    request = dict(goal=case.goal, amendment=case.amendment)
    source = await case.build().saved_run_adoption_source("time-exhausted", case.payload, **request)
    pair = dict(source_revision=source.source_revision, source_digest=source.source_digest)

    def files():
        return {name: (root / name).read_bytes() for name in ("coordinator.json", "progress.jsonl")}

    async def adopt(payload=None, **changes):
        return await case.build().adopt_saved_run("time-exhausted", case.payload if payload is None else payload,
                                                  **{**request, **pair, **changes})

    before = files()
    if scenario in {"corrupt_value", "changed_request", "changed_goal", "stale_head", "live_lease"}:
        if scenario == "corrupt_value":
            head = json.loads((root / "progress.jsonl").read_text().splitlines()[-1])
            victim = next(path for path in root.rglob(head["data"]["machine"]["payload_ref"] + "*") if path.is_file())
            victim.write_bytes(victim.read_bytes()[:-1] + b" ")
            before = files()
            raised = (ValueError, KeyError, OSError)
            call = adopt()
        elif scenario == "changed_request":
            raised, call = ValueError, adopt(payload={**case.payload, "units": ["a", "b"]})
        elif scenario == "changed_goal":
            raised, call = ValueError, adopt(goal=WorkflowGoal.model_validate({**case.goal.model_dump(), "objective": "other"}))
        elif scenario == "stale_head":
            rows = (root / "progress.jsonl").read_text().splitlines()
            later = json.loads(rows[-1])
            later["metadata"]["previous_content_sha256"] = later["metadata"]["content_sha256"]
            later["step_index"] += 1
            later["checkpoint_id"] = "later-real-progress"
            (root / "progress.jsonl").write_text("\n".join([*rows, json.dumps(later)]) + "\n")
            before = files()
            raised, call = ValueError, adopt()
        else:
            (root / "now.txt").write_text(_NOW.isoformat())  # the lost child's claim lease is still LIVE
            raised, call = ValueError, adopt()
        with pytest.raises(raised):
            await call
        assert files() == before and case.calls == Counter()  # refused before any commit
        return

    if scenario == "crash_before_append":
        original = checkpoints_module.JsonlCheckpointStore.save

        def failing_save(store, checkpoint):
            raise OSError("process loss before the adoption append")

        monkeypatch.setattr(checkpoints_module.JsonlCheckpointStore, "save", failing_save)
        with pytest.raises(OSError):
            await adopt()
        assert files() == before
        monkeypatch.setattr(checkpoints_module.JsonlCheckpointStore, "save", original)
        receipt = await adopt()
        assert await adopt() == receipt
        return

    if scenario in {"crash_between_writes", "violating_claimant"}:
        original_commit = FileWaitCoordinator._commit
        calls = {"n": 0}

        def failing_commit(coordinator, state):
            calls["n"] += 1
            raise OSError("process loss between the adoption append and the control write")

        monkeypatch.setattr(FileWaitCoordinator, "_commit", failing_commit)
        with pytest.raises(OSError):
            await adopt()
        monkeypatch.setattr(FileWaitCoordinator, "_commit", original_commit)
        assert files()["coordinator.json"] == before["coordinator.json"]
        assert files()["progress.jsonl"] != before["progress.jsonl"]  # the adoption row is committed
        # A half-adopted run refuses ordinary execution BEFORE any claim; nothing runs or changes.
        refused = await case.build().continue_time_exhausted("time-exhausted", case.payload, **request)
        assert refused.kind == "rejected" and refused.refusal_reason == "progress_unavailable", refused
        assert case.calls == Counter() and files()["coordinator.json"] == before["coordinator.json"]
        if scenario == "violating_claimant":
            # Outside the caller-owned precondition: an old-runtime claimant takes the OLD child
            # directly. The exact retry refuses; the committed adoption row is never rewritten.
            engine = case.build()
            child_id = json.loads((fixture / "PROVENANCE.json").read_text())["child"]["wait_id"]
            receipt0 = await engine.wait_coordinator.load_receipt(child_id)
            from ai_workflow_engine import TimeExhaustionAmendment

            exact = TimeExhaustionAmendment.model_validate(case.amendment)
            command = WaitEvent(kind="signal", event_id=exact.event_id, payload=exact.model_dump(mode="json"))
            claimed = await engine.wait_coordinator.claim_event(
                child_id, command, registration_id=receipt0.registration_id,
                lease_until=_NOW + timedelta(seconds=900))
            assert claimed.kind in {"claimed", "attempts_exhausted"}, claimed
            journal = (root / "progress.jsonl").read_bytes()
            with pytest.raises(ValueError, match="(?i)changed|claimant"):
                await adopt()
            assert (root / "progress.jsonl").read_bytes() == journal  # no history overwritten
            return
        receipt = await adopt()
        assert await adopt() == receipt
        assert receipt.commit.step_index == pair["source_revision"] + 1
        return

    async def changed_definition():  # the same saved run presented to an engine whose definition changed
        changed = await _time_exhausted_case(root, monkeypatch, prepared=False, state_bytes=8,
                                             state_tail=_G1_TAIL, later_wait=True)
        return changed.build

    if scenario.startswith("completed_"):
        receipt = await adopt()
        adopted = files()
        presented, payload, changed_request = case.build, case.payload, dict(request)
        if scenario == "completed_changed_request":
            payload = {**case.payload, "units": ["a", "b"]}
        elif scenario == "completed_changed_goal":
            changed_request["goal"] = WorkflowGoal.model_validate({**case.goal.model_dump(), "objective": "other"})
        else:
            presented = await changed_definition()
        with pytest.raises(ValueError):
            await presented().adopt_saved_run("time-exhausted", payload, **changed_request, **pair)
        with pytest.raises(ValueError):
            await presented().saved_run_adoption_source("time-exhausted", payload, **changed_request)
        assert files() == adopted and case.calls == Counter()  # control and journal byte-exact
        assert await adopt() == receipt  # the unchanged request still binds the SAME receipt
        return

    if scenario == "half_commit_changed_definition":
        original_commit = FileWaitCoordinator._commit

        def failing_commit(coordinator, state):
            raise OSError("process loss between the adoption append and the control write")

        monkeypatch.setattr(FileWaitCoordinator, "_commit", failing_commit)
        with pytest.raises(OSError):
            await adopt()
        monkeypatch.setattr(FileWaitCoordinator, "_commit", original_commit)
        half = files()
        assert half["coordinator.json"] == before["coordinator.json"] and half["progress.jsonl"] != before["progress.jsonl"]
        presented = await changed_definition()
        with pytest.raises(ValueError):
            await presented().adopt_saved_run("time-exhausted", case.payload, **request, **pair)
        assert files() == half  # refused BEFORE any target exists: no successor, the source not retired
        receipt = await adopt()  # the ORIGINAL request completes the half-commit
        assert await adopt() == receipt
        strict = await case.build(max_estimated_usd=1.0).continue_time_exhausted("time-exhausted", case.payload, **request)
        assert strict.refusal_reason == "accounting_unknown", strict
        done = await case.build(max_estimated_usd=1.0).continue_time_exhausted(
            "time-exhausted", case.payload, **request, acknowledge_uncertainty=strict.accounting_uncertainty)
        assert done.kind == "executed" and done.run_result.status == "completed", done  # the published definition is usable
        assert case.calls == Counter({"done": 1})
        return

    receipt = await adopt()  # changed_retry
    assert await adopt() == receipt
    with pytest.raises(ValueError):
        await adopt(source_revision=pair["source_revision"] + 1)
    with pytest.raises(ValueError):
        await adopt(amendment={**case.amendment, "reason": "a different saved command"})


@pytest.mark.asyncio
@pytest.mark.parametrize("moment", ["conversion_start", "late_value"])
async def test_g1_adoption_cancelled_at_a_value_boundary_commits_nothing_then_the_original_completes(tmp_path, monkeypatch, moment):
    """G1 P2 B4 cancellation contract: a cancel from a SEPARATE task while the conversion runs is
    observed at the next value boundary, BEFORE the adoption commit — the journal and the control
    file stay byte-exact (no adoption row, no successor, the child not retired); only unreferenced
    immutable values may remain. The ORIGINAL command then adopts (same receipt on a retry) and
    the saved command continues. ``conversion_start``: requested at the first converted value;
    ``late_value``: requested while the conversion's LAST stored reads run (the first usage event
    load), so the boundary must also exist after those reads, before the commit."""
    import shutil

    from ai_workflow_engine.run_values import RunValues

    fixture = _G1_FIXTURES / "legacy_fbfab1e_time_recovery"
    root = tmp_path / "store"
    shutil.copytree(fixture / "store", root)
    case = await _time_exhausted_case(root, monkeypatch, prepared=False, state_bytes=8, state_tail=_G1_TAIL)
    request = dict(goal=case.goal, amendment=case.amendment)
    source = await case.build().saved_run_adoption_source("time-exhausted", case.payload, **request)
    pair = dict(source_revision=source.source_revision, source_digest=source.source_digest)

    def files():
        return {name: (root / name).read_bytes() for name in ("coordinator.json", "progress.jsonl")}

    before = files()
    converting = asyncio.Event()
    publish, started = RunValues.publish, []
    head = json.loads((root / "progress.jsonl").read_text().splitlines()[-1])
    late_refs = set(head["data"]["machine"]["usage"]["event_refs"])
    assert late_refs, "the late-value variant needs stored usage events"

    def first_conversion_publish(values, *args, **kwargs):  # only the conversion publishes values
        started.append(True)
        if moment == "conversion_start":
            converting.set()
        return publish(values, *args, **kwargs)

    engine = case.build()
    store_type = type(engine.checkpoint_store)
    load_value = store_type.load_value

    def late_load(store, workflow_id, digest, *args, **kwargs):
        if moment == "late_value" and started and digest in late_refs:
            converting.set()  # the conversion's final stored reads are running
        return load_value(store, workflow_id, digest, *args, **kwargs)

    monkeypatch.setattr(RunValues, "publish", first_conversion_publish)
    monkeypatch.setattr(store_type, "load_value", late_load)
    adoption = asyncio.ensure_future(
        engine.adopt_saved_run("time-exhausted", case.payload, **request, **pair))

    async def cancel_once_converting():
        await converting.wait()
        adoption.cancel()

    canceller = asyncio.ensure_future(cancel_once_converting())
    with pytest.raises(asyncio.CancelledError):
        await adoption
    await canceller
    assert converting.is_set() and files() == before and case.calls == Counter()  # nothing committed or executed
    monkeypatch.setattr(RunValues, "publish", publish)
    monkeypatch.setattr(store_type, "load_value", load_value)
    receipt = await case.build().adopt_saved_run("time-exhausted", case.payload, **request, **pair)
    assert await case.build().adopt_saved_run("time-exhausted", case.payload, **request, **pair) == receipt
    strict = await case.build(max_estimated_usd=1.0).continue_time_exhausted("time-exhausted", case.payload, **request)
    assert strict.refusal_reason == "accounting_unknown", strict
    done = await case.build(max_estimated_usd=1.0).continue_time_exhausted(
        "time-exhausted", case.payload, **request, acknowledge_uncertainty=strict.accounting_uncertainty)
    assert done.kind == "executed" and done.run_result.status == "completed", done
    assert case.calls == Counter({"done": 1})


@pytest.mark.asyncio
async def test_time_exhausted_distinct_process_same_command_has_one_execution_winner(tmp_path, monkeypatch):
    case = await _time_exhausted_case(tmp_path, monkeypatch)
    children = [subprocess.Popen(_time_recovery_child(tmp_path), stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
                for _ in range(2)]
    results = []
    for child in children:
        output, error = child.communicate(timeout=_CHILD_TIMEOUT_S)
        assert child.returncode == 0, output + error
        results.append(json.loads(output.splitlines()[-1]))
    assert sum(item["kind"] == "executed" for item in results) == 1, results
    assert {item["kind"] for item in results} <= {"executed", "duplicate"}
    assert len({item["wait_id"] for item in results}) == 1
    assert Counter(row["stage"] for row in _calls(tmp_path)) == Counter({"prepare": 1, "a": 1, "b": 1, "c": 1, "done": 1})
    changed = {**case.amendment, "event_id": "competing-command", "new_total_timeout_s": 20.0}
    before = (tmp_path / "coordinator.json").read_bytes()
    refused = await case.build().continue_time_exhausted("time-exhausted", case.payload, goal=case.goal, amendment=changed)
    assert refused.kind == "rejected" and refused.refusal_reason == "ineligible_recovery"
    assert before == (tmp_path / "coordinator.json").read_bytes()


@pytest.mark.asyncio
async def test_time_exhausted_amendment_cannot_answer_an_unanswered_human_wait(tmp_path, monkeypatch):
    case = await _time_exhausted_case(tmp_path, monkeypatch, later_wait=True)
    case.stopping[0], case.stop_index[0], case.stop_node[0], case.clock_advance[0] = True, -1, "followup", 4.0
    first_command = {**case.amendment, "new_total_timeout_s": 4.0}
    failed = await case.build().continue_time_exhausted("time-exhausted", case.payload, goal=case.goal, amendment=first_command)
    assert failed.run_result.status == "failed", failed
    latest, snapshot = CompiledProgressJournal(case.engine.checkpoint_store).load_snapshot(case.handle.run_id)
    assert latest.data["cursor"] == {"node_id": "followup", "position": "after"}
    assert snapshot.node_status["followup"] == "requires_user_input" and snapshot.active_elapsed_s == 4.0
    case.stopping[0] = False
    command = {"event_id": "time-only-not-an-answer", "source_wait_id": failed.wait_id,
               "source_event_id": first_command["event_id"], "expected_timeout_s": 4.0,
               "new_total_timeout_s": 6.0, "reason": "More time is not a domain answer"}
    waiting = await case.build().continue_time_exhausted("time-exhausted", case.payload, goal=case.goal, amendment=command)
    assert waiting.kind == "executed" and waiting.run_result.status == "requires_user_input", waiting
    assert waiting.run_result.wait_handle.suspended_node == "followup"
    assert Counter(row["stage"] for row in _calls(tmp_path)) == Counter({"prepare": 1, "a": 1, "b": 1, "c": 1, "done": 1})


@pytest.mark.asyncio
async def test_time_exhausted_prior_consent_is_audit_only_at_later_wait(tmp_path, monkeypatch):
    case = await _time_exhausted_case(tmp_path, monkeypatch, later_wait=True)
    refused = await case.build(max_estimated_usd=1.0).continue_time_exhausted(
        "time-exhausted", case.payload, goal=case.goal, amendment=case.amendment)
    accepted = await case.build(max_estimated_usd=1.0).continue_time_exhausted(
        "time-exhausted", case.payload, goal=case.goal, amendment=case.amendment,
        acknowledge_uncertainty=refused.accounting_uncertainty)
    assert accepted.run_result.status == "requires_user_input"
    later = await case.build(max_estimated_usd=1.0).deliver_wait_event(accepted.run_result.wait_handle,
        WaitEvent(kind="signal", event_id="later-no-silent-consent", payload="yes"))
    assert later.kind == "rejected" and later.refusal_reason == "accounting_unknown" and later.attempt == 0
    assert later.accounting_uncertainty != refused.accounting_uncertainty
    assert Counter(row["stage"] for row in _calls(tmp_path)) == Counter({"prepare": 1, "a": 1, "b": 1, "c": 1, "done": 1})


@pytest.mark.asyncio
@pytest.mark.parametrize("timing", ["before", "after_claim"])
async def test_time_exhausted_rechecks_source_lineage_without_terminalizing_on_refusal(tmp_path, monkeypatch, timing):
    case = await _time_exhausted_case(tmp_path, monkeypatch)
    engine = case.build(max_estimated_usd=1.0)
    coordinator = engine.executor.wait_runtime.coordinator
    refused = await engine.continue_time_exhausted("time-exhausted", case.payload, goal=case.goal, amendment=case.amendment)
    assert refused.refusal_reason == "accounting_unknown"
    original_claim = coordinator.claim_event
    fail_calls = []
    original_fail = coordinator.fail

    async def spy_fail(*args, **kwargs):
        fail_calls.append(True)
        return await original_fail(*args, **kwargs)

    def corrupt_parent():
        control = json.loads((tmp_path / "coordinator.json").read_text())
        control["records"][case.handle.wait_id]["version"] += 1
        (tmp_path / "coordinator.json").write_text(json.dumps(control))

    async def claim_then_change(*args, **kwargs):
        result = await original_claim(*args, **kwargs)
        if result.kind == "claimed":
            corrupt_parent()
        return result

    if timing == "before":
        corrupt_parent()
    else:
        monkeypatch.setattr(coordinator, "claim_event", claim_then_change)
    monkeypatch.setattr(coordinator, "fail", spy_fail)
    progress = (tmp_path / "progress.jsonl").read_bytes()
    outcome = await engine.continue_time_exhausted("time-exhausted", case.payload, goal=case.goal,
        amendment=case.amendment, acknowledge_uncertainty=refused.accounting_uncertainty)
    assert outcome.kind == "rejected" and outcome.retryable and outcome.refusal_reason == "ineligible_recovery", outcome
    assert not fail_calls and progress == (tmp_path / "progress.jsonl").read_bytes()
    control = json.loads((tmp_path / "coordinator.json").read_text())
    assert control["records"][refused.wait_id]["status"] == ("pending" if timing == "before" else "claimed")
    assert case.calls == Counter({"prepare": 1, "a": 1, "b": 1})


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["completed", "cancelled", "non_time_failure"])
async def test_time_exhausted_is_not_a_general_terminal_reopen_or_error_string_match(tmp_path, monkeypatch, kind):
    from ai_workflow_engine.run_session import WorkflowRunSession

    ticks = [0.0]
    start = WorkflowRunSession.start_execution_window
    monkeypatch.setattr(WorkflowRunSession, "start_execution_window",
                        lambda session, **kw: start(session, **{**kw, "clock": lambda: ticks[0]}))
    called = []

    async def gate(context, payload):
        return _Gate(status="answered" if context.metadata.get("resume_event") else "pending", data=payload)

    async def terminal(_context, payload):
        called.append("terminal")
        ticks[0] = 2.0
        return (CapabilityResult(status="failed", error="run exhausted its remaining execution window")
                if kind == "non_time_failure" else {"complete": True})

    coordinator = FileWaitCoordinator(tmp_path, clock=lambda: _NOW)
    builder = WorkflowEngineBuilder().with_wait_coordinator(coordinator, clock=lambda: _NOW)
    builder.with_checkpoint_store(coordinator.checkpoint_store(JsonlCheckpointStore(tmp_path / "progress.jsonl")))
    builder.with_profile(WorkflowProfile(workflow_type="not-general-reopen", limits=RuntimeLimits(timeout_s=2.0)))
    for name, handler in {"gate": gate, "terminal": terminal, "expired": terminal}.items():
        builder.register_capability_spec(CapabilitySpec(name=name, kind="deterministic", recovery="safe_retry"), handler)
    engine = builder.register_workflow(WorkflowBuilder("not-general-reopen")
        .wait("gate", wait_policy=DurableWaitPolicy(timeout_s=600), timeout_to="expired")
        .step("terminal").step("expired").build()).build()
    goal = WorkflowGoal(workflow_type="not-general-reopen", objective="Do not infer proof from prose",
                        metadata={"run_id": "non-time-source"})
    result = await engine.run("not-general-reopen", {}, goal=goal)
    event = WaitEvent(kind="signal", event_id="original-source", payload="yes")
    if kind == "cancelled":
        await engine.cancel_wait(result.wait_handle.wait_id, reason="explicit fixture cancellation")
    else:
        finished = await engine.deliver_wait_event(result.wait_handle, event)
        assert finished.run_result.status == ("failed" if kind == "non_time_failure" else "completed")
        assert not any(item.phase == "run:failsafe" for item in finished.run_result.trace)
    before = {name: (tmp_path / name).read_bytes() for name in ("coordinator.json", "progress.jsonl")}
    counts = list(called)
    refused = await engine.continue_time_exhausted("not-general-reopen", {}, goal=goal, amendment={
        "event_id": "new-time-command", "source_wait_id": result.wait_handle.wait_id,
        "source_event_id": event.event_id, "expected_timeout_s": 2.0, "new_total_timeout_s": 4.0,
        "reason": "This must not reopen non-time terminal work",
    })
    assert refused.kind == "rejected" and refused.refusal_reason == "ineligible_recovery", refused
    assert before == {name: (tmp_path / name).read_bytes() for name in before} and called == counts


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["load_committed_outcome", "register_recovery"])
async def test_time_exhausted_extra_async_operations_are_not_required_for_ordinary_waits(tmp_path, monkeypatch, operation):
    case = await _time_exhausted_case(tmp_path, monkeypatch)
    coordinator = case.engine.executor.wait_runtime.coordinator
    setattr(coordinator, operation, None)
    engine = (WorkflowEngineBuilder().with_wait_coordinator(coordinator, clock=lambda: _NOW)
              .with_checkpoint_store(case.engine.checkpoint_store).build())
    with pytest.raises(TypeError, match="time recovery requires async coordinator"):
        await engine.continue_time_exhausted("time-exhausted", case.payload, goal=case.goal, amendment=case.amendment)
    original = await case.engine.deliver_wait_event(case.handle, case.event)
    assert original.kind == "duplicate" and original.run_result.status == "failed"


@pytest.mark.asyncio
@pytest.mark.parametrize("definitive", [False, True])
async def test_native_plan_gate_continues_only_unaccepted_mixed_tasks(tmp_path, definitive):
    """One native mixed width, real file claims, exact tasks and no hidden retry."""
    from ai_workflow_engine import PlanArtifact, PlanTask
    from ai_workflow_engine.execution_window import TaskExecutionRequest

    calls = Counter()
    entered = asyncio.Event()
    available = False
    active = 0
    peak = 0

    def compile_round(_context, payload):
        calls["compile"] += 1
        return PlanArtifact(
            goal="Complete the exact heterogeneous collection",
            tasks=[PlanTask(
                task_id=name, description=f"Collect {name}", capability=f"cap_{name}",
                payload={"id": name, "source": payload},
                execution=TaskExecutionRequest(timeout_s=5, source="native-plan-fixture"),
            ) for name in ("a", "b")],
            metadata={"round": "round-0", "selection": "exact"},
        )

    async def collect(context, payload):
        nonlocal active, peak
        identity = payload["id"]
        calls[identity] += 1
        assert context.execution_request.source == "native-plan-fixture"
        active += 1
        peak = max(peak, active)
        if active == 2:
            entered.set()
        try:
            if not available:
                await asyncio.wait_for(entered.wait(), 1)
            if identity == "b" and not available:
                if definitive:
                    return {"id": identity, "domain_status": "unreachable", "failure": "definitive"}
                return CapabilityResult(status="failed", error="temporary technical refusal")
            return {"id": identity, "domain_status": "observed"}
        finally:
            active -= 1

    def accept_task(_context, payload):
        assert payload["task"]["task_id"] == payload["input"]["id"]
        result = payload["result"]
        if result["status"] != "accepted":
            return "interrupt"
        assert result["output"]["id"] == payload["task"]["task_id"]
        return "accept"

    def pause(context, payload):
        return _Gate(status="answered" if context.metadata.get("resume_event") else "pending", data={})

    def route(_context, payload):
        plan = PlanArtifact.model_validate(payload)
        return "ready" if all(task.status == "done" for task in plan.tasks) else "pending"

    def build():
        coordinator = FileWaitCoordinator(tmp_path, clock=lambda: _NOW)
        builder = WorkflowEngineBuilder().with_wait_coordinator(coordinator, clock=lambda: _NOW)
        builder.with_checkpoint_store(coordinator.checkpoint_store(JsonlCheckpointStore(tmp_path / "progress.jsonl")))
        builder.with_profile(WorkflowProfile(
            workflow_type="native-mixed-plan", limits=RuntimeLimits(max_parallel_children=2),
        ))
        for name, handler in {"compile": compile_round, "cap_a": collect, "cap_b": collect,
                              "accept_task": accept_task, "pause": pause, "route": route,
                              "continue": lambda _c, _p: "continue", "done": lambda _c, p: p,
                              "expired": lambda _c, p: p}.items():
            builder.register_capability_spec(CapabilitySpec(
                name=name, kind="deterministic", recovery="safe_retry",
            ), handler)
        workflow = (WorkflowBuilder("native-mixed-plan")
            .wait("admission", capability="pause", wait_policy=DurableWaitPolicy(timeout_s=600), timeout_to="expired")
            .plan("collect", capability="compile", input_key="__input__", execution="fanout",
                  item_gate="accept_task", max_tasks=2, max_total_planned_tasks=2)
            .branch("route", {"ready": "done", "pending": "pending"}, decider="route")
            .wait("pending", capability="pause", wait_policy=DurableWaitPolicy(timeout_s=600), timeout_to="expired")
            .branch("again", {"continue": "collect"}, decider="continue", bounds={"continue": 3})
            .step("done").step("expired").build())
        return builder.register_workflow(workflow).build()

    engine = build()
    initial = await engine.run("native-mixed-plan", {"immutable": "input"})
    assert initial.status == "requires_user_input" and calls == Counter()
    first = await engine.deliver_wait_event(initial.wait_handle, WaitEvent(kind="signal", event_id="start", payload={"start": True}))
    assert calls == Counter({"compile": 1, "a": 1, "b": 1})
    assert peak == 2
    if definitive:
        assert first.kind == "executed" and first.run_result.status == "completed", first
        plan = PlanArtifact.model_validate(first.run_result.read_output())
        assert plan.metadata["task_outputs"]["collect.b"]["domain_status"] == "unreachable"
        assert plan.metadata["task_outputs"]["collect.b"]["failure"] == "definitive"
    else:
        assert first.kind == "executed" and first.run_result.status == "requires_user_input", first
        handle = first.run_result.wait_handle
        available = True
        resumed = await build().deliver_wait_event(handle, WaitEvent(kind="signal", event_id="continue", payload={"continue": True}))
        assert resumed.kind == "executed" and resumed.run_result.status == "completed", resumed
        assert calls == Counter({"compile": 1, "a": 1, "b": 2})
        plan = PlanArtifact.model_validate(resumed.run_result.read_output())
    assert plan.metadata["round"] == "round-0" and plan.metadata["selection"] == "exact"
    assert [(task.task_id, task.capability, task.status) for task in plan.tasks] == [
        ("a", "cap_a", "done"), ("b", "cap_b", "done"),
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("source", ["input_key", "implicit", "changed"])
async def test_s1_native_plan_round_binds_its_accepted_input_reference(tmp_path, source):
    """S1-B2 (R2): a frozen gated round binds its source by the accepted input REFERENCE, never
    by the object its compiler held. A compiler that mutates its private input still has its
    frozen round resumed by a cold Continue (compiler not rerun, accepted item kept) on both the
    declared input-slot and the implicit running-input paths; a genuinely changed declared
    source still refuses the frozen round."""
    from ai_workflow_engine import PlanArtifact, PlanTask

    calls = Counter()
    available = False

    def seed(_context, _payload):
        calls["seed"] += 1
        return {"units": ["a", "b"], "visit": calls["seed"] if source == "changed" else 1}

    def compile_round(_context, payload):
        calls["compile"] += 1
        payload["units"].append("compiler-local")  # a valid compiler mutating its private input
        payload["mutated"] = True
        return PlanArtifact(goal="Collect the units", tasks=[
            PlanTask(task_id=unit, description=unit, capability="collect", payload=unit)
            for unit in ("a", "b")])

    def collect(_context, unit):
        calls[unit] += 1
        if unit == "b" and not available:
            return CapabilityResult(status="failed", error="temporary technical refusal")
        return {"unit": unit}

    def accept_task(_context, payload):
        return "accept" if payload["result"]["status"] == "accepted" else "interrupt"

    def route(_context, payload):
        plan = PlanArtifact.model_validate(payload)
        return "ready" if all(task.status == "done" for task in plan.tasks) else "pending"

    def build():
        coordinator = FileWaitCoordinator(tmp_path, clock=lambda: _NOW)
        builder = WorkflowEngineBuilder().with_wait_coordinator(coordinator, clock=lambda: _NOW)
        builder.with_checkpoint_store(coordinator.checkpoint_store(JsonlCheckpointStore(tmp_path / "progress.jsonl")))
        for name, handler in {"seed": seed, "compile": compile_round, "collect": collect,
                              "accept_task": accept_task, "route": route,
                              "pause": lambda c, p: _Gate(status="answered" if c.metadata.get("resume_event") else "pending", data={}),
                              "continue": lambda _c, _p: "continue", "done": lambda _c, p: p,
                              "expired": lambda _c, p: p}.items():
            builder.register_capability_spec(CapabilitySpec(
                name=name, kind="deterministic", recovery="safe_retry",
            ), handler)
        workflow = (WorkflowBuilder("s1-mutating-compiler").step("seed")
            .plan("collect", capability="compile", input_key=None if source == "implicit" else "seed",
                  item_gate="accept_task")
            .branch("route", {"ready": "done", "pending": "pending"}, decider="route")
            .wait("pending", capability="pause", wait_policy=DurableWaitPolicy(timeout_s=600), timeout_to="expired")
            .branch("again", {"continue": "seed"}, decider="continue", bounds={"continue": 3})
            .step("done").step("expired").build())
        return builder.register_workflow(workflow).build()

    first = await build().run("s1-mutating-compiler", {})
    assert first.status == "requires_user_input", first
    assert calls == Counter({"seed": 1, "compile": 1, "a": 1, "b": 1})
    available = True
    resumed = await build().deliver_wait_event(
        first.wait_handle, WaitEvent(kind="signal", event_id="continue", payload={"continue": True}))
    if source == "changed":
        assert resumed.kind == "rejected" and "input changed" in (resumed.detail or ""), resumed
        assert calls == Counter({"seed": 2, "compile": 1, "a": 1, "b": 1})
        return
    assert resumed.kind == "executed" and resumed.run_result.status == "completed", resumed
    assert calls == Counter({"seed": 2, "compile": 1, "a": 1, "b": 2})  # compiler not rerun
    plan = PlanArtifact.model_validate(resumed.run_result.read_output())
    assert [(task.task_id, task.status) for task in plan.tasks] == [("a", "done"), ("b", "done")]


def _clock(root):
    path = root / "now.txt"
    return datetime.fromisoformat(path.read_text()) if path.exists() else _NOW


def _progress(root, run_id):
    return CompiledProgressJournal(JsonlCheckpointStore(root / "progress.jsonl")).load(run_id)


class _Gate(BaseModel):
    status: str
    data: dict
    reason: str = "quota_capacity_rate_limit"


def _log(root, stage, **values):
    with (root / "calls.jsonl").open("a") as output:
        output.write(json.dumps({"stage": stage, "pid": os.getpid(), **values}) + "\n")


def _data(payload):
    if isinstance(payload, _Gate):
        return payload.data
    # Snapshot decoding correctly restores JSON data, not arbitrary Python classes.
    if isinstance(payload, dict) and "data" in payload and "status" in payload:
        return payload["data"]
    return payload


def _engine(root, phase, *, fanout=False, model="fixture-v1", effort="max", provider="deterministic-fixture"):
    options_path = root / "scenario.json"
    options = json.loads(options_path.read_text()) if options_path.exists() else {}
    native_plan = options.get("native_plan", False)
    class CrashAfterRegistration(FileWaitCoordinator):
        async def register(self, record, snapshot_json, definition_json):
            receipt = await super().register(record, snapshot_json, definition_json)
            if phase == "crash-next-wait" and record.suspended_node == "availability":
                os._exit(39)
            return receipt

    coordinator = CrashAfterRegistration(root, clock=lambda: _clock(root))
    builder = WorkflowEngineBuilder().with_wait_coordinator(
        coordinator, clock=lambda: _clock(root),
    ).with_model_profile(ModelProfile(
        name="selected-review", provider=provider, model=model,
        metadata={"effort": effort},
    ))
    class CrashAfterCommit(JsonlCheckpointStore):
        def save(self, checkpoint):
            super().save(checkpoint)
            if phase == "crash-after-A" and (
                checkpoint.data["cursor"] == {"node_id": "A", "position": "after"}
                or (native_plan and "0" in checkpoint.data.get("fanout_progress", {}).get("units", {}).get("accepted", {}))
            ):
                os._exit(38)

        def load_value(self, run_id, digest):
            value = super().load_value(run_id, digest)
            change = options.get("mutate_round")
            if change and isinstance(value, dict) and "plan" in value and "contracts" in value:
                task = value["plan"]["tasks"][0]
                if change == "order":
                    value["plan"]["tasks"].reverse()
                elif change == "round":
                    value["plan"]["metadata"]["round"] = "changed"
                elif change == "execution":
                    task["execution"] = {"timeout_s": 0.1, "source": "changed"}
                else:
                    task[change] = "changed"
            return value

    raw_store = CrashAfterCommit(root / "progress.jsonl")
    builder.with_checkpoint_store(raw_store if options.get("unfenced_test_store") else coordinator.checkpoint_store(raw_store))
    limits = dict(options.get("limits", {}))
    limits.update(options.get("phase_limits", {}).get(phase, {}))
    if native_plan:
        limits.setdefault("max_parallel_children", options.get("max_parallel", 1))
    if limits:
        builder.with_profile(WorkflowProfile(
            workflow_type="generic-continuation", limits=RuntimeLimits(**limits),
        ))

    def account(context, identity):
        if not options.get("usage"):
            return
        # External capabilities already cross the engine's pre-call worker gate.
        if not options.get("worker_kind"):
            check_budget_before_call("chat", identity)
        unknown = options.get("missing_usage") == identity
        record_usage_event(WorkflowUsageEvent(
            provider="deterministic-fixture", model=context.model_profile.model,
            operation="chat", node=identity,
            input_tokens=0 if unknown else 10, output_tokens=0 if unknown else 5,
            total_tokens=0 if unknown else 15,
            estimated_usd=None if unknown else 0.01,
            usage_error="usage_event_missing" if unknown else None,
        ))
        if phase == "continue-ack" and identity == options.get("new_unknown_at"):
            record_usage_event(WorkflowUsageEvent(
                provider="deterministic-fixture", model=context.model_profile.model,
                operation="tool", node=identity, estimated_usd=None,
                metadata={"usage_unknown": True}, usage_error="usage_event_missing",
            ))

    def prepare(context, payload):
        _log(root, "prepare")
        value = {"values": [], "items": options.get("items", ["A", "B", "C"])}
        if options.get("state_bytes"):
            value["representative_shared_state"] = "x" * options["state_bytes"]
        return value

    def compile_units(context, payload):
        from ai_workflow_engine import PlanArtifact, PlanTask

        _log(root, "compile")
        return PlanArtifact(goal="Complete the exact mixed native units", tasks=[
            PlanTask(task_id=name, description=name, capability=name, payload=name)
            for name in payload["items"]
        ], metadata={"round": "round-0", "reference_association": "preserved"})

    def plan_values(payload):
        from ai_workflow_engine import PlanArtifact

        plan = PlanArtifact.model_validate(payload)
        return [plan.metadata["task_outputs"][task.output_ref] for task in plan.tasks if task.output_ref]

    async def item(context, payload):
        data = _data(payload)
        identity = data if isinstance(data, str) else ("A" if not data["values"] else "B")
        if not fanout:
            identity = context.metadata.get("unit_id", identity)
        account(context, identity)
        selected = context.model_profile
        assert selected is not None or options.get("ungated_plan")
        _log(root, identity, run_id=context.run_context.workflow_id,
             model=selected.model if selected else None, effort=selected.metadata["effort"] if selected else None,
             work_id=None if options.get("ungated_plan") else context.metadata["work_idempotency"], timeout_s=context.limits.timeout_s)
        if native_plan and identity == options.get("idempotent"):
            effect = root / "idempotent-effect.json"
            value = {"work_id": context.metadata["work_idempotency"], "mutations": 1}
            if effect.exists():
                assert json.loads(effect.read_text()) == value
            else:
                effect.write_text(json.dumps(value))
        if native_plan and identity == "B" and phase == "crash":
            os._exit(37)
        await asyncio.sleep(options.get("delays", {}).get(identity, 0))
        if identity == "B" and phase == "cancel":
            (root / "cancel-ready").touch()
            await asyncio.Event().wait()
        if identity == "B" and phase in {"start", "stop-again", "crash-next-wait"}:
            return {"status": "interrupted", "reason": "quota_capacity_rate_limit", "id": identity}
        if identity == "B" and phase == "partial":
            return CapabilityResult(status="partial", output={"status": "interrupted", "id": identity})
        if identity == "B" and phase == "failed":
            return CapabilityResult(status="failed", error="fixture bounded capacity unavailable",
                output={"status": "interrupted", "id": identity})
        result = {"status": "accepted", "id": identity, "value": identity.lower()}
        if options.get("references"):
            result["reference_id"] = options["references"][identity]
        return result

    def scalar(identity):
        def execute(context, payload):
            data = dict(_data(payload))
            selected = context.model_profile
            assert selected is not None
            account(context, identity)
            _log(root, identity, run_id=context.run_context.workflow_id,
                 provider=selected.provider, model=selected.model,
                 effort=selected.metadata["effort"])
            if identity == options.get("idempotent"):
                path = root / "idempotent-effect.json"
                work_id = context.metadata["work_idempotency"]
                if path.exists():
                    assert json.loads(path.read_text()) == {"work_id": work_id, "mutations": 1}
                else:
                    # A stand-in external system honors the stable work key.
                    path.write_text(json.dumps({"work_id": work_id, "mutations": 1}))
            if identity == "B" and phase == "crash":
                os._exit(37)  # actual abrupt loss, never a fabricated resume snapshot
            if identity == "C" and phase == "crash-C":
                os._exit(42)
            if identity == "B" and phase in {"start", "crash-next-wait"}:
                return {**data, "reason": "quota_capacity_rate_limit"}
            # This stands for domain validation BEFORE a result is accepted.
            value = {"id": identity, "value": identity.lower()}
            assert value["value"] and identity not in [v["id"] for v in data["values"]]
            return {**data, "values": [*data["values"], value], "reason": None}
        return execute

    def route(context, payload):
        if native_plan:
            from ai_workflow_engine import PlanArtifact

            return "ready" if all(t.status == "done" for t in PlanArtifact.model_validate(payload).tasks) else "quota"
        if fanout:
            return "quota" if any(v["status"] == "interrupted" for v in payload) else "ready"
        return "quota" if _data(payload).get("reason") else "ready"

    def gate(context, payload):
        data = _data(payload)
        if native_plan and not isinstance(data, dict):
            data = {"previous": plan_values(data)}
        if native_plan and isinstance(data, dict) and "plan_version" in data:
            data = {"previous": plan_values(data)}
        if fanout and isinstance(data, list):
            data = {"items": [v["id"] for v in data], "previous": data}
        return _Gate(
            status="answered" if context.metadata.get("resume_event") else "pending",
            data=data,
        )

    def accept_item(context, payload):
        result = payload["result"]
        if result["output"].get("status") == "interrupted":
            return "interrupt"
        assert result["status"] == "accepted"
        assert result["output"]["id"] == payload["input"]
        assert result["output"]["value"] == payload["input"].lower()
        return "accept"

    def aggregate(context, payload):
        _log(root, "aggregate")
        values = plan_values(payload) if native_plan else payload if fanout else _data(payload)["values"]
        identities = options.get("items", ["A", "B", "C"])
        assert [v["id"] for v in values] == identities
        assert [v["value"] for v in values] == [identity.lower() for identity in identities]
        if options.get("references"):
            assert {v["id"]: v["reference_id"] for v in values} == options["references"]
        return {"units": values, "summary": "".join(identity.lower() for identity in identities)}

    def validate(context, payload):
        _log(root, "validate")
        assert payload["summary"] == "".join(v["value"] for v in payload["units"])
        assert len({v["id"] for v in payload["units"]}) == len(options.get("items", ["A", "B", "C"]))
        return {**payload, "validated": True}

    def final(context, payload):
        _log(root, "final")
        assert payload["validated"] is True
        return {**payload, "final": "accepted"}

    def publish(context, payload):
        payload = _data(payload)
        _log(root, "publish")
        assert payload["final"] == "accepted" and payload["validated"]
        if phase == "publication-fail":
            return {"status": "publication_pending", "data": payload}
        identity = hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()
        result = {"publication_id": identity, "content": payload}
        (root / "publication.json").write_text(json.dumps(result, sort_keys=True))
        return result

    handlers = {
        "prepare": prepare, "A": scalar("A"), "B": scalar("B"), "C": scalar("C"),
        "item": item, "accept_item": accept_item, "route": route, "availability": gate,
        "admission": gate,
        "publication-wait": gate,
        "publication-route": lambda ctx, p: "pending" if p.get("status") == "publication_pending" else "published",
        "publication-retry": lambda ctx, p: "retry",
        "retry": lambda ctx, p: "retry", "aggregate": aggregate,
        "validate": validate, "final": final, "publish": publish,
        "expired": lambda ctx, p: {"expired": True},
    }
    if native_plan:
        handlers["compile"] = compile_units
        for name in {*options.get("items", ["A", "B", "C"]), *options.get("extra_units", [])}:
            handlers[name] = item
    for name, handler in handlers.items():
        async def asynchronous(context, payload, handler=handler, name=name):
            if phase != "crash":
                await asyncio.sleep(options.get("scalar_delays", {}).get(name, 0))
            value = handler(context, payload)
            return await value if inspect.isawaitable(value) else value

        builder.register_capability_spec(CapabilitySpec(
            name=name, kind="deterministic" if name == "accept_item" else (
                "external" if options.get("worker_kind") and name in {"A", "B", "C", "item"} else "tool"
            ),
            recovery=(options.get("compiler_recovery", "safe_retry") if name == "compile" else
                      "never" if options.get("unsafe") == name else
                      "idempotent" if options.get("idempotent") == name else "safe_retry"),
            metered=options.get("usage", False) and name in {"A", "B", "C", "item"},
            metadata={"revision": options.get("unit_revision", {}).get(name, options.get("contract_revision", "v1"))},
        ), asynchronous)
    workflow = WorkflowBuilder("generic-continuation")
    if options.get("admission"):
        workflow.wait("admission", wait_policy=DurableWaitPolicy(timeout_s=86400), timeout_to="expired")
    workflow.step("prepare")
    if native_plan:
        workflow.plan("units", capability="compile", input_key="prepare", execution="fanout",
            item_gate=None if options.get("ungated_plan") else "accept_item",
            max_tasks=128, max_total_planned_tasks=128, model_profile="selected-review")
    elif fanout:
        workflow.fanout("units", capability="item", item_gate="accept_item", items_key="prepare.items", max_parallel=options.get("max_parallel", 1), model_profile="selected-review")
    else:
        workflow.step("A", model_profile="selected-review")
        if options.get("opaque_child"):
            builder.register_workflow(WorkflowBuilder("opaque-child").step("B", model_profile="selected-review").build())
            workflow.subworkflow("B", workflow="opaque-child")
        else:
            workflow.step("B", model_profile="selected-review")
    workflow.branch(
        "route", {"quota": "availability", "ready": "aggregate" if fanout else "C"},
        bounds={"quota": 3},
    ).wait(
        "availability", wait_policy=DurableWaitPolicy(timeout_s=86400), timeout_to="expired",
    ).branch(
        "retry", {"retry": "units" if fanout else "B"}, bounds={"retry": 3},
    )
    if not fanout:
        workflow.step("C", model_profile="selected-review")
    workflow.step("aggregate").step("validate").step("final").step("publish")
    if options.get("publication_retry"):
        workflow.branch("publication-route", {"pending": "publication-wait", "published": "__end__"}, bounds={"pending": 2}).wait(
            "publication-wait", wait_policy=DurableWaitPolicy(timeout_s=86400), timeout_to="expired",
        ).branch("publication-retry", {"retry": "publish"}, bounds={"retry": 2})
    workflow.step("expired")
    builder.register_workflow(workflow.build())
    return builder.build()


async def _phase(root, phase, fanout, model="fixture-v1", effort="max", provider="deterministic-fixture"):
    options = json.loads((root / "scenario.json").read_text()) if (root / "scenario.json").exists() else {}
    if options.get("record_cost"):
        import time
        from ai_workflow_engine.executor import WorkflowExecutor

        original_record = WorkflowExecutor._record_progress

        def measured_record(self, definition, node, state, **kwargs):
            started, cpu = time.perf_counter(), time.process_time()
            try:
                return original_record(self, definition, node, state, **kwargs)
            finally:
                # This covers snapshot construction AND the journal/immutable values.
                row = {"node": node.id, "position": kwargs.get("position", "after"),
                       "usage_only": kwargs.get("usage_only", False),
                       "wall_s": time.perf_counter() - started, "cpu_s": time.process_time() - cpu}
                with (root / "record-cost.jsonl").open("a") as output:
                    output.write(json.dumps(row) + "\n")

        WorkflowExecutor._record_progress = measured_record
    if phase in {"value-before-fsync-crash", "value-committed-crash", "registration-committed-crash", "completion-committed-crash"}:
        from ai_workflow_engine.testing.wait_contract import _record, _snapshot_json, _definition_json

        coordinator = FileWaitCoordinator(root, clock=lambda: _NOW)
        if phase == "value-before-fsync-crash":
            import stat

            original_sync = os.fsync
            def crash_on_value_sync(fd):
                if stat.S_ISREG(os.fstat(fd).st_mode):
                    os._exit(44)
                return original_sync(fd)
            os.fsync = crash_on_value_sync
        if phase == "value-committed-crash":
            original_put = coordinator._values.put
            def crash_after_value(namespace, value):
                original_put(namespace, value)
                os._exit(43)
            coordinator._values.put = crash_after_value
        if phase in {"value-before-fsync-crash", "value-committed-crash"}:
            await coordinator.register(_record(_NOW), _snapshot_json(), _definition_json())
            raise AssertionError("crash injection did not reach the value boundary")
        if phase == "registration-committed-crash":
            await coordinator.register(_record(_NOW), _snapshot_json(), _definition_json())
            os._exit(40)
        receipt = await coordinator.load_receipt("w-1")
        claimed = await coordinator.claim_event("w-1", WaitEvent(kind="signal", event_id="persisted-event"),
            registration_id=receipt.registration_id, lease_until=_NOW + timedelta(seconds=60))
        await coordinator.complete("w-1", claimed.claim, resolution_kind="signal")
        os._exit(41)
    engine = _engine(root, phase, fanout=fanout, model=model, effort=effort, provider=provider)
    if options.get("record_cost"):
        total_started, total_cpu = time.perf_counter(), time.process_time()
    if (root / "handle.json").exists() and phase not in {"ordinary", "admit"}:
        handle = WaitHandle.model_validate_json((root / "handle.json").read_text())
        acknowledgement = root / "acknowledgement.json"
        delivery_options = ({"acknowledge_uncertainty": json.loads(acknowledgement.read_text())}
                            if acknowledgement.exists() else {})
        try:
            task = asyncio.create_task(engine.deliver_wait_event(
                handle, WaitEvent(kind="signal", event_id="conflicting-event" if phase == "wrong-event" else "explicit-continue", payload={"continue": True}),
                **delivery_options,
            ))
            if phase == "cancel":
                async def ready():
                    while not (root / "cancel-ready").exists():
                        await asyncio.sleep(0.001)
                await asyncio.wait_for(ready(), timeout=5)
                task.cancel()
            delivery = await task
        except asyncio.CancelledError:
            (root / (phase + ".json")).write_text(json.dumps({"status": "cancelled"}))
            return
        if delivery.kind != "executed":
            (root / (phase + ".json")).write_text(json.dumps({
                "status": "refused", "delivery": delivery.model_dump(mode="json"),
            }))
            return
        result = delivery.run_result
    else:
        result = await engine.run(
            "generic-continuation", {},
            goal=WorkflowGoal(
                workflow_type="generic-continuation", objective="complete every validated unit",
                metadata={"run_id": root.name},
            ),
        )
    if options.get("record_cost"):
        (root / (phase + "-total-cost.json")).write_text(json.dumps({
            "wall_s": time.perf_counter() - total_started, "cpu_s": time.process_time() - total_cpu,
            "journal_bytes": (root / "progress.jsonl").stat().st_size,
            "coordinator_bytes": (root / "coordinator.json").stat().st_size,
        }))
    # S1: the compact result names its output by reference; the phase also records the
    # selected output read through the public door, in the process that owns the values.
    # The released-wheel differentials run this same phase under 0.12.15 (``output`` field).
    read_output = getattr(result, "read_output", None)
    dumped = json.loads(result.model_dump_json())  # released wheels already include ``output``
    if read_output is not None:
        dumped["output"] = read_output()
    (root / (phase + ".json")).write_text(json.dumps(dumped))
    if result.wait_handle is not None:
        (root / "handle.json").write_text(result.wait_handle.model_dump_json())


def _invoke_phase(root, phase, *, fanout=False, model="fixture-v1", effort="max", provider="deterministic-fixture", timeout=_CHILD_TIMEOUT_S):
    return subprocess.run(
        [sys.executable, str(Path(__file__).resolve()), str(root), phase, str(int(fanout)), model, effort, provider],
        capture_output=True, text=True, timeout=timeout,
    )


def _run_phase(root, phase, **options):
    run = _invoke_phase(root, phase, **options)
    assert run.returncode == 0, run.stdout + run.stderr
    return json.loads((root / (phase + ".json")).read_text())


def _calls(root):
    return [json.loads(line) for line in (root / "calls.jsonl").read_text().splitlines()]


def _native_plan_options(root, **options):
    value = {"native_plan": True, **options}
    (root / "scenario.json").write_text(json.dumps(value))
    return value


def test_native_plan_cold_continue_preserves_registered_extension_and_references(tmp_path):
    options = _native_plan_options(tmp_path, items=["A", "B", "LOCAL"],
        references={"A": "ref-a", "B": "ref-b", "LOCAL": "ref-local"})
    assert _run_phase(tmp_path, "start", fanout=True)["status"] == "requires_user_input"
    assert Counter(c["stage"] for c in _calls(tmp_path)) == Counter(["prepare", "compile", "A", "B"])
    options["extra_units"] = ["UNUSED"]  # extending the catalogue cannot invalidate selected work
    (tmp_path / "scenario.json").write_text(json.dumps(options))
    result = _run_phase(tmp_path, "continue", fanout=True)
    assert result["status"] == "completed", result
    calls = Counter(c["stage"] for c in _calls(tmp_path))
    assert {key: calls[key] for key in ("prepare", "compile", "A", "B", "LOCAL", "UNUSED")} == {
        "prepare": 1, "compile": 1, "A": 1, "B": 2, "LOCAL": 1, "UNUSED": 0,
    }
    assert {u["id"]: u["reference_id"] for u in result["output"]["content"]["units"]} == options["references"]
    entry = _progress(tmp_path, tmp_path.name).data["fanout_progress"]["units"]
    assert entry["phase"] == "completed" and len(entry["plan_ref"]) == 64 and "plan" not in entry


@pytest.mark.parametrize("phase,exit_code,b_calls", [("crash-after-A", 38, 1), ("crash", 37, 2)])
def test_native_plan_real_process_loss_recovers_from_committed_acceptance(tmp_path, phase, exit_code, b_calls):
    _native_plan_options(tmp_path, admission=True)
    assert _run_phase(tmp_path, "admit", fanout=True)["status"] == "requires_user_input"
    crashed = _invoke_phase(tmp_path, phase, fanout=True)
    assert crashed.returncode == exit_code, crashed.stdout + crashed.stderr
    (tmp_path / "now.txt").write_text((_NOW + timedelta(hours=4)).isoformat())
    result = _run_phase(tmp_path, "continue", fanout=True)
    assert result["status"] == "completed", result
    counts = Counter(c["stage"] for c in _calls(tmp_path))
    assert counts["compile"] == counts["A"] == counts["C"] == 1 and counts["B"] == b_calls
    assert result["output"]["content"]["summary"] == "abc"


def test_native_plan_unknown_never_effect_refuses_without_losing_accepted_a(tmp_path):
    _native_plan_options(tmp_path, admission=True, unsafe="B")
    _run_phase(tmp_path, "admit", fanout=True)
    crashed = _invoke_phase(tmp_path, "crash", fanout=True)
    assert crashed.returncode == 37, crashed.stdout + crashed.stderr
    before = _calls(tmp_path)
    (tmp_path / "now.txt").write_text((_NOW + timedelta(hours=4)).isoformat())
    result = _run_phase(tmp_path, "continue", fanout=True)
    assert result["status"] == "refused" and result["delivery"]["retryable"], result
    assert result["delivery"]["refusal_reason"] == "unsafe_recovery"
    assert _calls(tmp_path) == before
    saved = _progress(tmp_path, tmp_path.name)
    assert "0" in saved.data["fanout_progress"]["units"]["accepted"]
    assert saved.data["pending_invocations"]["units:1"]["recovery"] == "never"
    assert not (tmp_path / "publication.json").exists()


def test_native_plan_idempotent_effect_key_survives_real_cold_recovery(tmp_path):
    _native_plan_options(tmp_path, admission=True, idempotent="B")
    _run_phase(tmp_path, "admit", fanout=True)
    crashed = _invoke_phase(tmp_path, "crash", fanout=True)
    assert crashed.returncode == 37, crashed.stdout + crashed.stderr
    (tmp_path / "now.txt").write_text((_NOW + timedelta(hours=4)).isoformat())
    result = _run_phase(tmp_path, "continue", fanout=True)
    assert result["status"] == "completed", result
    effects = [c for c in _calls(tmp_path) if c["stage"] == "B"]
    assert len(effects) == 2 and effects[0]["work_id"] == effects[1]["work_id"]
    assert json.loads((tmp_path / "idempotent-effect.json").read_text()) == {
        "work_id": effects[0]["work_id"], "mutations": 1,
    }


def test_native_plan_committed_round_settles_completed_compiler_before_task_loss(tmp_path):
    _native_plan_options(tmp_path, admission=True, compiler_recovery="never")
    _run_phase(tmp_path, "admit", fanout=True)
    crashed = _invoke_phase(tmp_path, "crash-after-A", fanout=True)
    assert crashed.returncode == 38, crashed.stdout + crashed.stderr
    saved = _progress(tmp_path, tmp_path.name)
    assert "units:None" not in saved.data["pending_invocations"], "committed round proves compiler completed"
    (tmp_path / "now.txt").write_text((_NOW + timedelta(hours=4)).isoformat())
    result = _run_phase(tmp_path, "continue", fanout=True)
    assert result["status"] == "completed", result
    assert Counter(c["stage"] for c in _calls(tmp_path))["compile"] == 1


@pytest.mark.parametrize("change", ["task_id", "capability", "payload", "execution", "order", "round", "selected_spec"])
def test_native_plan_changed_round_refuses_retryably_without_dispatch_or_terminalization(tmp_path, change):
    options = _native_plan_options(tmp_path)
    _run_phase(tmp_path, "start", fanout=True)
    before = _calls(tmp_path)
    if change == "selected_spec":
        options["unit_revision"] = {"B": "changed"}  # B is NOT a statically declared node binding
    else:
        options["mutate_round"] = change  # faulty adapter returns changed frozen bytes
    (tmp_path / "scenario.json").write_text(json.dumps(options))
    result = _run_phase(tmp_path, "continue", fanout=True)
    assert result["status"] == "refused" and result["delivery"]["retryable"], result
    assert result["delivery"]["refusal_reason"] == "progress_unavailable"
    assert result["delivery"]["wait_status"] != "failed"
    assert _calls(tmp_path) == before and not (tmp_path / "publication.json").exists()


def test_native_plan_all_interrupted_still_exposes_the_declared_wait(tmp_path):
    _native_plan_options(tmp_path, items=["B"])
    initial = _run_phase(tmp_path, "start", fanout=True)
    assert initial["status"] == "requires_user_input" and initial["wait_handle"]["suspended_node"] == "availability", initial
    result = _run_phase(tmp_path, "continue", fanout=True)
    assert result["status"] == "completed", result
    assert Counter(c["stage"] for c in _calls(tmp_path))["B"] == 2


@pytest.mark.parametrize("phase", ["partial", "failed", "stop-again"])
def test_native_plan_unaccepted_observation_never_becomes_done(tmp_path, phase):
    _native_plan_options(tmp_path)
    first = _run_phase(tmp_path, phase, fanout=True)
    assert first["status"] == "requires_user_input", first
    saved = _progress(tmp_path, tmp_path.name).data["fanout_progress"]["units"]
    assert set(saved["accepted"]) == {"0"} and saved["phase"] == "interrupted"
    resumed = _run_phase(tmp_path, "continue", fanout=True)
    assert resumed["status"] == "completed", resumed
    counts = Counter(c["stage"] for c in _calls(tmp_path))
    assert counts["compile"] == counts["A"] == counts["C"] == 1 and counts["B"] == 2


def test_native_plan_interrupt_settles_active_sibling_and_preserves_its_index(tmp_path):
    _native_plan_options(tmp_path, items=["B", "A", "C"], max_parallel=2, delays={"A": 0.05})
    first = _run_phase(tmp_path, "start", fanout=True)
    assert first["status"] == "requires_user_input", first
    saved = _progress(tmp_path, tmp_path.name).data["fanout_progress"]["units"]
    assert set(saved["accepted"]) == {"1"}  # A, not interrupted B at index0
    assert Counter(c["stage"] for c in _calls(tmp_path))["C"] == 0
    resumed = _run_phase(tmp_path, "continue", fanout=True)
    assert resumed["status"] == "completed", resumed
    assert [v["id"] for v in resumed["output"]["content"]["units"]] == ["B", "A", "C"]
    counts = Counter(c["stage"] for c in _calls(tmp_path))
    assert counts["A"] == counts["C"] == 1 and counts["B"] == 2


@pytest.mark.asyncio
async def test_native_plan_gap_round_retains_original_task_evidence(tmp_path, monkeypatch):
    from ai_workflow_engine import PlanArtifact, PlanTask
    from ai_workflow_engine.models import WorkflowArtifact
    from ai_workflow_engine.run_values import RunValues

    calls = Counter()
    # S1: the gap round reads retained accepted evidence as a SELECTED value through the run's
    # owner (membership/size/digest guarded), never by a raw store load.
    resolved = []
    owner_resolve = RunValues.resolve

    def observed_resolve(owner, ref):
        value = owner_resolve(owner, ref)
        resolved.append(value)
        return value

    monkeypatch.setattr(RunValues, "resolve", observed_resolve)

    def compile_round(_context, payload):
        calls["compile"] += 1
        identity = payload["unit"]
        return PlanArtifact(goal="Complete the collection and its gap", tasks=[
            PlanTask(task_id=identity, description=identity, capability="collect", payload=identity),
        ], metadata={"selection": "original", "round": identity})

    def collect(_context, identity):
        calls[identity] += 1
        return CapabilityResult(output={"unit": identity, "reference_id": f"ref-{identity}"},
            metadata={"evidence": identity}, artifacts=[WorkflowArtifact(
                path=f"evidence/{identity}.json", kind="reference", artifact_id=f"artifact-{identity}")])

    builder = WorkflowEngineBuilder().with_checkpoint_store(JsonlCheckpointStore(tmp_path / "progress.jsonl"))
    for name, handler in {"seed": lambda c, p: {"unit": "a"}, "compile": compile_round,
                          "collect": collect, "accept": lambda c, p: "accept",
                          "gap_input": lambda c, p: {"unit": "b"}, "done": lambda c, p: p}.items():
        builder.register_capability_spec(CapabilitySpec(name=name, kind="deterministic", recovery="safe_retry"), handler)
    workflow = (WorkflowBuilder("gap-round")
        .step("seed").plan("first", capability="compile", item_gate="accept")
        .step("gap_input").plan("gap", capability="compile", item_gate="accept")
        .step("done").build())
    result = await builder.register_workflow(workflow).build().run("gap-round", {})
    assert result.status == "completed", result
    plan = PlanArtifact.model_validate(result.read_output())
    assert calls == Counter({"compile": 2, "a": 1, "b": 1})
    assert [(t.task_id, t.output_ref, t.artifact_refs, t.result_metadata) for t in plan.tasks] == [
        ("a", "first.a", ["artifact-a"], {"evidence": "a"}),
        ("b", "gap.b", ["artifact-b"], {"evidence": "b"}),
    ]
    assert plan.metadata == {"selection": "original", "round": "b", "task_outputs": {
        "first.a": {"unit": "a", "reference_id": "ref-a"},
        "gap.b": {"unit": "b", "reference_id": "ref-b"},
    }}
    assert {"unit": "a", "reference_id": "ref-a"} in resolved  # the retained evidence, via the owner


@pytest.mark.asyncio
@pytest.mark.parametrize("claim", ["conflicting", "matching"])
async def test_native_plan_gap_round_checks_a_supplied_claim_against_retained_evidence(tmp_path, monkeypatch, claim):
    """S2-R2: in a gap round the accepted task's evidence is RETAINED by reference, yet a body the
    round's compiler supplies for it (metadata.task_outputs) is still a claim about accepted
    work. A conflicting claim is refused before any new task dispatch, leaving the original
    accepted evidence intact; a matching claim (like the honest no-body round above) runs on,
    checked by its canonical identity without decoding the accepted body."""
    from ai_workflow_engine import PlanArtifact, PlanTask
    from ai_workflow_engine.engine.checkpoints import NativeProgressError
    from ai_workflow_engine.run_values import RunValues

    original = {"unit": "a", "reference_id": "ref-a"}
    claimed = original if claim == "matching" else {"unit": "a", "reference_id": "forged"}
    calls, run_ids, resolved = Counter(), [], []
    owner_resolve = RunValues.resolve

    def observed_resolve(owner, ref):
        value = owner_resolve(owner, ref)
        resolved.append(value)
        return value

    monkeypatch.setattr(RunValues, "resolve", observed_resolve)

    def compile_round(context, payload):
        calls["compile"] += 1
        run_ids.append(context.run_context.workflow_id)
        identity = payload["unit"]
        metadata = {"selection": "original", "round": identity}
        if identity == "b":
            # The observed window is the gap round: gap_input's whole selection of the first plan
            # (D3) legitimately composed first.a before this compile ran.
            resolved.clear()
            metadata["task_outputs"] = {"first.a": claimed}
        return PlanArtifact(goal="Complete the collection and its gap", tasks=[
            PlanTask(task_id=identity, description=identity, capability="collect", payload=identity),
        ], metadata=metadata)

    def collect(_context, identity):
        calls[identity] += 1
        return CapabilityResult(output={"unit": identity, "reference_id": f"ref-{identity}"},
            metadata={"evidence": identity})

    store = JsonlCheckpointStore(tmp_path / "progress.jsonl")
    builder = WorkflowEngineBuilder().with_checkpoint_store(store)
    for name, handler in {"seed": lambda c, p: {"unit": "a"}, "compile": compile_round,
                          "collect": collect, "accept": lambda c, p: "accept",
                          "gap_input": lambda c, p: {"unit": "b"}}.items():
        builder.register_capability_spec(CapabilitySpec(name=name, kind="deterministic", recovery="safe_retry"), handler)
    # The run ends on the gap plan, so no node selects (composes) a plan during the run.
    workflow = (WorkflowBuilder("gap-claim")
        .step("seed").plan("first", capability="compile", item_gate="accept")
        .step("gap_input").plan("gap", capability="compile", item_gate="accept").build())
    engine = builder.register_workflow(workflow).build()
    encoded = json.dumps(original, separators=(",", ":")).encode()
    if claim == "conflicting":
        with pytest.raises(NativeProgressError, match="accepted history/evidence binding changed"):
            await engine.run("gap-claim", {})
        assert calls == Counter({"compile": 2, "a": 1})  # refused before any new dispatch
        progress = store.latest(run_ids[0]).data["fanout_progress"]
        assert set(progress) == {"first"}  # no gap round was admitted
        assert progress["first"]["accepted"]["0"]["output_ref"] == {
            "digest": hashlib.sha256(encoded).hexdigest(), "size": len(encoded)}
        assert original not in resolved and claimed not in resolved
        return
    result = await engine.run("gap-claim", {})
    assert result.status == "completed", result
    assert calls == Counter({"compile": 2, "a": 1, "b": 1})
    assert original not in resolved  # the claim was checked by identity, no accepted-body decode
    plan = PlanArtifact.model_validate(result.read_output())
    assert plan.metadata["task_outputs"] == {"first.a": original, "gap.b": {"unit": "b", "reference_id": "ref-b"}}


@pytest.mark.asyncio
@pytest.mark.parametrize("disposition,stopped", [("interrupt", "partial"), ("reject", "failed")])
async def test_g2_native_round_summary_survives_interrupt_and_registered_binding(tmp_path, monkeypatch,
                                                                                 disposition, stopped):
    """G2 W3 (A1c): a SERIAL gated round accepts a, then its gate stops on b (interrupt -> partial,
    or the reject control -> failed), so c is never dispatched and stays pending in the committed
    visit. The summary is exact, and it survives the registered durable pause and the delivered
    result, each bound in a cold engine, with zero value loads."""
    from ai_workflow_engine import PlanArtifact, PlanTask

    calls = Counter()

    def compile_round(_context, _payload):
        return PlanArtifact(goal="serial", tasks=[
            PlanTask(task_id=key, description=key, capability="collect", payload=key) for key in ("a", "b", "c")])

    def collect(_context, key):
        calls[key] += 1
        return {"unit": key}

    def gate_item(_context, payload):
        return "accept" if payload["task"]["task_id"] == "a" else disposition

    def build():
        coordinator = FileWaitCoordinator(tmp_path, clock=lambda: _NOW)
        builder = WorkflowEngineBuilder().with_wait_coordinator(coordinator, clock=lambda: _NOW)
        builder.with_checkpoint_store(coordinator.checkpoint_store(JsonlCheckpointStore(tmp_path / "progress.jsonl")))
        for name, handler in {"compile": compile_round, "collect": collect, "gate_item": gate_item,
                              "admission": lambda c, p: _Gate(status="answered" if c.metadata.get("resume_event") else "pending", data={}),
                              "expired": lambda c, p: p, "done": lambda c, p: {"done": True}}.items():
            builder.register_capability_spec(CapabilitySpec(name=name, kind="deterministic", recovery="safe_retry"), handler)
        return builder.register_workflow(WorkflowBuilder("serial-round")
            .plan("round", capability="compile", item_gate="gate_item")
            .wait("admission", wait_policy=DurableWaitPolicy(timeout_s=600), timeout_to="expired")
            .step("done").step("expired").build()).build()

    first = await build().run("serial-round", {})
    assert first.status == "requires_user_input" and first.wait_handle is not None, first
    assert calls == Counter({"a": 1, "b": 1})  # c was never dispatched
    expected = {"total": 3, "pending": 1, "in_progress": 0, "done": 1, "partial": 0, "failed": 0, "skipped": 0,
                stopped: 1}
    assert first.node("round").plan_summary.model_dump(exclude={"plan_version", "revision"}) == expected

    loads = []
    original = JsonlCheckpointStore.load_value

    def counting(self, namespace, digest):
        loads.append(digest)
        return original(self, namespace, digest)

    monkeypatch.setattr(JsonlCheckpointStore, "load_value", counting)
    paused = await build().bind_result(first.model_dump(mode="json"))  # registration association
    loads.clear()
    assert paused.node("round").plan_summary == first.node("round").plan_summary and loads == []
    outcome = await build().deliver_wait_event(first.wait_handle, WaitEvent(kind="signal", event_id="go", payload={"go": True}))
    assert outcome.kind == "executed" and outcome.run_result.status in {"completed", "partial"}, outcome
    delivered = await build().bind_result(outcome.run_result.model_dump(mode="json"))  # delivery commit
    loads.clear()
    assert delivered.node("round").plan_summary == first.node("round").plan_summary and loads == []


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["done", "partial", "failed", "skipped"])
async def test_native_plan_terminal_status_is_not_acceptance_proof(tmp_path, status):
    from ai_workflow_engine import PlanArtifact, PlanTask

    calls = Counter()

    def compile_round(_context, _payload):
        calls["compile"] += 1
        return PlanArtifact(goal="Forged terminal history must not execute", tasks=[
            PlanTask(task_id="a", description="a", capability="collect", payload="a", status=status),
        ])

    def collect(_context, _payload):
        calls["collect"] += 1
        return {"unit": "a"}

    coordinator = FileWaitCoordinator(tmp_path, clock=lambda: _NOW)
    builder = WorkflowEngineBuilder().with_wait_coordinator(coordinator, clock=lambda: _NOW)
    builder.with_checkpoint_store(coordinator.checkpoint_store(JsonlCheckpointStore(tmp_path / "progress.jsonl")))
    for name, handler in {"compile": compile_round, "collect": collect,
                          "admission": lambda c, p: _Gate(status="answered" if c.metadata.get("resume_event") else "pending", data={}),
                          "accept": lambda c, p: "accept", "expired": lambda c, p: p}.items():
        builder.register_capability_spec(CapabilitySpec(name=name, kind="deterministic", recovery="safe_retry"), handler)
    workflow = (WorkflowBuilder("forged-round")
        .wait("admission", wait_policy=DurableWaitPolicy(timeout_s=600), timeout_to="expired")
        .plan("collect_round", capability="compile", item_gate="accept")
        .step("expired").build())
    engine = builder.register_workflow(workflow).build()
    initial = await engine.run("forged-round", {})
    outcome = await engine.deliver_wait_event(initial.wait_handle, WaitEvent(kind="signal", event_id="start", payload={"start": True}))
    assert outcome.retryable and outcome.refusal_reason == "progress_unavailable", outcome
    assert outcome.wait_status != "failed" and calls == Counter({"compile": 1})


@pytest.mark.asyncio
async def test_native_plan_completed_identical_rounds_have_distinct_effect_keys(tmp_path):
    from ai_workflow_engine import PlanArtifact, PlanTask

    keys = []

    def seed(_context, _payload):
        # Deliberately identical public round bytes: completion, not object identity,
        # separates a new round from recovery of an interrupted one.
        return PlanArtifact(goal="Collect again", tasks=[
            PlanTask(task_id="same", description="same", capability="collect", payload="same"),
        ])

    def collect(context, payload):
        key = context.metadata["work_idempotency"]
        assert key not in keys, "a completed round must not reuse the previous effect key"
        keys.append(key)
        return {"unit": payload}

    builder = WorkflowEngineBuilder().with_checkpoint_store(JsonlCheckpointStore(tmp_path / "progress.jsonl"))
    for name, handler in {"seed": seed, "collect": collect, "accept": lambda c, p: "accept",
                          "route": lambda c, p: "again" if len(keys) < 2 else "done",
                          "done": lambda c, p: p}.items():
        builder.register_capability_spec(CapabilitySpec(name=name, kind="deterministic", recovery="idempotent"), handler)
    workflow = (WorkflowBuilder("repeat-round").step("seed")
        .plan("collect_round", capability="seed", input_key="seed", item_gate="accept")
        .branch("route", {"again": "seed", "done": "done"}, bounds={"again": 2})
        .step("done").build())
    result = await builder.register_workflow(workflow).build().run("repeat-round", {})
    assert result.status == "completed", result
    assert len(keys) == 2 and len(set(keys)) == 2


@pytest.mark.parametrize("state_mib,units", [(1, 2), (40, 128)])
def test_native_plan_collection_record_cost(tmp_path, request, state_mib, units):
    """Collection-sized synthetic state; no full audit/body or timing-as-correctness bar."""
    selected = any("test_native_plan_collection_record_cost" in str(arg) for arg in request.config.args)
    if state_mib > 1 and not selected:
        pytest.skip("select the bounded collection cost node explicitly through ./test.sh")
    report = {"state_mib": state_mib, "units": units,
              "shape": "synthetic shared collection input + small independent task results",
              "actual_normal_collection_state_bytes": None, "modes": {}}
    for mode in ("ungated", "gated"):
        root = tmp_path / mode
        root.mkdir()
        _native_plan_options(root, admission=True, record_cost=True,
            ungated_plan=mode == "ungated", state_bytes=state_mib * 1024 * 1024,
            items=[f"unit-{i:03}" for i in range(units)])
        assert _run_phase(root, "admit", fanout=True)["status"] == "requires_user_input"
        result = _run_phase(root, "continue", fanout=True, timeout=360)
        assert result["status"] == "completed", result
        assert len(result["output"]["content"]["units"]) == units
        rows = [json.loads(line) for line in (root / "record-cost.jsonl").read_text().splitlines()]
        rows = [row for row in rows if row["node"] == "units" and not row["usage_only"]]
        total = json.loads((root / "continue-total-cost.json").read_text())
        report["modes"][mode] = {"records": len(rows), "record_cpu_s": sum(v["cpu_s"] for v in rows),
            "record_wall_s": sum(v["wall_s"] for v in rows), "max_record_cpu_s": max(v["cpu_s"] for v in rows),
            "max_record_wall_s": max(v["wall_s"] for v in rows), "round": total}
    old, new = report["modes"]["ungated"], report["modes"]["gated"]
    report["added_records"] = new["records"] - old["records"]
    assert report["added_records"] == 2 * units + 1
    assert new["round"]["coordinator_bytes"] < 65536, "large state belongs in immutable values, not coordinator control"
    (tmp_path / "collection-record-cost.json").write_text(json.dumps(report, indent=2))
    if selected:
        destination = Path(__file__).resolve().parents[3] / "infra/test-results/durable-continuation-20261016"
        (destination / f"M2-collection-record-cost-{state_mib}-{units}.json").write_text(json.dumps(report, indent=2))


@pytest.mark.parametrize("fanout", [False, True], ids=["sequential", "fanout"])
def test_current_public_expression_ordinary_whole_sequence(tmp_path, fanout):
    result = _run_phase(tmp_path, "ordinary", fanout=fanout)
    assert result["status"] == "completed", result
    assert Counter(c["stage"] for c in _calls(tmp_path)) == Counter(
        ["prepare", "A", "B", "C", "aggregate", "validate", "final", "publish"],
    )
    assert result["output"] == json.loads((tmp_path / "publication.json").read_text())


def test_current_public_expression_quota_wait_fresh_process_continue(tmp_path):
    stopped = _run_phase(tmp_path, "start")
    assert stopped["status"] == "requires_user_input", stopped
    assert stopped["snapshot"] is None and stopped["wait_handle"]
    assert [c["stage"] for c in _calls(tmp_path)] == ["prepare", "A", "B"]
    assert not (tmp_path / "publication.json").exists()
    resumed = _run_phase(tmp_path, "continue")
    assert resumed["status"] == "completed", resumed
    calls = _calls(tmp_path)
    assert len({c["pid"] for c in calls}) == 2
    assert Counter(c["stage"] for c in calls) == Counter(
        ["prepare", "A", "B", "B", "C", "aggregate", "validate", "final", "publish"],
    )
    assert resumed["output"] == json.loads((tmp_path / "publication.json").read_text())


def test_current_public_expression_fanout_stops_queued_affected_work(tmp_path):
    stopped = _run_phase(tmp_path, "start", fanout=True)
    assert stopped["status"] == "requires_user_input", stopped
    assert [c["stage"] for c in _calls(tmp_path)] == ["prepare", "A", "B"], (
        "a typed quota result must stop queued affected C before the declared wait"
    )


def test_current_public_expression_fanout_continue_reuses_accepted_items(tmp_path):
    stopped = _run_phase(tmp_path, "start", fanout=True)
    assert stopped["status"] == "requires_user_input", stopped
    resumed = _run_phase(tmp_path, "continue", fanout=True)
    assert resumed["status"] == "completed", resumed
    calls = Counter(c["stage"] for c in _calls(tmp_path))
    assert calls["A"] == 1, "native continuation must not repeat accepted fanout A"
    assert calls["B"] == 2
    assert calls["C"] == 1


@pytest.mark.parametrize("selection", [{"model": "fixture-v2"}, {"effort": "low"}, {"provider": "other-fixture"}], ids=["model", "effort", "provider"])
def test_current_public_expression_refuses_changed_effective_selection(tmp_path, selection):
    assert _run_phase(tmp_path, "start")["status"] == "requires_user_input"
    before = _calls(tmp_path)
    resumed = _run_phase(tmp_path, "continue", **selection)
    assert resumed["status"] == "refused", {"result": resumed, "calls": _calls(tmp_path)}
    assert _calls(tmp_path) == before, "changed effective selection must be refused BEFORE dispatch"
    assert resumed["delivery"]["retryable"]
    assert resumed["delivery"]["refusal_reason"] == "definition_mismatch"
    assert resumed["delivery"]["wait_status"] == "pending"
    assert resumed["delivery"]["attempt"] == 0
    assert _run_phase(tmp_path, "matching-release")["status"] == "completed"


def test_current_public_expression_checkpoints_accepted_work_before_process_loss(tmp_path):
    crashed = _invoke_phase(tmp_path, "crash")
    assert crashed.returncode == 37, crashed.stdout + crashed.stderr
    calls = _calls(tmp_path)
    assert [c["stage"] for c in calls] == ["prepare", "A", "B"]
    accepted = next(c for c in calls if c["stage"] == "A")
    saved = _progress(tmp_path, accepted["run_id"])
    assert saved is not None, "configured native checkpoint store must retain committed A before B/process loss"
    assert saved.data["cursor"] == {"node_id": "B", "position": "before"}
    from ai_workflow_engine import MachineSnapshot
    position = MachineSnapshot.model_validate_json(saved.data["snapshot_json"])
    assert position.node_status["A"] == "accepted"
    # S1: the accepted output is a reference; its committed body lives in the run's value store.
    store = JsonlCheckpointStore(tmp_path / "progress.jsonl")
    assert store.load_value(accepted["run_id"], position.node_outputs["A"].digest)["values"] == [{"id": "A", "value": "a"}]


def test_changed_declared_work_contract_refuses_before_claim_or_dispatch(tmp_path):
    assert _run_phase(tmp_path, "start", fanout=True)["status"] == "requires_user_input"
    before = _calls(tmp_path)
    before_state = (tmp_path / "coordinator.json").read_bytes()
    (tmp_path / "scenario.json").write_text(json.dumps({"contract_revision": "v2"}))
    refused = _run_phase(tmp_path, "continue", fanout=True)
    assert refused["status"] == "refused" and refused["delivery"]["refusal_reason"] == "definition_mismatch"
    assert refused["delivery"]["retryable"] and refused["delivery"]["attempt"] == 0
    assert _calls(tmp_path) == before and (tmp_path / "coordinator.json").read_bytes() == before_state


@pytest.mark.parametrize("phase,exit_code", [("crash", 37), ("crash-after-A", 38)])
def test_claimed_crash_recovery_uses_native_before_or_after_cursor(tmp_path, phase, exit_code):
    (tmp_path / "scenario.json").write_text(json.dumps({"admission": True}))
    initial = _run_phase(tmp_path, "admit")
    assert initial["status"] == "requires_user_input"
    assert not (tmp_path / "calls.jsonl").exists()
    crashed = _invoke_phase(tmp_path, phase)
    assert crashed.returncode == exit_code, crashed.stdout + crashed.stderr
    (tmp_path / "now.txt").write_text((_NOW + timedelta(hours=4)).isoformat())
    before_calls = _calls(tmp_path)
    before_state = (tmp_path / "coordinator.json").read_bytes()
    conflict = _run_phase(tmp_path, "wrong-event")
    assert conflict["status"] == "refused", conflict
    assert _calls(tmp_path) == before_calls and (tmp_path / "coordinator.json").read_bytes() == before_state
    resumed = _run_phase(tmp_path, "continue")
    assert resumed["status"] == "completed", resumed
    calls = Counter(c["stage"] for c in _calls(tmp_path))
    assert calls["prepare"] == calls["A"] == calls["C"] == 1
    assert calls["B"] == (2 if phase == "crash" else 1)
    assert calls["aggregate"] == calls["validate"] == calls["final"] == calls["publish"] == 1
    assert resumed["output"] == json.loads((tmp_path / "publication.json").read_text())


def test_claimed_crash_refuses_unknown_action_without_safe_disposition(tmp_path):
    (tmp_path / "scenario.json").write_text(json.dumps({"admission": True, "unsafe": "B"}))
    assert _run_phase(tmp_path, "admit")["status"] == "requires_user_input"
    assert _invoke_phase(tmp_path, "crash").returncode == 37
    before = _calls(tmp_path)
    (tmp_path / "now.txt").write_text((_NOW + timedelta(hours=4)).isoformat())
    refused = _run_phase(tmp_path, "continue")
    assert refused["status"] == "refused", refused
    assert "unknown in-flight" in refused["delivery"]["detail"]
    assert _calls(tmp_path) == before


def test_process_loss_inside_opaque_child_does_not_silently_replay_unknown_child_effects(tmp_path):
    (tmp_path / "scenario.json").write_text(json.dumps({"admission": True, "opaque_child": True}))
    assert _run_phase(tmp_path, "admit")["status"] == "requires_user_input"
    crashed = _invoke_phase(tmp_path, "crash")
    assert crashed.returncode == 37, crashed.stdout + crashed.stderr
    before = _calls(tmp_path)
    (tmp_path / "now.txt").write_text((_NOW + timedelta(hours=4)).isoformat())
    refused = _run_phase(tmp_path, "continue")
    assert refused["status"] == "refused", refused
    assert refused["delivery"]["retryable"] and refused["delivery"]["refusal_reason"] == "unsafe_recovery"
    assert _calls(tmp_path) == before


def test_unknown_idempotent_mutation_retries_same_work_key_and_finishes_publication(tmp_path):
    (tmp_path / "scenario.json").write_text(json.dumps({"admission": True, "idempotent": "B"}))
    admitted = _run_phase(tmp_path, "admit")
    assert admitted["status"] == "requires_user_input"
    crashed = _invoke_phase(tmp_path, "crash")
    assert crashed.returncode == 37, crashed.stdout + crashed.stderr
    effect = (tmp_path / "idempotent-effect.json").read_bytes()
    (tmp_path / "now.txt").write_text((_NOW + timedelta(hours=4)).isoformat())
    recovered = _run_phase(tmp_path, "continue")
    assert recovered["status"] == "completed", recovered
    assert (tmp_path / "idempotent-effect.json").read_bytes() == effect
    assert json.loads(effect)["mutations"] == 1
    assert Counter(c["stage"] for c in _calls(tmp_path)) == Counter([
        "prepare", "A", "B", "B", "C", "aggregate", "validate", "final", "publish",
    ])
    unknown = [event for event in recovered["usage"]["events"] if event["metadata"].get("unknown_inflight")]
    assert len(unknown) == 1 and unknown[0]["metadata"]["active_elapsed_unknown"]
    assert recovered["output"] == json.loads((tmp_path / "publication.json").read_text())


@pytest.mark.parametrize("native_plan", [False, True], ids=["scalar", "native-plan"])
@pytest.mark.parametrize("worker_cap", [3, 4])
def test_reclaimed_worker_calls_remain_cumulative_and_do_not_receive_fresh_cap(tmp_path, worker_cap, native_plan):
    (tmp_path / "scenario.json").write_text(json.dumps({"native_plan": native_plan,
        "admission": True, "idempotent": "B", "worker_kind": True,
        "limits": {"max_worker_calls": worker_cap},
        "phase_limits": {"continue": {"max_worker_calls": 100}},
    }))
    assert _run_phase(tmp_path, "admit", fanout=native_plan)["status"] == "requires_user_input"
    crashed = _invoke_phase(tmp_path, "crash", fanout=native_plan)
    assert crashed.returncode == 37, crashed.stdout + crashed.stderr
    effect = (tmp_path / "idempotent-effect.json").read_bytes()
    (tmp_path / "now.txt").write_text((_NOW + timedelta(hours=4)).isoformat())
    result = _run_phase(tmp_path, "continue", fanout=native_plan)
    assert (tmp_path / "idempotent-effect.json").read_bytes() == effect
    assert result["usage"]["worker_call_count"] == worker_cap
    calls = Counter(call["stage"] for call in _calls(tmp_path))
    assert calls["A"] == 1 and calls["B"] == 2
    if worker_cap == 3:
        assert result["status"] != "completed" and calls["C"] == 0
        assert not (tmp_path / "publication.json").exists()
    else:
        assert result["status"] == "completed" and calls["C"] == 1
        assert result["output"] == json.loads((tmp_path / "publication.json").read_text())


async def test_raw_private_cursor_cannot_bypass_durable_claim_even_with_a_bare_checkpoint_port(tmp_path):
    # The public resume door must enforce this itself, not merely depend on the
    # production adapter rejecting a later write. A store is NOT a claim.
    (tmp_path / "scenario.json").write_text(json.dumps({"admission": True, "unfenced_test_store": True}))
    admitted = _run_phase(tmp_path, "admit")
    assert admitted["status"] == "requires_user_input"
    assert _invoke_phase(tmp_path, "crash").returncode == 37
    before = _calls(tmp_path)
    before_state = (tmp_path / "coordinator.json").read_bytes()
    saved = _progress(tmp_path, admitted["wait_handle"]["run_id"])
    from ai_workflow_engine import MachineSnapshot
    cursor = MachineSnapshot.model_validate_json(saved.data["snapshot_json"])
    assert cursor.suspended_node == "B" and cursor.durable_wait_id is None
    engine = _engine(tmp_path, "continue")
    # S1: the journal's cursor is COMPACT (references; this engine has the run's value store),
    # so present it as such — the resume DOOR itself must refuse it, not a portable export.
    with pytest.raises((RuntimeError, ValueError), match="claim|private|suspension"):
        await engine.resume(cursor.model_dump_json(), {"continue": True})
    assert _calls(tmp_path) == before
    assert (tmp_path / "coordinator.json").read_bytes() == before_state
    assert not (tmp_path / "publication.json").exists()


@pytest.mark.parametrize("damage", [None, "accepted_output", "active_elapsed"])
async def test_public_local_wait_remains_resumable_with_native_progress_and_file_composition(tmp_path, damage):
    from ai_workflow_engine import LocalWaitPolicy

    def build():
        coordinator = FileWaitCoordinator(tmp_path, clock=lambda: _NOW)
        builder = WorkflowEngineBuilder().with_wait_coordinator(coordinator, clock=lambda: _NOW)
        builder.with_checkpoint_store(coordinator.checkpoint_store(JsonlCheckpointStore(tmp_path / "progress.jsonl")))
        async def gate(context, payload):
            _log(tmp_path, "local-gate")
            return _Gate(status="answered" if context.metadata.get("resume_event") else "pending", data={"retained": "A"})
        async def finish(context, payload):
            _log(tmp_path, "local-finish")
            return {**_data(payload), "finished": True}
        builder.register_capability("local-gate", gate, kind="deterministic")
        builder.register_capability("local-finish", finish, kind="deterministic")
        builder.register_workflow(WorkflowBuilder("local-with-progress").human(
            "local-gate", wait_policy=LocalWaitPolicy(),
        ).step("local-finish").build())
        return builder.build()

    initial = await build().run("local-with-progress", {})
    assert initial.status == "requires_user_input" and initial.snapshot is not None
    if damage is not None:
        if damage == "accepted_output":  # S1: a different but VALID accepted reference
            update = {"payload": initial.snapshot.values_owner.publish(
                {"retained": "tampered"}, node="local-gate", slot="output")}
        else:
            update = {"active_elapsed_s": 0.0}
        doctored = initial.snapshot.model_copy(update=update)
        with pytest.raises(ValueError, match="conflicts with committed"):
            await build().resume(doctored.to_json(), {"continue": True})
        assert [call["stage"] for call in _calls(tmp_path)] == ["local-gate"]
        return
    result = await build().resume(initial.snapshot.to_json(), {"continue": True})
    assert result.status == "completed" and result.read_output() == {"retained": "A", "finished": True}
    assert Counter(c["stage"] for c in _calls(tmp_path)) == Counter(["local-gate", "local-gate", "local-finish"])


def test_repeated_interruptions_and_cancel_retain_accepted_items(tmp_path):
    assert _run_phase(tmp_path, "start", fanout=True)["status"] == "requires_user_input"
    assert _run_phase(tmp_path, "stop-again", fanout=True)["status"] == "requires_user_input"
    assert _run_phase(tmp_path, "cancel", fanout=True)["status"] == "cancelled"
    assert Counter(c["stage"] for c in _calls(tmp_path)) == Counter(["prepare", "A", "B", "B", "B"])
    assert not (tmp_path / "publication.json").exists()
    (tmp_path / "now.txt").write_text((_NOW + timedelta(hours=4)).isoformat())
    resumed = _run_phase(tmp_path, "continue", fanout=True)
    assert resumed["status"] == "completed", resumed
    assert Counter(c["stage"] for c in _calls(tmp_path)) == Counter(
        ["prepare", "A", "B", "B", "B", "B", "C", "aggregate", "validate", "final", "publish"],
    )


@pytest.mark.parametrize("stop_phase", ["start", "partial", "failed"])
def test_mixed_out_of_order_active_siblings_commit_and_queued_item_stays_pending(tmp_path, stop_phase):
    (tmp_path / "scenario.json").write_text(json.dumps({
        "items": ["A", "B", "C", "D"], "max_parallel": 3,
        "delays": {"A": 0.04, "B": 0.01, "C": 0.02},
    }))
    stopped = _run_phase(tmp_path, stop_phase, fanout=True)
    assert stopped["status"] == "requires_user_input", stopped
    assert Counter(c["stage"] for c in _calls(tmp_path)) == Counter(["prepare", "A", "B", "C"])
    handle = stopped["wait_handle"]
    saved = _progress(tmp_path, handle["run_id"])
    accepted = saved.data["fanout_progress"]["units"]["accepted"]
    assert list(sorted(accepted)) == ["0", "2"]
    # S1: an accepted item names its committed body by reference in the run's value store.
    store = JsonlCheckpointStore(tmp_path / "progress.jsonl")
    accepted_body = {index: store.load_value(handle["run_id"], accepted[index]["output_ref"]["digest"])
                     for index in ("0", "2")}
    assert accepted_body["0"]["id"] == "A"
    assert accepted_body["2"]["id"] == "C"
    resumed = _run_phase(tmp_path, "continue", fanout=True)
    assert resumed["status"] == "completed", resumed
    assert Counter(c["stage"] for c in _calls(tmp_path)) == Counter(
        ["prepare", "A", "B", "C", "B", "D", "aggregate", "validate", "final", "publish"],
    )
    assert [unit["id"] for unit in resumed["output"]["content"]["units"]] == ["A", "B", "C", "D"]


def test_two_fresh_process_continue_deliveries_have_one_execution_owner(tmp_path):
    (tmp_path / "scenario.json").write_text(json.dumps({"delays": {"B": 0.1}}))
    assert _run_phase(tmp_path, "start", fanout=True)["status"] == "requires_user_input"
    commands = [
        [sys.executable, str(Path(__file__).resolve()), str(tmp_path), phase, "1", "fixture-v1", "max"]
        for phase in ("continue-one", "continue-two")
    ]
    processes = [subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) for command in commands]
    for process in processes:
        stdout, stderr = process.communicate(timeout=_CHILD_TIMEOUT_S)
        assert process.returncode == 0, stdout + stderr
    results = [json.loads((tmp_path / (phase + ".json")).read_text()) for phase in ("continue-one", "continue-two")]
    assert sorted(result["status"] for result in results) == ["completed", "refused"]
    assert Counter(c["stage"] for c in _calls(tmp_path)) == Counter(
        ["prepare", "A", "B", "B", "C", "aggregate", "validate", "final", "publish"],
    )
    before = _calls(tmp_path)
    duplicate = _run_phase(tmp_path, "continue", fanout=True)
    assert duplicate["status"] == "refused" and duplicate["delivery"]["kind"] == "duplicate"
    assert _calls(tmp_path) == before


def test_retryable_publication_failure_does_not_repeat_any_accepted_review(tmp_path):
    (tmp_path / "scenario.json").write_text(json.dumps({"publication_retry": True}))
    stopped = _run_phase(tmp_path, "publication-fail", fanout=True)
    assert stopped["status"] == "requires_user_input", stopped
    assert not (tmp_path / "publication.json").exists()
    assert Counter(c["stage"] for c in _calls(tmp_path)) == Counter(
        ["prepare", "A", "B", "C", "aggregate", "validate", "final", "publish"],
    )
    resumed = _run_phase(tmp_path, "continue", fanout=True)
    assert resumed["status"] == "completed", resumed
    assert Counter(c["stage"] for c in _calls(tmp_path)) == Counter(
        ["prepare", "A", "B", "C", "aggregate", "validate", "final", "publish", "publish"],
    )
    assert resumed["output"] == json.loads((tmp_path / "publication.json").read_text())


@pytest.mark.parametrize("native_plan", [False, True], ids=["fanout", "native-plan"])
def test_hours_suspended_keep_cumulative_cost_tokens_missing_usage_and_active_time(tmp_path, native_plan):
    (tmp_path / "scenario.json").write_text(json.dumps({
        "native_plan": native_plan, "usage": True, "missing_usage": "B", "limits": {"timeout_s": 10.0},
    }))
    stopped = _run_phase(tmp_path, "start", fanout=True)
    assert stopped["status"] == "requires_user_input", stopped
    before = WorkflowUsageSummary.model_validate(stopped["usage"])
    assert before.text_call_count == 2 and before.total_tokens == 15
    assert before.metered_usd == 0.01
    initial = _progress(tmp_path, stopped["wait_handle"]["run_id"])
    from ai_workflow_engine import MachineSnapshot
    before_position = MachineSnapshot.model_validate_json(initial.data["snapshot_json"])
    (tmp_path / "now.txt").write_text((_NOW + timedelta(hours=4)).isoformat())
    resumed = _run_phase(tmp_path, "continue", fanout=True)
    assert resumed["status"] == "completed", resumed
    after = WorkflowUsageSummary.model_validate(resumed["usage"])
    assert after.text_call_count == 4 and after.total_tokens == 30
    assert after.metered_usd == 0.02
    assert [event.model_dump() for event in after.events[:2]] == [event.model_dump() for event in before.events]
    assert sum(event.usage_error == "usage_event_missing" for event in after.events) == 2
    latest = _progress(tmp_path, stopped["wait_handle"]["run_id"])
    final_position = MachineSnapshot.model_validate_json(latest.data["snapshot_json"])
    assert before_position.active_elapsed_s <= final_position.active_elapsed_s < 5.0
    assert final_position.run_timeout_s == 10.0


def test_uncapped_native_progress_measures_active_duration_without_adding_a_timeout(tmp_path):
    from ai_workflow_engine import MachineSnapshot

    (tmp_path / "scenario.json").write_text(json.dumps({"delays": {"A": 0.03, "B": 0.01}}))
    stopped = _run_phase(tmp_path, "start", fanout=True)
    assert stopped["status"] == "requires_user_input"
    path = JsonlCheckpointStore(tmp_path / "progress.jsonl")
    before = MachineSnapshot.model_validate_json(_progress(tmp_path, stopped["wait_handle"]["run_id"]).data["snapshot_json"])
    assert before.run_timeout_s is None and before.active_elapsed_s >= 0.04
    (tmp_path / "now.txt").write_text((_NOW + timedelta(hours=4)).isoformat())
    resumed = _run_phase(tmp_path, "continue", fanout=True)
    assert resumed["status"] == "completed", resumed
    after = MachineSnapshot.model_validate_json(_progress(tmp_path, stopped["wait_handle"]["run_id"]).data["snapshot_json"])
    assert after.run_timeout_s is None
    assert before.active_elapsed_s + 0.01 <= after.active_elapsed_s < 5.0


@pytest.mark.parametrize("native_plan", [False, True], ids=["fanout", "native-plan"])
@pytest.mark.parametrize("limits", [{"max_text_calls": 3}, {"max_estimated_usd": 0.025}])
def test_continuation_near_native_budget_does_not_receive_fresh_allowance(tmp_path, limits, native_plan):
    (tmp_path / "scenario.json").write_text(json.dumps({"native_plan": native_plan, "usage": True, "limits": limits}))
    assert _run_phase(tmp_path, "start", fanout=True)["status"] == "requires_user_input"
    resumed = _run_phase(tmp_path, "continue", fanout=True)
    assert resumed["status"] != "completed", resumed
    assert not (tmp_path / "publication.json").exists()
    calls = Counter(c["stage"] for c in _calls(tmp_path))
    assert calls["A"] == 1 and calls["C"] == 0


async def test_file_coordinator_full_wait_conformance(tmp_path):
    from ai_workflow_engine.testing.wait_contract import run_wait_registration_conformance

    def factory():
        return FileWaitCoordinator(tmp_path, clock=lambda: _NOW)

    await run_wait_registration_conformance(factory, reconnect=factory, clock=lambda: _NOW)
    assert (tmp_path / "coordinator.json").stat().st_mode & 0o777 == 0o600


async def test_file_coordinator_fences_stale_progress_after_reclaim(tmp_path):
    from ai_workflow_engine.engine.checkpoints import NativeProgressError
    from ai_workflow_engine.models import WorkflowCheckpoint
    from ai_workflow_engine.testing.wait_contract import _record, _snapshot_json, _definition_json

    coordinator = FileWaitCoordinator(tmp_path, clock=lambda: _clock(tmp_path))
    record = _record(_NOW)
    receipt = await coordinator.register(record, _snapshot_json(), _definition_json())
    event = WaitEvent(kind="signal", event_id="continue")
    first = await coordinator.claim_event(record.wait_id, event,
        registration_id=receipt.registration_id, lease_until=_NOW + timedelta(seconds=1))
    store = coordinator.checkpoint_store(JsonlCheckpointStore(tmp_path / "progress.jsonl"))

    def checkpoint(claim, index):
        return WorkflowCheckpoint(workflow_id=record.run_id, workflow_type=record.workflow_id,
            session_id=record.run_id, step_index=index, data={"delivery": {
                "wait_id": record.wait_id, "event_id": event.event_id, "wait_version": claim.wait_version,
            }})

    store.save(checkpoint(first.claim, 0))
    (tmp_path / "now.txt").write_text((_NOW + timedelta(seconds=2)).isoformat())
    other = FileWaitCoordinator(tmp_path, clock=lambda: _clock(tmp_path))
    reclaimed = await other.claim_event(record.wait_id, event,
        registration_id=receipt.registration_id, lease_until=_NOW + timedelta(seconds=60))
    assert reclaimed.kind == "claimed" and reclaimed.claim.wait_version > first.claim.wait_version
    with pytest.raises(NativeProgressError, match="stale claimant"):
        store.save(checkpoint(first.claim, 1))
    assert store.latest(record.run_id).step_index == 0
    other.checkpoint_store(JsonlCheckpointStore(tmp_path / "progress.jsonl")).save(checkpoint(reclaimed.claim, 1))
    with pytest.raises(ValueError, match="stale claimant"):
        await coordinator.complete(record.wait_id, first.claim, resolution_kind="signal")
    assert store.latest(record.run_id).step_index == 1


@pytest.mark.parametrize("damage", ["corrupt", "resigned"])
async def test_file_coordinator_checks_predecessor_digest_under_the_claim_lock(tmp_path, damage):
    from ai_workflow_engine.engine.checkpoints import NativeProgressError
    from ai_workflow_engine.models import WorkflowCheckpoint
    from ai_workflow_engine.testing.wait_contract import _record, _snapshot_json, _definition_json

    coordinator = FileWaitCoordinator(tmp_path, clock=lambda: _NOW)
    record = _record(_NOW)
    receipt = await coordinator.register(record, _snapshot_json(), _definition_json())
    event = WaitEvent(kind="signal", event_id="continue")
    claimed = await coordinator.claim_event(record.wait_id, event,
        registration_id=receipt.registration_id, lease_until=_NOW + timedelta(seconds=60))
    path = tmp_path / "progress.jsonl"
    store = coordinator.checkpoint_store(JsonlCheckpointStore(path))
    data = {"schema_version": CompiledProgressJournal.schema, "accepted": "original", "delivery": {
        "wait_id": record.wait_id, "event_id": event.event_id, "wait_version": claimed.claim.wait_version,
    }}
    digest = CompiledProgressJournal._digest(data)
    first = WorkflowCheckpoint(workflow_id=record.run_id, workflow_type=record.workflow_id,
        session_id=record.run_id, step_index=0, data=data,
        metadata={"content_sha256": digest, "previous_content_sha256": None})
    store.save(first)
    candidate_data = {**data, "accepted": "next"}
    candidate = first.model_copy(update={"step_index": 1, "data": candidate_data,
        "metadata": {"content_sha256": CompiledProgressJournal._digest(candidate_data),
                     "previous_content_sha256": digest}})
    tampered = json.loads(path.read_text())
    tampered["data"]["accepted"] = "changed without advancing revision"
    if damage == "resigned":
        tampered["metadata"]["content_sha256"] = CompiledProgressJournal._digest(tampered["data"])
    path.write_text(json.dumps(tampered) + "\n")
    before = path.read_bytes()
    with pytest.raises(NativeProgressError):
        store.save(candidate)
    assert path.read_bytes() == before


@pytest.mark.parametrize("phase,exit_code", [("value-before-fsync-crash", 44), ("value-committed-crash", 43)])
async def test_private_wait_value_process_loss_grants_no_registration_and_keeps_orphans(tmp_path, phase, exit_code):
    from ai_workflow_engine.testing.wait_contract import _record, _snapshot_json, _definition_json

    crashed = _invoke_phase(tmp_path, phase)
    assert crashed.returncode == exit_code, crashed.stdout + crashed.stderr
    fresh = FileWaitCoordinator(tmp_path, clock=lambda: _NOW)
    assert await fresh.get("w-1") is None and await fresh.load_receipt("w-1") is None
    assert await fresh.load_snapshot("w-1") is None
    orphans = {p: p.read_bytes() for p in (tmp_path / "wait-values").rglob("*") if p.is_file()}
    assert orphans and sum(map(len, orphans.values())) > 0
    assert not (tmp_path / "coordinator.json").exists()
    receipt = await fresh.register(_record(_NOW), _snapshot_json(), _definition_json())
    assert receipt.registration_id and (await fresh.get("w-1")).status == "pending"
    assert await fresh.load_snapshot("w-1") == _snapshot_json()
    assert {p: p.read_bytes() for p in orphans} == orphans


async def test_file_coordinator_real_process_loss_after_registration_and_terminal_commit(tmp_path):
    from ai_workflow_engine.testing.wait_contract import _record, _snapshot_json, _definition_json

    assert _invoke_phase(tmp_path, "registration-committed-crash").returncode == 40
    fresh = FileWaitCoordinator(tmp_path, clock=lambda: _NOW)
    assert await fresh.get("w-1") == _record(_NOW)
    assert await fresh.load_snapshot("w-1") == _snapshot_json()
    assert await fresh.load_definition("w-1") == _definition_json()
    receipt = await fresh.load_receipt("w-1")
    assert receipt.adapter_id == "file"
    assert _invoke_phase(tmp_path, "completion-committed-crash").returncode == 41
    after = FileWaitCoordinator(tmp_path, clock=lambda: _NOW)
    assert (await after.get("w-1")).status == "completed"
    duplicate = await after.claim_event("w-1", WaitEvent(kind="signal", event_id="persisted-event"),
        registration_id=receipt.registration_id, lease_until=_NOW + timedelta(seconds=60))
    assert duplicate.kind == "duplicate" and duplicate.record.resume_attempts == 1


async def test_unreclaimed_claim_retains_version_authority_without_extra_execution_timeout(tmp_path):
    from ai_workflow_engine.engine.checkpoints import NativeProgressError
    from ai_workflow_engine.models import WorkflowCheckpoint
    from ai_workflow_engine.testing.wait_contract import _record, _snapshot_json, _definition_json

    coordinator = FileWaitCoordinator(tmp_path, clock=lambda: _NOW)
    record = _record(_NOW)
    receipt = await coordinator.register(record, _snapshot_json(), _definition_json())
    claimed = await coordinator.claim_event(record.wait_id, WaitEvent(kind="signal", event_id="long-work"),
        registration_id=receipt.registration_id, lease_until=_NOW - timedelta(seconds=1))
    store = coordinator.checkpoint_store(JsonlCheckpointStore(tmp_path / "progress.jsonl"))
    checkpoint = WorkflowCheckpoint(workflow_id=record.run_id, workflow_type=record.workflow_id,
        session_id=record.run_id, data={"delivery": {
            "wait_id": record.wait_id, "event_id": "long-work", "wait_version": claimed.claim.wait_version,
        }})
    store.save(checkpoint)
    terminal = await coordinator.complete(record.wait_id, claimed.claim, resolution_kind="signal")
    assert terminal.status == "completed"
    with pytest.raises(NativeProgressError, match="stale claimant"):
        store.save(checkpoint.model_copy(update={"step_index": 1}))
    assert store.latest(record.run_id).step_index == 0


async def test_file_coordinator_failed_atomic_replace_exposes_no_partial_registration(tmp_path, monkeypatch):
    from ai_workflow_engine.testing.wait_contract import _record, _snapshot_json, _definition_json

    coordinator = FileWaitCoordinator(tmp_path, clock=lambda: _NOW)
    def failed_replace(*args):
        raise OSError("injected atomic commit failure")
    with monkeypatch.context() as patch:
        patch.setattr("ai_workflow_engine.file_waits.os.replace", failed_replace)
        with pytest.raises(OSError, match="atomic commit failure"):
            await coordinator.register(_record(_NOW), _snapshot_json(), _definition_json())
    fresh = FileWaitCoordinator(tmp_path, clock=lambda: _NOW)
    assert await fresh.get("w-1") is None
    assert await fresh.load_snapshot("w-1") is None
    assert await fresh.load_receipt("w-1") is None
    assert await fresh.load_definition("w-1") is None
    assert not list(tmp_path.glob("coordinator-*.tmp"))
    await fresh.register(_record(_NOW), _snapshot_json(), _definition_json())
    assert (await coordinator.get("w-1")).status == "pending"


@pytest.mark.parametrize("fanout", [False, True])
def test_claimed_crash_after_next_wait_registration_reuses_exact_pending_wait(tmp_path, fanout):
    (tmp_path / "scenario.json").write_text(json.dumps({"admission": True}))
    assert _run_phase(tmp_path, "admit", fanout=fanout)["status"] == "requires_user_input"
    crashed = _invoke_phase(tmp_path, "crash-next-wait", fanout=fanout)
    assert crashed.returncode == 39, crashed.stdout + crashed.stderr
    before_calls = _calls(tmp_path)
    before = json.loads((tmp_path / "coordinator.json").read_text())
    pending = next(record for record in before["records"].values() if record["status"] == "pending")
    (tmp_path / "now.txt").write_text((_NOW + timedelta(hours=4)).isoformat())
    recovered = _run_phase(tmp_path, "recover-registration", fanout=fanout)
    assert recovered["status"] == "requires_user_input", recovered
    assert recovered["wait_handle"]["wait_id"] == pending["wait_id"]
    assert _calls(tmp_path) == before_calls
    after = json.loads((tmp_path / "coordinator.json").read_text())
    assert after["snapshots"][pending["wait_id"]] == before["snapshots"][pending["wait_id"]]
    assert after["receipts"][pending["wait_id"]] == before["receipts"][pending["wait_id"]]
    resumed = _run_phase(tmp_path, "continue", fanout=fanout)
    assert resumed["status"] == "completed", resumed
    assert Counter(c["stage"] for c in _calls(tmp_path)) == Counter([
        "prepare", "A", "B", "B", "C", "aggregate", "validate", "final", "publish",
    ])


@pytest.mark.parametrize("damage", ["missing", "torn", "checksum", "input", "goal", "reference"])
def test_private_progress_integrity_refuses_before_claim_without_prefix_fallback(tmp_path, damage):
    (tmp_path / "scenario.json").write_text(json.dumps({
        "items": ["A", "B", "C"], "references": {"A": "ref1", "B": "ref1", "C": "ref2"},
    }))
    assert _run_phase(tmp_path, "start", fanout=True)["status"] == "requires_user_input"
    before_calls = _calls(tmp_path)
    before_state = (tmp_path / "coordinator.json").read_bytes()
    path = tmp_path / "progress.jsonl"
    rows = path.read_text().splitlines()
    last = json.loads(rows[-1])
    if damage == "missing":
        path.unlink()
    elif damage == "torn":
        path.write_text("\n".join(rows) + '\n{"checkpoint_id":')
    else:
        if damage in {"checksum", "input", "goal"}:
            key = {"checksum": "input_digest", "input": "input_digest", "goal": "goal_digest"}[damage]
            last["data"][key] = "conflicting-native-identity"
        else:
            last["data"]["fanout_progress"]["units"]["accepted"]["0"]["output_ref"] = "0" * 64
        if damage in {"input", "goal"}:
            from ai_workflow_engine.engine.checkpoints import CompiledProgressJournal
            last["metadata"]["content_sha256"] = CompiledProgressJournal._digest(last["data"])
        path.write_text("\n".join([*rows[:-1], json.dumps(last)]) + "\n")
    refused = _run_phase(tmp_path, "continue", fanout=True)
    assert refused["status"] == "refused", refused
    assert refused["delivery"]["retryable"] and refused["delivery"]["attempt"] == 0
    assert refused["delivery"]["refusal_reason"] == "progress_unavailable"
    assert (tmp_path / "coordinator.json").read_bytes() == before_state
    assert _calls(tmp_path) == before_calls
    assert not (tmp_path / "publication.json").exists()


_VALUE_DAMAGE = ["missing", "tampered", "same_size", "foreign_namespace", "symlink"]


def _damage_committed_value(root, run_id, digest, damage):
    """Damage ONE committed body in the run's file value store, one fault kind at a time."""
    values = root / "progress.jsonl.values"
    path = values / hashlib.sha256(run_id.encode()).hexdigest() / digest
    if damage == "missing":
        path.unlink()
    elif damage == "tampered":
        path.write_bytes(b'{"changed":true}')
    elif damage == "same_size":
        # Same length, different content: a size-only check can never detect this.
        body = path.read_bytes()
        changed = b"[" + b" " * (len(body) - 2) + b"]"
        assert len(changed) == len(body) and changed != body
        path.write_bytes(changed)
    elif damage == "foreign_namespace":
        other = values / hashlib.sha256(b"another-run").hexdigest()
        other.mkdir(exist_ok=True)
        path.rename(other / digest)
    else:
        target = root / "foreign-value"
        path.rename(target)
        path.symlink_to(target)


@pytest.mark.parametrize("damage", _VALUE_DAMAGE)
def test_native_unselected_value_damage_stays_latent_and_is_never_accepted(tmp_path, damage):
    """Ported transparently from the 0.12.x EAGER pre-claim fence. Its RED on the S1 candidate
    is retained as evidence: batch2-0010 (JUnit a7c171d0…) failed the former
    ``test_native_immutable_value_damage_refuses_before_claim``, because the continuation
    completed instead of refusing before claim. Agreed R3 timing (amendment 1 fc53b39c; 14
    D0026): resuming does NOT decode unselected retained history, so a damaged body the
    continuation never selects (the run's ``__input__``) can stay latent after the claim. It is
    never ACCEPTED: a selected use refuses it before any effect (next test) and every verified
    read refuses it, including a same-size content change."""
    stopped = _run_phase(tmp_path, "start", fanout=True)
    run_id = stopped["wait_handle"]["run_id"]
    store = JsonlCheckpointStore(tmp_path / "progress.jsonl")
    digest = store.latest(run_id).data["machine"]["node_outputs"]["__input__"]["digest"]
    _damage_committed_value(tmp_path, run_id, digest, damage)
    resumed = _run_phase(tmp_path, "continue", fanout=True)
    assert resumed["status"] == "completed", resumed  # latent: not decoded merely to resume
    assert (tmp_path / "publication.json").exists()
    with pytest.raises((ValueError, KeyError, OSError)):  # ...and never accepted on a verified read
        JsonlCheckpointStore(tmp_path / "progress.jsonl").load_value(run_id, digest)


@pytest.mark.parametrize("damage", _VALUE_DAMAGE)
def test_native_selected_value_damage_fails_loudly_before_use(tmp_path, damage):
    """Agreed R3: a SELECTED value is verified before use. On resume the fanout re-selects its
    item list (``prepare``'s accepted output); a damaged body, including a same-size content
    change, must fail loudly before any stage uses it and before anything is published."""
    stopped = _run_phase(tmp_path, "start", fanout=True)
    run_id = stopped["wait_handle"]["run_id"]
    store = JsonlCheckpointStore(tmp_path / "progress.jsonl")
    digest = store.latest(run_id).data["machine"]["node_outputs"]["prepare"]["digest"]
    _damage_committed_value(tmp_path, run_id, digest, damage)
    before_calls = _calls(tmp_path)
    continued = _invoke_phase(tmp_path, "continue", fanout=True)
    report = continued.stdout + continued.stderr
    if continued.returncode == 0:
        outcome = json.loads((tmp_path / "continue.json").read_text())
        assert outcome["status"] in {"refused", "failed"}, outcome
        report += json.dumps(outcome)
    assert re.search(r"(?i)integrity|missing|committed member|foreign|symlink|value", report), report
    assert _calls(tmp_path) == before_calls  # no stage used the damaged value
    assert not (tmp_path / "publication.json").exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("damage", _VALUE_DAMAGE)
async def test_native_full_export_detects_every_damaged_committed_value(tmp_path, damage):
    """Agreed R3: explicit full export verifies every body it decodes. A committed visit body
    damaged after the run (including a same-size content change) is refused loudly by the
    lossless export and by a selected read of that visit; it is never silently dropped."""
    stopped = _run_phase(tmp_path, "start", fanout=True)
    resumed = _run_phase(tmp_path, "continue", fanout=True)
    assert resumed["status"] == "completed", resumed
    compact = {key: value for key, value in resumed.items() if key != "output"}  # minus the harness read
    run_id = stopped["wait_handle"]["run_id"]
    prepare = next(row for row in compact["node_results"] if row["node_id"] == "prepare")
    bound = await _engine(tmp_path, "readback", fanout=True).bind_result(compact)
    assert bound.export_full()["node_results"]  # control: the undamaged export is complete
    _damage_committed_value(tmp_path, run_id, prepare["output_ref"]["digest"], damage)
    cold = await _engine(tmp_path, "readback", fanout=True).bind_result(compact)
    with pytest.raises(ValueError):
        cold.export_full()
    with pytest.raises(ValueError):
        cold.read("prepare")

@pytest.mark.parametrize("table", ["snapshots", "definitions"])
@pytest.mark.parametrize("damage", ["missing", "tampered", "symlink", "missing_ref", "wrong_incarnation"])
def test_registered_wait_body_damage_refuses_before_claim(tmp_path, table, damage):
    stopped = _run_phase(tmp_path, "start", fanout=True)
    control = tmp_path / "coordinator.json"
    state = json.loads(control.read_text())
    wait_id = stopped["wait_handle"]["wait_id"]
    reference = state[table][wait_id]
    namespace = json.dumps([wait_id, reference["registration_id"], table])
    path = tmp_path / "wait-values" / hashlib.sha256(namespace.encode()).hexdigest() / reference["digest"]
    if damage == "missing":
        path.unlink()
    elif damage == "tampered":
        path.write_bytes(b'"different exact bytes"')
    elif damage == "symlink":
        target = tmp_path / "foreign-body"
        path.rename(target)
        path.symlink_to(target)
    else:
        if damage == "missing_ref":
            del state[table][wait_id]
        else:
            reference["registration_id"] = "another-registration"
        control.write_text(json.dumps(state))
    before_calls, before = _calls(tmp_path), control.read_bytes()
    refused = _run_phase(tmp_path, "continue", fanout=True)
    assert refused["status"] == "refused", refused
    assert refused["delivery"]["retryable"] and refused["delivery"]["attempt"] == 0
    assert refused["delivery"]["refusal_reason"] == "progress_unavailable"
    assert control.read_bytes() == before and _calls(tmp_path) == before_calls
    assert not (tmp_path / "publication.json").exists()


def test_old_native_progress_format_refuses_before_claim(tmp_path):
    stopped = _run_phase(tmp_path, "start", fanout=True)
    path = tmp_path / "progress.jsonl"
    rows = path.read_text().splitlines()
    last = json.loads(rows[-1])
    last["data"]["schema_version"] = "compiled-progress-v1"
    last["metadata"]["content_sha256"] = CompiledProgressJournal._digest(last["data"])
    path.write_text("\n".join([*rows[:-1], json.dumps(last)]) + "\n")
    before, calls = (tmp_path / "coordinator.json").read_bytes(), _calls(tmp_path)
    refused = _run_phase(tmp_path, "continue", fanout=True)
    assert refused["status"] == "refused", refused
    assert refused["delivery"]["retryable"] and refused["delivery"]["attempt"] == 0
    assert (tmp_path / "coordinator.json").read_bytes() == before and _calls(tmp_path) == calls


@pytest.mark.parametrize("native_plan", [False, True], ids=["scalar", "native-plan"])
@pytest.mark.parametrize("limits", [{"timeout_s": 10.0}, {"max_estimated_usd": 0.10}])
def test_unknown_crash_accounting_refuses_without_terminalizing_or_charging_timeout(tmp_path, limits, native_plan):
    (tmp_path / "scenario.json").write_text(json.dumps({"native_plan": native_plan, "admission": True, "usage": True, "limits": limits}))
    admitted = _run_phase(tmp_path, "admit", fanout=native_plan)
    assert _invoke_phase(tmp_path, "crash", fanout=native_plan).returncode == 37
    path = tmp_path / "coordinator.json"
    before_state = json.loads(path.read_text())
    before_progress = (tmp_path / "progress.jsonl").read_bytes()
    before_calls = _calls(tmp_path)
    (tmp_path / "now.txt").write_text((_NOW + timedelta(hours=4)).isoformat())
    refused = _run_phase(tmp_path, "continue", fanout=native_plan)
    assert refused["status"] == "refused", refused
    assert refused["delivery"]["retryable"]
    assert refused["delivery"]["refusal_reason"] == "accounting_unknown"
    assert json.loads(path.read_text()) == before_state
    assert (tmp_path / "progress.jsonl").read_bytes() == before_progress
    assert _calls(tmp_path) == before_calls
    saved = _progress(tmp_path, admitted["wait_handle"]["run_id"])
    from ai_workflow_engine import MachineSnapshot
    assert MachineSnapshot.model_validate_json(saved.data["snapshot_json"]).active_elapsed_s < 5


@pytest.mark.parametrize("native_plan", [False, True], ids=["scalar", "native-plan"])
@pytest.mark.parametrize("limits", [{"timeout_s": 10.0}, {"max_estimated_usd": 0.10}])
def test_exact_uncertainty_acknowledgement_recovers_unfinished_work_without_erasing_history(tmp_path, limits, native_plan):
    (tmp_path / "scenario.json").write_text(json.dumps({"native_plan": native_plan, "admission": True, "usage": True, "limits": limits}))
    admitted = _run_phase(tmp_path, "admit", fanout=native_plan)
    assert _invoke_phase(tmp_path, "crash", fanout=native_plan).returncode == 37
    (tmp_path / "now.txt").write_text((_NOW + timedelta(hours=4)).isoformat())
    before_calls = _calls(tmp_path)
    refused = _run_phase(tmp_path, "continue", fanout=native_plan)
    assert refused["delivery"]["refusal_reason"] == "accounting_unknown"
    assert _calls(tmp_path) == before_calls
    uncertainty = refused["delivery"].get("accounting_uncertainty")
    assert uncertainty is not None, "strict refusal must describe the exact uncertainty available for explicit acknowledgement"
    (tmp_path / "acknowledgement.json").write_text(json.dumps(uncertainty))
    recovered = _run_phase(tmp_path, "continue-ack", fanout=native_plan)
    assert recovered["status"] == "completed", recovered
    calls = Counter(v["stage"] for v in _calls(tmp_path))
    assert calls["A"] == 1 and calls["B"] == 2 and calls["C"] == 1
    assert calls["aggregate"] == calls["validate"] == calls["final"] == 1
    assert {v["run_id"] for v in _calls(tmp_path) if "run_id" in v} == {admitted["wait_handle"]["run_id"]}
    unknowns = [e for e in recovered["usage"]["events"] if e["metadata"].get("unknown_inflight")]
    assert {e["event_id"] for e in unknowns} == set(uncertainty["unknown_event_ids"])
    assert any(e["metadata"].get("usage_unknown") for e in unknowns)
    assert recovered["usage"]["accounting_acknowledgements"] == [uncertainty]
    assert sum(e.get("estimated_usd") or 0 for e in recovered["usage"]["events"]) == pytest.approx(0.04)
    assert json.loads((tmp_path / "publication.json").read_text())["content"]["final"] == "accepted"


def _lost_capped_run(root, **options):
    (root / "scenario.json").write_text(json.dumps({
        "admission": True, "usage": True,
        "limits": {"timeout_s": 10.0, "max_estimated_usd": 0.10}, **options,
    }))
    _run_phase(root, "admit")
    assert _invoke_phase(root, "crash").returncode == 37
    (root / "now.txt").write_text((_NOW + timedelta(hours=4)).isoformat())
    return _run_phase(root, "continue")["delivery"]["accounting_uncertainty"]


@pytest.mark.parametrize("field,value", [
    ("run_id", "another-run"), ("wait_id", "another-wait"),
    ("registration_id", "another-registration"), ("event_id", "another-event"),
    ("claim_version", 999), ("progress_revision", 999),
    ("progress_digest", "0" * 64), ("unknown_event_ids", ["another-unknown"]),
    ("unknown_active_time", False), ("unknown_cost", False),
])
def test_uncertainty_acknowledgement_is_exact_and_refuses_before_mutation(tmp_path, field, value):
    uncertainty = _lost_capped_run(tmp_path)
    before = {name: (tmp_path / name).read_bytes() for name in ("coordinator.json", "progress.jsonl", "calls.jsonl")}
    (tmp_path / "acknowledgement.json").write_text(json.dumps({**uncertainty, field: value}))
    result = _run_phase(tmp_path, "continue-ack")
    assert result["delivery"]["refusal_reason"] == "accounting_unknown"
    assert result["delivery"]["retryable"]
    assert result["delivery"]["accounting_uncertainty"] == uncertainty
    assert before == {name: (tmp_path / name).read_bytes() for name in before}
    assert not (tmp_path / "publication.json").exists()


async def test_uncertainty_acknowledgement_revalidates_typed_instances_and_hidden_extras(tmp_path):
    from ai_workflow_engine import AccountingUncertainty

    uncertainty = AccountingUncertainty.model_validate(_lost_capped_run(tmp_path))
    engine = _engine(tmp_path, "continue-ack")
    handle = json.loads((tmp_path / "handle.json").read_text())
    before = (tmp_path / "coordinator.json").read_bytes()
    for forged in (uncertainty.model_copy(update={"claim_version": -1}),
                   uncertainty.model_copy(update={"blanket_permission": True})):
        with pytest.raises(ValueError):
            await engine.deliver_wait_event(handle, WaitEvent(kind="signal", event_id="explicit-continue"),
                                           acknowledge_uncertainty=forged)
        assert (tmp_path / "coordinator.json").read_bytes() == before


async def test_recovery_policy_version_invalidates_old_accounting_ack_without_attempt(tmp_path):
    old = _lost_capped_run(tmp_path)
    engine = _engine(tmp_path, "continue-ack")
    handle = json.loads((tmp_path / "handle.json").read_text())
    prior = await engine.wait_coordinator.get(handle["wait_id"])
    amended = await engine.amend_wait_recovery_policy(handle, amendment=dict(
        command_id="accounted-unbounded", expected_version=prior.version,
        expected_max_resume_attempts=prior.policy.max_resume_attempts,
        new_max_resume_attempts=None, reason="Explicit recovery policy change"))
    before = {name: (tmp_path / name).read_bytes() for name in ("coordinator.json", "progress.jsonl", "calls.jsonl")}
    event = WaitEvent(kind="signal", event_id="explicit-continue", payload={"continue": True})
    refused = await engine.deliver_wait_event(handle, event, acknowledge_uncertainty=old)
    assert refused.refusal_reason == "accounting_unknown" and refused.retryable
    assert refused.attempt == amended.resume_attempts
    assert before == {name: (tmp_path / name).read_bytes() for name in before}
    fresh = refused.accounting_uncertainty
    assert fresh.claim_version > old["claim_version"]
    assert fresh.unknown_event_ids == tuple(old["unknown_event_ids"])
    accepted = await engine.deliver_wait_event(handle, event, acknowledge_uncertainty=fresh)
    assert accepted.kind == "executed" and accepted.run_result.status == "completed"
    assert accepted.run_result.usage.accounting_acknowledgements == [fresh]
    assert (await engine.wait_coordinator.get(handle["wait_id"])).resume_attempts == amended.resume_attempts + 1


async def test_uncertainty_acknowledgement_has_one_concurrent_owner_and_duplicate_is_inert(tmp_path):
    uncertainty = _lost_capped_run(tmp_path, scalar_delays={"B": 0.05})
    handle = json.loads((tmp_path / "handle.json").read_text())
    event = WaitEvent(kind="signal", event_id="explicit-continue", payload={"continue": True})
    engines = [_engine(tmp_path, "continue-ack") for _ in range(2)]
    outcomes = await asyncio.gather(*(engine.deliver_wait_event(handle, event, acknowledge_uncertainty=uncertainty)
                                      for engine in engines))
    # The accepted SAME event is a duplicate while its owner is still running.
    assert sorted(outcome.kind for outcome in outcomes) == ["duplicate", "executed"]
    calls = _calls(tmp_path)
    duplicate = await engines[0].deliver_wait_event(handle, event, acknowledge_uncertainty=uncertainty)
    assert duplicate.kind == "duplicate"
    assert _calls(tmp_path) == calls
    assert Counter(v["stage"] for v in calls)["A"] == 1
    assert Counter(v["stage"] for v in calls)["B"] == 2


async def test_uncertainty_acknowledgement_rechecks_progress_after_claim_without_fail(tmp_path, monkeypatch):
    from ai_workflow_engine.engine.checkpoints import CompiledProgressJournal

    uncertainty = _lost_capped_run(tmp_path)
    engine = _engine(tmp_path, "continue-ack")
    coordinator = engine.executor.wait_runtime.coordinator
    original_claim = coordinator.claim_event

    async def advance_after_claim(*args, **kwargs):
        result = await original_claim(*args, **kwargs)
        if result.kind == "claimed":
            saved = engine.checkpoint_store.latest(result.record.run_id)
            data = {**saved.data, "delivery": {
                **saved.data["delivery"], "wait_version": result.claim.wait_version,
            }}
            engine.checkpoint_store.save(saved.model_copy(update={
                "step_index": saved.step_index + 1, "data": data,
                "metadata": {"content_sha256": CompiledProgressJournal._digest(data),
                             "previous_content_sha256": saved.metadata["content_sha256"]},
            }))
        return result

    monkeypatch.setattr(coordinator, "claim_event", advance_after_claim)
    calls = _calls(tmp_path)
    handle = json.loads((tmp_path / "handle.json").read_text())
    result = await engine.deliver_wait_event(handle,
        WaitEvent(kind="signal", event_id="explicit-continue", payload={"continue": True}),
        acknowledge_uncertainty=uncertainty)
    assert result.kind == "rejected" and result.retryable
    assert result.refusal_reason == "accounting_unknown"
    assert result.accounting_uncertainty is None  # obtain a fresh next-claim scope after lease expiry
    assert (await coordinator.get(handle["wait_id"])).status == "claimed"
    assert _calls(tmp_path) == calls
    (tmp_path / "now.txt").write_text((_NOW + timedelta(hours=8)).isoformat())
    fresh = _run_phase(tmp_path, "fresh-scope")["delivery"]["accounting_uncertainty"]
    assert fresh["progress_revision"] > uncertainty["progress_revision"]
    assert fresh["claim_version"] > uncertainty["claim_version"]
    (tmp_path / "acknowledgement.json").write_text(json.dumps(fresh))
    assert _run_phase(tmp_path, "continue-ack")["status"] == "completed"


def test_uncertainty_acknowledgement_never_overrides_unsafe_effect_recovery(tmp_path):
    uncertainty = _lost_capped_run(tmp_path, unsafe="C")
    (tmp_path / "acknowledgement.json").write_text(json.dumps(uncertainty))
    assert _invoke_phase(tmp_path, "crash-C").returncode == 42
    (tmp_path / "now.txt").write_text((_NOW + timedelta(hours=8)).isoformat())
    before = {name: (tmp_path / name).read_bytes() for name in ("calls.jsonl", "coordinator.json", "progress.jsonl")}
    result = _run_phase(tmp_path, "continue-ack")
    assert result["delivery"]["refusal_reason"] == "unsafe_recovery"
    assert result["delivery"]["accounting_uncertainty"] is None
    assert before == {name: (tmp_path / name).read_bytes() for name in before}


def test_uncertainty_acknowledgement_does_not_authorize_future_loss_or_default_retry(tmp_path):
    uncertainty = _lost_capped_run(tmp_path)
    (tmp_path / "acknowledgement.json").write_text(json.dumps(uncertainty))
    assert _invoke_phase(tmp_path, "crash-C").returncode == 42
    (tmp_path / "now.txt").write_text((_NOW + timedelta(hours=8)).isoformat())
    calls = _calls(tmp_path)
    stale = _run_phase(tmp_path, "continue-ack")
    assert stale["delivery"]["refusal_reason"] == "accounting_unknown"
    newer = stale["delivery"]["accounting_uncertainty"]
    assert set(newer["unknown_event_ids"]) > set(uncertainty["unknown_event_ids"])
    assert newer["progress_revision"] > uncertainty["progress_revision"]
    (tmp_path / "acknowledgement.json").unlink()
    default = _run_phase(tmp_path, "continue-default")
    assert default["delivery"]["refusal_reason"] == "accounting_unknown"
    assert _calls(tmp_path) == calls
    (tmp_path / "acknowledgement.json").write_text(json.dumps(newer))
    recovered = _run_phase(tmp_path, "continue-ack")
    assert recovered["status"] == "completed", recovered
    assert recovered["usage"]["accounting_acknowledgements"] == [uncertainty, newer]
    assert Counter(v["stage"] for v in _calls(tmp_path))["B"] == 2


@pytest.mark.parametrize("limits,options", [
    ({"max_estimated_usd": 0.025}, {}),
    ({"max_text_calls": 3, "max_estimated_usd": 0.10}, {}),
    ({"max_worker_calls": 3, "max_estimated_usd": 0.10}, {"worker_kind": True}),
])
def test_uncertainty_acknowledgement_keeps_original_known_ceilings(tmp_path, limits, options):
    uncertainty = _lost_capped_run(tmp_path, limits=limits,
        phase_limits={"continue-ack": {name: 100 for name in limits}}, **options)
    (tmp_path / "acknowledgement.json").write_text(json.dumps(uncertainty))
    result = _run_phase(tmp_path, "continue-ack")
    assert result["status"] == "failed", result
    if "max_worker_calls" in limits:
        assert result["usage"]["worker_call_count"] == limits["max_worker_calls"]
    assert not (tmp_path / "publication.json").exists()
    assert Counter(v["stage"] for v in _calls(tmp_path))["A"] == 1


@pytest.mark.parametrize("declared", [3.0, 100.0])
def test_uncertainty_acknowledgement_keeps_original_known_time_ceiling(tmp_path, declared):
    """R1114 (replaces the 0.2 s case, which a slow host could stop before the real crash): the
    run declares its time ceiling, crashes for real at B, and an acknowledged continuation asks
    for 100 s while B needs 6 s. Declared 3 s must stop on actual expiry evidence (B's invocation
    window or the graph failsafe), contained, with A once and nothing published; the otherwise
    identical declared-100 control must complete and publish, so the oracle tells the inherited
    ceiling from a lifted one. Fixture values, not product caps; no clock is injected."""
    (tmp_path / "scenario.json").write_text(json.dumps({
        "admission": True, "usage": True, "limits": {"timeout_s": declared},
        "scalar_delays": {"B": 6.0}, "phase_limits": {"continue-ack": {"timeout_s": 100}},
    }))
    _run_phase(tmp_path, "admit")
    crashed = _invoke_phase(tmp_path, "crash")
    crash_json = tmp_path / "crash.json"
    assert crashed.returncode == 37, (crashed.returncode, crashed.stdout, crashed.stderr,
                                      crash_json.read_text() if crash_json.exists() else None)
    (tmp_path / "now.txt").write_text((_NOW + timedelta(hours=4)).isoformat())
    uncertainty = _run_phase(tmp_path, "continue")["delivery"]["accounting_uncertainty"]
    (tmp_path / "acknowledgement.json").write_text(json.dumps(uncertainty))
    result = _run_phase(tmp_path, "continue-ack")
    assert Counter(v["stage"] for v in _calls(tmp_path))["A"] == 1
    if declared == 100.0:
        assert result["status"] == "completed", result
        assert result["output"] == json.loads((tmp_path / "publication.json").read_text())
        return
    assert result["status"] == "failed", result
    trace = result["trace"]
    invocation_expiry = [
        event for event in trace
        if (event.get("metadata") or {}).get("timeout_reason") == "execution_window_exceeded"
        and "execution window" in (event.get("error") or "")
    ]
    graph_expiry = [event for event in trace if event.get("phase") == "run:failsafe"]
    assert invocation_expiry or graph_expiry, result
    assert not [event for event in trace
                if (event.get("metadata") or {}).get("timeout_reason") == "cancellation_containment_failed"], result
    assert all(event["metadata"]["graph_failsafe"]["containment_failed"] is False for event in graph_expiry), result
    assert not (tmp_path / "publication.json").exists()


def test_uncertainty_acknowledgement_does_not_cover_new_unknown_inside_current_execution(tmp_path):
    uncertainty = _lost_capped_run(tmp_path, new_unknown_at="B")
    (tmp_path / "acknowledgement.json").write_text(json.dumps(uncertainty))
    result = _run_phase(tmp_path, "continue-ack")
    assert result["status"] == "failed", result
    assert "spending remainder is unknown" in result["error"]
    assert Counter(v["stage"] for v in _calls(tmp_path))["C"] == 0
    assert not (tmp_path / "publication.json").exists()


def test_flat_subunit_continuation_preserves_required_work(tmp_path):
    references = {"row1-analysis": "ref1", "B": "ref1", "row2-analysis": "ref2", "row2-validation": "ref2"}
    options = {"items": list(references), "references": references}
    ordinary, interrupted = tmp_path / "ordinary", tmp_path / "interrupted"
    for root in (ordinary, interrupted):
        root.mkdir()
        (root / "scenario.json").write_text(json.dumps(options))
    expected = _run_phase(ordinary, "ordinary", fanout=True)
    assert expected["status"] == "completed", expected
    assert _run_phase(interrupted, "start", fanout=True)["status"] == "requires_user_input"
    assert Counter(c["stage"] for c in _calls(interrupted)) == Counter(["prepare", "row1-analysis", "B"])
    recovered = _run_phase(interrupted, "continue", fanout=True)
    assert recovered["status"] == "completed", recovered
    assert recovered["output"] == expected["output"]
    assert {unit["id"]: unit["reference_id"] for unit in recovered["output"]["content"]["units"]} == references
    assert Counter(c["stage"] for c in _calls(interrupted)) == Counter([
        "prepare", "row1-analysis", "B", "B", "row2-analysis", "row2-validation",
        "aggregate", "validate", "final", "publish",
    ])


@pytest.mark.parametrize("limits", [{"max_text_calls": 3}, {"max_estimated_usd": 0.025}])
def test_resume_configuration_cannot_raise_persisted_numeric_caps(tmp_path, limits):
    raised = {name: 100 for name in limits}
    (tmp_path / "scenario.json").write_text(json.dumps({
        "usage": True, "limits": limits, "phase_limits": {"continue": raised},
    }))
    assert _run_phase(tmp_path, "start", fanout=True)["status"] == "requires_user_input"
    resumed = _run_phase(tmp_path, "continue", fanout=True)
    assert resumed["status"] != "completed", resumed
    assert Counter(c["stage"] for c in _calls(tmp_path))["C"] == 0
    assert not (tmp_path / "publication.json").exists()


def test_persisted_and_current_timeout_intersect_without_counting_suspended_hours(tmp_path):
    (tmp_path / "scenario.json").write_text(json.dumps({
        "limits": {"timeout_s": 10.0}, "phase_limits": {"continue": {"timeout_s": 8.0}},
    }))
    stopped = _run_phase(tmp_path, "start", fanout=True)
    assert stopped["status"] == "requires_user_input"
    (tmp_path / "now.txt").write_text((_NOW + timedelta(hours=4)).isoformat())
    result = _run_phase(tmp_path, "continue", fanout=True)
    assert result["status"] == "completed", result
    from ai_workflow_engine import MachineSnapshot
    latest = _progress(tmp_path, stopped["wait_handle"]["run_id"])
    snapshot = MachineSnapshot.model_validate_json(latest.data["snapshot_json"])
    assert snapshot.run_timeout_s == 8.0 and snapshot.active_elapsed_s < 8.0


async def test_file_coordinator_health_reports_corrupt_record_and_read_refuses_it(tmp_path):
    from ai_workflow_engine.testing.wait_contract import _record, _snapshot_json, _definition_json

    coordinator = FileWaitCoordinator(tmp_path, clock=lambda: _NOW)
    await coordinator.register(_record(_NOW), _snapshot_json(), _definition_json())
    path = tmp_path / "coordinator.json"
    state = json.loads(path.read_text())
    state["records"]["w-1"]["status"] = "invented-status"
    path.write_text(json.dumps(state))
    health = await FileWaitCoordinator(tmp_path, clock=lambda: _NOW).health()
    assert health.integrity_errors == 1 and health.pending == health.claimed == 0
    with pytest.raises(ValueError):
        await coordinator.get("w-1")


@pytest.mark.parametrize("version", ["0.12.4", "0.12.5", "0.12.7"])
def test_actual_historical_wait_survives_new_release_refusal_and_old_release_delivery(tmp_path, version):
    """Qualification artifact is optional in ordinary CI, required in the release gate."""
    from zipfile import ZipFile

    published = Path(__file__).resolve().parents[3] / "infra/test-results/tools-claude-quota-20261013/release-published"
    wheel = published / f"ai_workflow_engine-{version}-py3-none-any.whl"
    adapter_version = "0.12.5" if version == "0.12.4" else version
    adapter_wheel = published / f"ai_workflow_engine-{adapter_version}-py3-none-any.whl"
    if not wheel.exists() or not adapter_wheel.exists():
        pytest.skip("published historical wheels absent; required in release upgrade qualification")
    hashes = {"0.12.4": "8357d9c1a37d7d2f910596265e40c6da851915e2a4e95c29e92b1ba8e0106751",
              "0.12.5": "c86ef197c0494590af50163fd5630ac445e850a92da0f1c3fde72f8265217899",
              "0.12.7": "761ecfd479df43620d7c1888f0779acbbdcb1452c5bfe15e32a847ca977eabee"}
    assert hashlib.sha256(wheel.read_bytes()).hexdigest() == hashes[version]
    assert hashlib.sha256(adapter_wheel.read_bytes()).hexdigest() == hashes[adapter_version]
    historical_adapter = tmp_path / "released_file_adapter.py"
    with ZipFile(adapter_wheel) as archive:
        historical_adapter.write_bytes(archive.read("ai_workflow_engine/file_waits.py"))
    from ai_workflow_engine import file_waits
    # Pure Python wheels are importable zip archives. This selects the ACTUAL
    # immutable published code, not a guessed historical definition/serializer.
    script = r'''
import asyncio, importlib.util, json, sys
from datetime import datetime, timezone
from pathlib import Path
if sys.argv[1]:
    sys.path.insert(0, sys.argv[1])
import ai_workflow_engine as package
from ai_workflow_engine import DurableWaitPolicy, WorkflowBuilder, WorkflowEngineBuilder, WaitHandle
from pydantic import BaseModel
spec = importlib.util.spec_from_file_location("qualification_file_adapter", sys.argv[2])
adapter = importlib.util.module_from_spec(spec)
spec.loader.exec_module(adapter)
root, phase = Path(sys.argv[3]), sys.argv[4]
clock = lambda: datetime(2026, 10, 16, 12, tzinfo=timezone.utc)
coordinator = adapter.FileWaitCoordinator(root, clock=clock)
class Gate(BaseModel):
    status: str
    answer: str = ""
def gate(context, payload):
    event = context.metadata.get("resume_event")
    return Gate(status="answered", answer="yes") if event else Gate(status="pending")
builder = WorkflowEngineBuilder().with_wait_coordinator(coordinator, clock=clock)
if package.__version__ == "0.12.5":
    from ai_workflow_engine import JsonlCheckpointStore
    builder.with_checkpoint_store(coordinator.checkpoint_store(JsonlCheckpointStore(root / "progress.jsonl")))
builder.register_capability("gate", gate, kind="deterministic")
builder.register_capability("finish", lambda ctx, p: {"answer": p.answer if isinstance(p, Gate) else p["answer"]}, kind="deterministic")
builder.register_capability("expired", lambda ctx, p: {"expired": True}, kind="deterministic")
builder.register_workflow(WorkflowBuilder("historical-approval").human("gate", wait_policy=DurableWaitPolicy(timeout_s=60), timeout_to="expired").step("finish").step("expired").build())
engine = builder.build()
async def main():
    if phase == "create":
        result = await engine.run("historical-approval", {})
        (root / "handle.json").write_text(result.wait_handle.model_dump_json())
        print(json.dumps({"version": package.__version__, "status": result.status}))
    else:
        try:
            result = await engine.deliver_wait_event(WaitHandle.model_validate_json((root / "handle.json").read_text()), {"kind": "signal", "event_id": "same-event", "payload": "yes"})
            data = json.loads(result.model_dump_json())
            read_output = getattr(result.run_result, "read_output", None)
            if read_output is not None:  # S1: the selected output, read where values live
                data["run_result"]["output"] = read_output()  # (historical wheels dump ``output``)
            print(json.dumps(data))
        except ValueError as error:
            print(json.dumps({"kind": "refused_format", "error": str(error)}))
asyncio.run(main())
'''

    def phase(name, historical):
        adapter_path = historical_adapter if historical or version == "0.12.4" else Path(file_waits.__file__)
        run = subprocess.run([sys.executable, "-c", script, str(wheel) if historical else "",
            str(adapter_path), str(tmp_path), name], capture_output=True, text=True, timeout=_CHILD_TIMEOUT_S)
        assert run.returncode == 0, run.stdout + run.stderr
        return json.loads(run.stdout.splitlines()[-1])

    assert phase("create", True) == {"version": version, "status": "requires_user_input"}
    before = (tmp_path / "coordinator.json").read_bytes()
    refused = phase("wrong-release", False)
    if version == "0.12.4":
        assert refused["kind"] == "rejected" and refused["retryable"]
        assert refused["refusal_reason"] == "definition_mismatch" and refused["attempt"] == 0
    else:
        assert refused["kind"] == "refused_format", refused
        assert "unsupported file wait storage version" in refused["error"]
    assert (tmp_path / "coordinator.json").read_bytes() == before
    matching = phase("matching-release", True)
    assert matching["kind"] == "executed" and matching["run_result"]["status"] == "completed"
    assert matching["run_result"]["output"] == {"answer": "yes"}


def _registration_retry_process(root, phase, *, observation=False):
    program = r'''
import asyncio, json, os, sys
from datetime import datetime, timezone, timedelta
from pathlib import Path
from pydantic import BaseModel
from ai_workflow_engine import (
    DurableWaitPolicy, FileWaitCoordinator, JsonlCheckpointStore, ObservationConfig, WaitEvent,
    WaitHandle, WorkflowBuilder, WorkflowEngineBuilder, WorkflowGoal,
)
root, phase = Path(sys.argv[1]), sys.argv[2]
now = lambda: datetime(2026, 10, 17, 12, tzinfo=timezone.utc)
class Coordinator(FileWaitCoordinator):
    async def register(self, *args):
        receipt = await super().register(*args)
        if phase == "crash":
            os._exit(47)
        return receipt
coordinator = Coordinator(root, clock=now)
builder = WorkflowEngineBuilder().with_wait_coordinator(coordinator, clock=now)
builder.with_checkpoint_store(coordinator.checkpoint_store(JsonlCheckpointStore(root / "progress.jsonl")))
if sys.argv[3] == "1":
    builder.with_observation(ObservationConfig(enabled=True, bundle_dir=str(root / "obs"), capture="full", artifacts="copy"))
def record(name):
    with (root / "effects.jsonl").open("a") as output:
        output.write(json.dumps(name) + "\n")
class Gate(BaseModel):
    status: str
def accepted(context, payload):
    record("accepted")
    return payload
def admission(context, payload):
    record("admission")
    return Gate(status="answered" if context.metadata.get("resume_event") else "pending")
def publish(context, payload):
    record("publish")
    return {"published": True}
builder.register_capability("accepted", accepted, kind="deterministic")
builder.register_capability("admission", admission, kind="human")
builder.register_capability("publish", publish, kind="deterministic")
builder.register_capability("expired", lambda context, payload: {"expired": True})
workflow = WorkflowBuilder("registration-retry").step("accepted").wait(
    "admission", wait_policy=DurableWaitPolicy(timeout_s=600), timeout_to="expired",
).step("publish").step("expired")
if phase == "foreign_definition":
    workflow.step("other", capability="expired")
builder.register_workflow(workflow.build())
engine = builder.build()
async def main():
    if phase in {"deliver", "duplicate", "claim"}:
        handle = WaitHandle.model_validate_json((root / "handle.json").read_text())
        event = WaitEvent(kind="signal", event_id="one-event", payload={"continue": True})
        if phase == "claim":
            outcome = await coordinator.claim_event(handle.wait_id, event,
                registration_id=handle.registration_id, lease_until=now() + timedelta(seconds=60))
        else:
            outcome = await engine.deliver_wait_event(handle, event)
        data = json.loads(outcome.model_dump_json())
        run_result = getattr(outcome, "run_result", None)
        if run_result is not None:  # S1: the LOSSLESS export, decoded where the values live
            data["run_result"] = run_result.export_full()
        print(json.dumps(data))
        return
    result = await engine.run("registration-retry",
        {"ref": "changed" if phase == "foreign_input" else "same"},
        goal=WorkflowGoal(goal_id="foreign" if phase == "foreign_goal" else "same-goal",
            workflow_type="registration-retry", objective="recover registered native suspension",
            metadata={"run_id": root.name}))
    if result.wait_handle is not None:
        (root / "handle.json").write_text(result.wait_handle.model_dump_json())
    print(json.dumps({**json.loads(result.model_dump_json()), "output": result.read_output()}))
asyncio.run(main())
'''
    return subprocess.run(
        [sys.executable, "-c", program, str(root), phase, str(int(observation))],
        capture_output=True, text=True, timeout=_CHILD_TIMEOUT_S,
    )


@pytest.mark.parametrize("observation", [False, True])
def test_public_reregistration_recovers_committed_wait_without_replaying_accepted_work(tmp_path, observation):
    assert _registration_retry_process(tmp_path, "crash", observation=observation).returncode == 47
    assert not (tmp_path / "handle.json").exists()
    before = json.loads((tmp_path / "coordinator.json").read_text())
    progress = (tmp_path / "progress.jsonl").read_bytes()
    prior_evidence = {p: p.read_bytes() for p in (tmp_path / "obs").rglob("*") if p.is_file()}

    recovered = _registration_retry_process(tmp_path, "recover", observation=observation)
    assert recovered.returncode == 0, recovered.stdout + recovered.stderr
    result = json.loads(recovered.stdout.splitlines()[-1])
    assert result["status"] == "requires_user_input" and result["snapshot"] is None
    handle = result["wait_handle"]
    assert handle["registration_id"] == before["receipts"][handle["wait_id"]]["registration_id"]
    assert (tmp_path / "progress.jsonl").read_bytes() == progress
    assert {p: p.read_bytes() for p in prior_evidence} == prior_evidence
    if observation:
        from ai_workflow_engine.observation_bundle import ObservationReader

        initial = tmp_path / "obs" / tmp_path.name / "segments" / tmp_path.name
        old = ObservationReader(initial)
        assert old.meta.status == "abandoned" and old.meta.segment_kind == "initial"
        observed = ObservationReader(Path(result["observation_bundle_path"]))
        assert observed.segment_path != initial and observed.meta.segment_index == 0
        assert observed.meta.status == "requires_user_input"
        observed.read_definition()
    assert [json.loads(row) for row in (tmp_path / "effects.jsonl").read_text().splitlines()] == ["accepted", "admission"]
    for phase in ("deliver", "duplicate"):
        delivered = _registration_retry_process(tmp_path, phase, observation=observation)
        assert delivered.returncode == 0, delivered.stdout + delivered.stderr
        outcome = json.loads(delivered.stdout.splitlines()[-1])
        assert outcome["kind"] in ({"executed"} if phase == "deliver" else {"duplicate", "terminal"})
        if phase == "deliver":
            assert outcome["run_result"]["status"] == "completed"
            published = next(row for row in outcome["run_result"]["node_results"] if row["node_id"] == "publish")
            assert published["output"] == {"published": True}
    effects = [json.loads(row) for row in (tmp_path / "effects.jsonl").read_text().splitlines()]
    assert Counter(effects) == {"accepted": 1, "admission": 2, "publish": 1}
    assert {p: p.read_bytes() for p in prior_evidence} == prior_evidence
    if observation:
        from ai_workflow_viewer import FileEventSource

        group = FileEventSource(tmp_path / "obs").read_group(tmp_path.name)
        assert group.segments[-1].status == "completed"
        assert [segment.segment_index for segment in group.segments] == [0, 1]
        assert any(segment.segment_id == tmp_path.name for segment in group.non_canonical)


@pytest.mark.parametrize("foreign", ["foreign_input", "foreign_goal", "foreign_definition"])
@pytest.mark.parametrize("observation", [False, True])
def test_public_reregistration_refuses_foreign_identity_without_writes(tmp_path, foreign, observation):
    assert _registration_retry_process(tmp_path, "crash", observation=observation).returncode == 47
    before = {name: (tmp_path / name).read_bytes() for name in ("coordinator.json", "progress.jsonl", "effects.jsonl")}
    evidence = {p: p.read_bytes() for p in (tmp_path / "obs").rglob("*") if p.is_file()}
    refused = _registration_retry_process(tmp_path, foreign, observation=observation)
    assert refused.returncode != 0
    assert "native progress run/input/definition/goal binding changed" in refused.stderr
    assert {name: (tmp_path / name).read_bytes() for name in before} == before
    assert {p: p.read_bytes() for p in (tmp_path / "obs").rglob("*") if p.is_file()} == evidence
    assert not (tmp_path / "handle.json").exists()


@pytest.mark.parametrize("observation", [False, True])
def test_public_reregistration_cannot_take_a_concurrent_claimed_owner(tmp_path, observation):
    assert _registration_retry_process(tmp_path, "crash", observation=observation).returncode == 47
    recovered = _registration_retry_process(tmp_path, "recover", observation=observation)
    assert recovered.returncode == 0, recovered.stdout + recovered.stderr
    claimed = _registration_retry_process(tmp_path, "claim", observation=observation)
    assert claimed.returncode == 0, claimed.stdout + claimed.stderr
    before = {name: (tmp_path / name).read_bytes() for name in ("coordinator.json", "progress.jsonl", "effects.jsonl")}
    evidence = {p: p.read_bytes() for p in (tmp_path / "obs").rglob("*") if p.is_file()}
    refused = _registration_retry_process(tmp_path, "recover", observation=observation)
    assert refused.returncode != 0
    assert "registration recovery cannot take a claimed or terminal wait" in refused.stderr
    assert {name: (tmp_path / name).read_bytes() for name in before} == before
    assert {p: p.read_bytes() for p in (tmp_path / "obs").rglob("*") if p.is_file()} == evidence


@pytest.mark.parametrize("boundary", ["logical_run", "segments", "initial"])
def test_observed_registration_recovery_rejects_symlinks_before_reconciliation(tmp_path, boundary):
    assert _registration_retry_process(tmp_path, "crash", observation=True).returncode == 47
    logical = tmp_path / "obs" / tmp_path.name
    selected = {
        "logical_run": logical,
        "segments": logical / "segments",
        "initial": logical / "segments" / tmp_path.name,
    }[boundary]
    retained = tmp_path / "outside-observation-root"
    selected.rename(retained)
    selected.symlink_to(retained, target_is_directory=True)
    evidence = {p: p.read_bytes() for p in retained.rglob("*") if p.is_file()}
    progress = {name: (tmp_path / name).read_bytes() for name in ("coordinator.json", "progress.jsonl", "effects.jsonl")}

    refused = _registration_retry_process(tmp_path, "recover", observation=True)

    assert refused.returncode != 0, refused.stdout + refused.stderr
    assert "symlink" in refused.stderr
    assert {p: p.read_bytes() for p in retained.rglob("*") if p.is_file()} == evidence
    assert {name: (tmp_path / name).read_bytes() for name in progress} == progress
    assert not (tmp_path / "handle.json").exists()


_DELIVERY_OUTCOME_LOSS_PROGRAM = r'''
import asyncio, json, os, sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from pydantic import BaseModel
from ai_workflow_engine import (
    DurableWaitPolicy, FileWaitCoordinator, JsonlCheckpointStore, ObservationConfig,
    WaitEvent, WaitHandle, WorkflowBuilder, WorkflowEngineBuilder, WorkflowGoal,
)
root, phase, chained, native = Path(sys.argv[1]), sys.argv[2], sys.argv[3] == "1", sys.argv[4] == "1"
now = lambda: datetime(2026, 10, 17, 12, tzinfo=timezone.utc) + (timedelta(seconds=301) if phase == "recover-before" else timedelta())
class CrashAtCommit(FileWaitCoordinator):
    async def complete(self, *args, **kwargs):
        if phase == "crash-before-terminal":
            replace = os.replace
            def crash_before_pointer(source, destination):
                if Path(destination) == self._path:
                    print(json.dumps(kwargs["outcome"].result), flush=True)
                    os._exit(48)
                return replace(source, destination)
            os.replace = crash_before_pointer
        result = await super().complete(*args, **kwargs)
        if phase == "crash-after-terminal":
            print(json.dumps(kwargs["outcome"].result), flush=True)
            os._exit(49)
        return result
coordinator = CrashAtCommit(root / "waits", clock=now)
builder = WorkflowEngineBuilder().with_wait_coordinator(coordinator, clock=now)
builder.with_observation(ObservationConfig(enabled=True, bundle_dir=str(root / "obs")))
if native:
    builder.with_checkpoint_store(coordinator.checkpoint_store(JsonlCheckpointStore(root / "progress.jsonl")))
def record(name):
    with (root / "effects.jsonl").open("a") as output:
        output.write(json.dumps(name) + "\n")
class Gate(BaseModel):
    status: str
def gate(context, payload):
    event = context.metadata.get("resume_event")
    if event is not None:
        record("answered")
    return Gate(status="answered" if event is not None else "pending")
def finish(context, payload):
    record("publish")
    return {"published": True, "source": "accepted-work"}
builder.register_capability("first", gate, kind="human")
builder.register_capability("second", gate, kind="human")
builder.register_capability("finish", finish, kind="deterministic")
builder.register_capability("expired", lambda context, payload: {"expired": True})
flow = WorkflowBuilder("delivery-outcome-loss").wait("first", wait_policy=DurableWaitPolicy(timeout_s=600), timeout_to="expired")
if chained:
    flow.wait("second", wait_policy=DurableWaitPolicy(timeout_s=600), timeout_to="expired")
builder.register_workflow(flow.step("finish").step("expired").build())
engine = builder.build()
async def main():
    event = WaitEvent(kind="signal", event_id="accepted-first-event", payload={"continue": "original"})
    if phase.startswith("crash"):
        initial = await engine.run("delivery-outcome-loss", {"input": "same"}, goal=WorkflowGoal(
            goal_id="delivery-outcome-goal", workflow_type="delivery-outcome-loss",
            objective="recover the actual committed delivery outcome", metadata={"run_id": root.name}))
        assert initial.wait_handle is not None, initial
        (root / "old-handle.json").write_text(initial.wait_handle.model_dump_json())
        outcome = await engine.deliver_wait_event(initial.wait_handle, event)
        assert outcome.kind == "executed" and outcome.run_result is not None
        assert outcome.run_result.status == ("requires_user_input" if chained else "completed")
        # Parent stdout is an assertion oracle only; recovery never reads it or saves
        # the result/next handle. The application only retained its OLD handle/event.
        print(json.dumps({**json.loads(outcome.run_result.model_dump_json()),
                          "output": outcome.run_result.read_output()}), flush=True)
        os._exit(47)
    handle = WaitHandle.model_validate_json((root / "old-handle.json").read_text())
    outcome = await engine.deliver_wait_event(handle, event)
    assert outcome.kind == ("executed" if phase == "recover-before" else "duplicate"), outcome
    assert outcome.run_result is not None, "committed delivery result/next full handle lost after caller-save failure"
    assert outcome.terminal_observation == "recorded", outcome
    recovered = outcome.run_result
    assert recovered.status == ("requires_user_input" if chained else "completed")
    if chained:
        assert recovered.wait_handle is not None and recovered.snapshot is None
        assert recovered.wait_handle.suspended_node == "second"
        final = await engine.deliver_wait_event(recovered.wait_handle, WaitEvent(
            kind="signal", event_id="accepted-second-event", payload={"continue": "next"}))
        assert final.kind == "executed" and final.run_result.status == "completed"
        assert final.run_result.read_output() == {"published": True, "source": "accepted-work"}
    from ai_workflow_viewer import FileEventSource
    grouped = FileEventSource(root / "obs").read_group(root.name)
    assert grouped.status == "completed", grouped
    assert [segment.segment_index for segment in grouped.segments] == ([0, 1, 2] if chained else [0, 1])
    print(json.dumps({**json.loads(recovered.model_dump_json()), "output": recovered.read_output()}), flush=True)
asyncio.run(main())
'''


@pytest.mark.parametrize("native", [False, True], ids=["ordinary-durable", "native-progress"])
@pytest.mark.parametrize("chained", [False, True], ids=["final-result", "next-full-handle"])
def test_fresh_process_recovers_committed_delivery_after_caller_save_loss(tmp_path, native, chained, request):
    """A duplicate is recoverable truth, not an effect replay or a guessed final status."""
    def phase(name):
        return subprocess.run(
            [sys.executable, "-c", _DELIVERY_OUTCOME_LOSS_PROGRAM, str(tmp_path), name,
             str(int(chained)), str(int(native))],
            capture_output=True, text=True, timeout=_CHILD_TIMEOUT_S,
        )

    crashed = phase("crash")
    assert crashed.returncode == 47, crashed.stdout + crashed.stderr
    original = json.loads(crashed.stdout.splitlines()[-1])
    effects_before = (tmp_path / "effects.jsonl").read_text().splitlines()
    recovered = phase("recover")
    assert recovered.returncode == 0, recovered.stdout + recovered.stderr
    assert json.loads(recovered.stdout.splitlines()[-1]) == original
    control = json.loads((tmp_path / "waits" / "coordinator.json").read_text())
    handle = json.loads((tmp_path / "old-handle.json").read_text())
    digest = control["outcomes"][handle["wait_id"]]["digest"]
    body = next((tmp_path / "waits" / "wait-values").rglob(digest))
    request.node.user_properties.append(("committed_outcome_bytes", body.stat().st_size))
    effects = [json.loads(line) for line in (tmp_path / "effects.jsonl").read_text().splitlines()]
    assert Counter(effects) == {"answered": 2 if chained else 1, "publish": 1}
    if not chained:
        assert (tmp_path / "effects.jsonl").read_text().splitlines() == effects_before


@pytest.mark.parametrize("boundary,code", [("before", 48), ("after", 49)])
@pytest.mark.parametrize("chained", [False, True], ids=["final", "next-handle"])
def test_real_process_loss_on_each_side_of_atomic_outcome_commit(tmp_path, boundary, code, chained):
    def phase(name):
        return subprocess.run([sys.executable, "-c", _DELIVERY_OUTCOME_LOSS_PROGRAM,
            str(tmp_path), name, str(int(chained)), "1"], capture_output=True, text=True, timeout=_CHILD_TIMEOUT_S)

    crashed = phase(f"crash-{boundary}-terminal")
    assert crashed.returncode == code, crashed.stdout + crashed.stderr
    original = json.loads(crashed.stdout.splitlines()[-1])
    control_path = tmp_path / "waits" / "coordinator.json"
    control = json.loads(control_path.read_text())
    old = json.loads((tmp_path / "old-handle.json").read_text())["wait_id"]
    assert control["records"][old]["status"] == ("claimed" if boundary == "before" else "completed")
    assert (old in control.get("outcomes", {})) is (boundary == "after")
    bodies_before = {p: p.read_bytes() for p in (tmp_path / "waits" / "wait-values").rglob("*") if p.is_file()}
    recovered = phase(f"recover-{boundary}")
    assert recovered.returncode == 0, recovered.stdout + recovered.stderr
    # Before the pointer commits, native progress recovers accepted work under a new
    # fenced attempt. After it commits, the exact original public result is read back.
    result = json.loads(recovered.stdout.splitlines()[-1])
    # S1: ``original`` is the committed compact body (references; its binding names no record
    # yet); the recover phase also prints its selected read.
    assert result.pop("output") is not None
    if boundary == "after":
        # The exact committed result is read back, now naming the commit that vouches for it.
        record = result["values"]["record"]
        # A chained result names its next pause registration when committed; read back, it is
        # rebound to the delivery commit that vouches for it.
        committed = original["values"]["record"]
        assert record["kind"] == "delivery_commit"
        assert committed is None or committed["kind"] == "wait_registration", committed
        assert ({**result, "values": {**result["values"], "record": None}}
                == {**original, "values": {**original["values"], "record": None}})
    else:
        assert result["status"] == original["status"]
        assert result["output_ref"] == original["output_ref"]  # the same committed content
        assert result["wait_handle"] == original["wait_handle"]
    assert all(p.read_bytes() == data for p, data in bodies_before.items()), "orphans are retained, never accepted as cursors"
    effects = [json.loads(line) for line in (tmp_path / "effects.jsonl").read_text().splitlines()]
    assert Counter(effects) == {"answered": 2 if chained else 1, "publish": 1}


def test_public_recovery_of_missing_committed_body_refuses_without_effect_replay(tmp_path):
    def phase(name):
        return subprocess.run([sys.executable, "-c", _DELIVERY_OUTCOME_LOSS_PROGRAM,
            str(tmp_path), name, "0", "1"], capture_output=True, text=True, timeout=_CHILD_TIMEOUT_S)

    assert phase("crash").returncode == 47
    control = tmp_path / "waits" / "coordinator.json"
    before_control = control.read_bytes()
    state = json.loads(before_control)
    old = json.loads((tmp_path / "old-handle.json").read_text())["wait_id"]
    next((tmp_path / "waits" / "wait-values").rglob(state["outcomes"][old]["digest"])).unlink()
    before_effects = (tmp_path / "effects.jsonl").read_bytes()
    refused = phase("recover")
    assert refused.returncode != 0 and "progress_unavailable" in refused.stderr
    assert control.read_bytes() == before_control
    assert (tmp_path / "effects.jsonl").read_bytes() == before_effects


def _outcome_fixture(tmp_path, adapter):
    from ai_workflow_engine import InMemoryWaitCoordinator

    shared = {}
    if adapter == "file":
        return lambda: FileWaitCoordinator(tmp_path, clock=lambda: _NOW)
    return lambda: InMemoryWaitCoordinator(clock=lambda: _NOW, shared_state=shared)


async def _claimed_outcome(coordinator, *, failed=False):
    from ai_workflow_engine.testing.wait_contract import _record, _snapshot_json, _definition_json
    from ai_workflow_engine import WaitDeliveryCommit, WorkflowRunResult
    from ai_workflow_engine.waits import wait_event_digest

    record = _record(_NOW)
    receipt = await coordinator.register(record, _snapshot_json(), _definition_json())
    event = WaitEvent(kind="signal", event_id="bound-result", payload={"original": [1, 2]})
    claimed = await coordinator.claim_event(record.wait_id, event,
        registration_id=receipt.registration_id, lease_until=_NOW + timedelta(seconds=60))
    from ai_workflow_engine import ValueRef

    # S1: a compact result names its output by reference (the store here keeps only JSON).
    public = WorkflowRunResult(workflow_id=record.workflow_id,
        status="failed" if failed else "completed", output_ref=ValueRef(digest="a" * 64, size=17),
        error="executed failure" if failed else None)
    committed = WaitDeliveryCommit(wait_id=record.wait_id, registration_id=receipt.registration_id,
        run_id=record.run_id, workflow_id=record.workflow_id, definition_digest=record.definition_digest,
        event_id=event.event_id, event_kind=event.kind, event_digest=wait_event_digest(event),
        result=public.model_dump(mode="json"))
    return record, receipt, event, claimed.claim, committed


@pytest.mark.parametrize("adapter", ["memory", "file"])
@pytest.mark.parametrize("failed", [False, True])
async def test_committed_outcome_is_bound_reconnectable_and_not_a_late_event_result(tmp_path, adapter, failed):
    fresh = _outcome_fixture(tmp_path, adapter)
    coordinator = fresh()
    record, receipt, event, claim, committed = await _claimed_outcome(coordinator, failed=failed)
    if failed:
        await coordinator.fail(record.wait_id, claim, error="executed failure", outcome=committed)
    else:
        await coordinator.complete(record.wait_id, claim, resolution_kind="signal", outcome=committed)
    reader = fresh()
    before = await reader.get(record.wait_id)
    if adapter == "file":
        control_before = (tmp_path / "coordinator.json").read_bytes()
    for changed in (event.model_copy(update={"payload": {"original": [2, 1]}}),
                    event.model_copy(update={"kind": "timeout"})):
        with pytest.raises(ValueError, match="changed kind or payload"):
            await reader.claim_event(record.wait_id, changed,
                registration_id=receipt.registration_id, lease_until=_NOW)
    with pytest.raises(ValueError, match="registration identity"):
        await reader.claim_event(record.wait_id, event, registration_id="foreign", lease_until=_NOW)
    duplicate = await reader.claim_event(record.wait_id, event,
        registration_id=receipt.registration_id, lease_until=_NOW)
    assert duplicate.kind == "duplicate" and duplicate.committed_outcome == committed
    duplicate.committed_outcome.result["output_ref"]["size"] = 0  # caller mutation of a nested field
    again = await fresh().claim_event(record.wait_id, event,
        registration_id=receipt.registration_id, lease_until=_NOW)
    assert again.committed_outcome == committed
    late = await reader.claim_event(record.wait_id, event.model_copy(update={"event_id": "late"}),
        registration_id=receipt.registration_id, lease_until=_NOW)
    assert late.kind == "terminal" and late.committed_outcome is None
    assert await reader.get(record.wait_id) == before
    if adapter == "file":
        assert (tmp_path / "coordinator.json").read_bytes() == control_before
        control = json.loads(control_before)
        assert control["outcomes"][record.wait_id].keys() == {"wait_id", "registration_id", "digest"}
        assert '"output":' not in control_before.decode(), "control holds references, not result bodies"
        outcome_files = list((tmp_path / "wait-values").rglob(control["outcomes"][record.wait_id]["digest"]))
        assert len(outcome_files) == 1
        print("committed_outcome_bytes", outcome_files[0].stat().st_size)


@pytest.mark.parametrize("fault", ["missing-body", "corrupt-body", "foreign-ref", "missing-ref", "missing-binding"])
async def test_committed_outcome_integrity_refuses_without_control_mutation(tmp_path, fault):
    coordinator = FileWaitCoordinator(tmp_path, clock=lambda: _NOW)
    record, receipt, event, claim, committed = await _claimed_outcome(coordinator)
    await coordinator.complete(record.wait_id, claim, resolution_kind="signal", outcome=committed)
    path = tmp_path / "coordinator.json"
    control = json.loads(path.read_text())
    ref = control["outcomes"][record.wait_id]
    body = next((tmp_path / "wait-values").rglob(ref["digest"]))
    if fault == "missing-body":
        body.unlink()
    elif fault == "corrupt-body":
        body.write_text('{"not":"accepted"}')
    elif fault == "foreign-ref":
        ref["registration_id"] = "different-incarnation"
    elif fault == "missing-ref":
        control["outcomes"].pop(record.wait_id)
    else:
        control["event_bindings"].pop(record.wait_id)
    if fault not in {"missing-body", "corrupt-body"}:
        path.write_text(json.dumps(control))
    evidence = path.read_bytes()
    with pytest.raises(ValueError):
        await FileWaitCoordinator(tmp_path, clock=lambda: _NOW).claim_event(
            record.wait_id, event, registration_id=receipt.registration_id, lease_until=_NOW)
    assert path.read_bytes() == evidence


@pytest.mark.parametrize("adapter", ["memory", "file"])
@pytest.mark.parametrize("field", ["wait_id", "registration_id", "run_id", "workflow_id", "definition_digest", "event_digest", "event_kind"])
async def test_outcome_commit_identity_refusal_is_atomic(tmp_path, adapter, field):
    coordinator = _outcome_fixture(tmp_path, adapter)()
    record, receipt, event, claim, committed = await _claimed_outcome(coordinator)
    before = await coordinator.get(record.wait_id)
    wrong = committed.model_copy(update={field: "timeout" if field == "event_kind" else "foreign"})
    with pytest.raises(ValueError, match="identity mismatch"):
        await coordinator.complete(record.wait_id, claim, resolution_kind="signal", outcome=wrong)
    assert await coordinator.get(record.wait_id) == before
    duplicate = await coordinator.claim_event(record.wait_id, event,
        registration_id=receipt.registration_id, lease_until=_NOW)
    assert duplicate.kind == "duplicate" and duplicate.committed_outcome is None
    await coordinator.complete(record.wait_id, claim, resolution_kind="signal", outcome=committed)


@pytest.mark.parametrize("adapter", ["memory", "file"])
async def test_stale_claim_cannot_publish_an_outcome_body_or_terminal_state(tmp_path, adapter):
    coordinator = _outcome_fixture(tmp_path, adapter)()
    record, receipt, event, claim, committed = await _claimed_outcome(coordinator)
    before = await coordinator.get(record.wait_id)
    files = {p: p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()}
    with pytest.raises(ValueError, match="stale claimant"):
        await coordinator.complete(record.wait_id,
            claim.model_copy(update={"wait_version": claim.wait_version + 1}),
            resolution_kind="signal", outcome=committed)
    assert await coordinator.get(record.wait_id) == before
    assert {p: p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()} == files
    await coordinator.complete(record.wait_id, claim, resolution_kind="signal", outcome=committed)


class _FalseComparisonsFloat(float):
    def __eq__(self, other):
        return False

    def __ne__(self, other):
        return False


class _SelfUnequalFloat(float):
    def __ne__(self, other):
        return True


class _PretendBuiltinFloatMeta(type):
    def __eq__(cls, other):
        return True

    __hash__ = type.__hash__


class _PretendBuiltinFloat(_FalseComparisonsFloat, metaclass=_PretendBuiltinFloatMeta):
    pass


class _OutcomeString(str):
    pass


class _OutcomeInteger(int):
    pass


@pytest.mark.parametrize("value", [
    None, True, -0.0, ("tuple", [1, 2]), "Ї→😀\n\"\\",
    {"z": [2, 1], "a": {1: "integer", None: "null", 2.5: "float"}},
    _SelfUnequalFloat(1.25),
])
def test_native_streaming_value_and_outcome_match_old_encoded_wire(tmp_path, value):
    from ai_workflow_engine import WaitDeliveryCommit
    from ai_workflow_engine.engine.checkpoints import _ImmutableValues

    store = _ImmutableValues(tmp_path / "values")
    expected = json.dumps(value, separators=(",", ":"), allow_nan=False).encode()
    digest = store.put("registration-scoped", value)
    assert digest == hashlib.sha256(expected).hexdigest()
    path = store._path("registration-scoped", digest)
    assert path.read_bytes() == expected
    before = path.stat().st_mtime_ns
    assert store.put("registration-scoped", value) == digest
    assert path.stat().st_mtime_ns == before
    assert [p for p in store.root.rglob("*") if p.is_file()] == [path]
    assert store.get("registration-scoped", digest) == json.loads(expected)
    commit = WaitDeliveryCommit(
        wait_id="wait", registration_id="registration", run_id="run", workflow_id="workflow",
        definition_digest="definition", event_id="event", event_kind="signal",
        event_digest="event-digest", result={"workflow_id": "workflow", "output": value},
    )
    old_wire = json.dumps(commit.model_dump(mode="json"),
                          separators=(",", ":"), allow_nan=False).encode()
    assert commit.content_digest() == hashlib.sha256(old_wire).hexdigest()
    assert store.put("outcome", commit.model_dump(mode="json")) == commit.content_digest()


@pytest.mark.parametrize("value", [b"raw", bytearray(b"raw"), float("nan"),
                                  float("inf"), object(),
                                  _FalseComparisonsFloat("nan"),
                                  _FalseComparisonsFloat("inf"),
                                  _PretendBuiltinFloat("nan")])
def test_native_streaming_refusal_publishes_no_body(tmp_path, value):
    from ai_workflow_engine import WaitDeliveryCommit
    from ai_workflow_engine.engine.checkpoints import _ImmutableValues

    store = _ImmutableValues(tmp_path / "values")
    with pytest.raises((ValueError, TypeError)):
        store.put("registration", {"late": [value]})
    assert not [p for p in tmp_path.rglob("*") if p.is_file()]
    with pytest.raises((ValueError, TypeError)):
        WaitDeliveryCommit(
            wait_id="wait", registration_id="registration", run_id="run", workflow_id="workflow",
            definition_digest="definition", event_id="event", event_kind="signal",
            event_digest="event-digest", result={"workflow_id": "workflow", "late": [value]},
        )


@pytest.mark.parametrize("failure", ["encode", "short-write"])
def test_native_streaming_partial_write_never_publishes(tmp_path, monkeypatch, failure):
    from ai_workflow_engine.engine.checkpoints import _ImmutableValues

    store = _ImmutableValues(tmp_path / "values")
    if failure == "encode":
        def interrupted(self, value, _one_shot=False):
            yield '{"prefix":'
            raise ValueError("fixture interrupted encoding")
        monkeypatch.setattr(json.JSONEncoder, "iterencode", interrupted)
        expected_error = ValueError
    else:
        original = os.fdopen

        class ShortWriter:
            def __init__(self, output):
                self.output = output

            def __enter__(self):
                return self

            def __exit__(self, *args):
                self.output.close()

            def write(self, chunk):
                return self.output.write(chunk[:-1])

        monkeypatch.setattr(os, "fdopen", lambda fd, mode: ShortWriter(original(fd, mode)))
        expected_error = OSError
    with pytest.raises(expected_error):
        store.put("registration", {"prefix": ["kept", "whole"]})
    assert not [p for p in tmp_path.rglob("*") if p.is_file()]


@pytest.mark.parametrize("fault", ["corrupt", "symlink", "fsync"])
async def test_streamed_outcome_publication_refusal_keeps_claim_and_control(tmp_path, monkeypatch, fault):
    coordinator = FileWaitCoordinator(tmp_path / "waits", clock=lambda: _NOW)
    record, receipt, event, claim, committed = await _claimed_outcome(coordinator)
    namespace = json.dumps([record.wait_id, receipt.registration_id, "outcomes"])
    body = coordinator._values._path(namespace, committed.content_digest(), create=True)
    protected = tmp_path / "protected"
    protected.write_bytes(b"must not be changed")
    if fault == "corrupt":
        body.write_bytes(b"corrupt body must not be repaired")
    elif fault == "symlink":
        body.symlink_to(protected)
    else:
        def interrupted_fsync(fd):
            raise OSError("fixture fsync failure")
        monkeypatch.setattr(os, "fsync", interrupted_fsync)
    control = tmp_path / "waits" / "coordinator.json"
    before = control.read_bytes()
    with pytest.raises((OSError, ValueError)):
        await coordinator.complete(record.wait_id, claim, resolution_kind="signal", outcome=committed)
    assert control.read_bytes() == before
    assert (await coordinator.get(record.wait_id)).status == "claimed"
    assert protected.read_bytes() == b"must not be changed"
    assert not list((tmp_path / "waits").rglob("value-*"))
    if fault == "corrupt":
        assert body.read_bytes() == b"corrupt body must not be repaired"
    elif fault == "symlink":
        assert body.is_symlink()
    else:
        assert not body.exists()


@pytest.mark.parametrize("fault", ["bytes", "nan", "cycle", "hidden-extra"])
async def test_streamed_outcome_forgery_refuses_before_terminal_acceptance(tmp_path, fault):
    coordinator = FileWaitCoordinator(tmp_path, clock=lambda: _NOW)
    record, receipt, event, claim, committed = await _claimed_outcome(coordinator)
    if fault == "hidden-extra":
        committed = committed.model_copy(update={"hidden": "not a declared field"})
    else:
        value = b"raw" if fault == "bytes" else float("nan")
        if fault == "cycle":
            value = []
            value.append(value)
        committed = committed.model_copy(update={"result": {
            "workflow_id": record.workflow_id, "nested": {"unsafe": value}}})
    control = tmp_path / "coordinator.json"
    before = control.read_bytes()
    with pytest.raises((ValueError, RecursionError)):
        await coordinator.complete(record.wait_id, claim, resolution_kind="signal", outcome=committed)
    assert control.read_bytes() == before
    assert (await coordinator.get(record.wait_id)).status == "claimed"


async def test_streamed_outcome_owns_mutable_input_aliases_and_duplicate_results(tmp_path):
    coordinator = FileWaitCoordinator(tmp_path, clock=lambda: _NOW)
    record, receipt, event, claim, committed = await _claimed_outcome(coordinator)
    shared = {"items": [1, {"ordered": {"z": 2, "a": 1}}]}
    committed.result["output"] = {"left": shared, "right": shared}
    expected = json.dumps(committed.result, separators=(",", ":"))
    await coordinator.complete(record.wait_id, claim, resolution_kind="signal", outcome=committed)
    shared["items"].append("caller mutation after complete")
    committed.result["output"]["left"]["items"][1]["ordered"]["z"] = "changed"
    for _ in range(2):
        duplicate = await FileWaitCoordinator(tmp_path, clock=lambda: _NOW).claim_event(
            record.wait_id, event, registration_id=receipt.registration_id, lease_until=_NOW)
        assert json.dumps(duplicate.committed_outcome.result, separators=(",", ":")) == expected
        duplicate.committed_outcome.result["output"]["left"]["items"].clear()


@pytest.mark.parametrize("value,inert", [
    (None, True), (False, True), (12, True), (-0.0, True), (1.25, True),
    ({"ordered": ["Ї→😀", {"z": 2, "a": 1}]}, True),
    ((1, 2), False), ({1: "key"}, False), ({None: "key"}, False),
    (float("nan"), False), (float("inf"), False),
    (_SelfUnequalFloat(1.25), False), (_PretendBuiltinFloat(1.25), False),
    (_OutcomeString("text"), False), (_OutcomeInteger(2), False),
    (_Gate(status="accepted", data={}), False),
])
def test_outcome_projection_proof_is_exact_finite_and_uncached(value, inert):
    from ai_workflow_engine.file_waits import _json_mode_inert

    assert _json_mode_inert(value) is inert
    changing = {"items": [1, 2]}
    assert _json_mode_inert(changing)
    changing["items"].append((3, 4))
    assert not _json_mode_inert(changing), "inertness cannot survive caller mutation"


@pytest.mark.parametrize("shape", ["plain", "aliases", "tuple", "keys", "subclass", "str-subclass", "int-subclass"])
async def test_file_owned_outcome_matches_old_digests_and_fresh_process(tmp_path, shape):
    from ai_workflow_engine.engine.checkpoints import _ImmutableValues

    coordinator = FileWaitCoordinator(tmp_path / "waits", clock=lambda: _NOW)
    record, receipt, event, claim, committed = await _claimed_outcome(coordinator)
    shared = {"ordered": {"z": [2, 1], "a": "Ї→😀"}, "finite": -0.0}
    committed.result["output"] = {
        "plain": shared, "aliases": [shared, shared], "tuple": (shared, [2, 1]),
        "keys": {1: "integer", None: "null", 2.5: "float"},
        "subclass": _SelfUnequalFloat(1.25),
        "str-subclass": _OutcomeString("Ї→"), "int-subclass": _OutcomeInteger(7),
    }[shape]
    old_wire = json.dumps(committed.model_dump(mode="json"),
                          separators=(",", ":"), allow_nan=False).encode()
    expected = committed.content_digest()
    oracle_store = _ImmutableValues(tmp_path / "oracle")
    assert oracle_store.put("oracle", committed.model_dump(mode="json")) == expected
    assert hashlib.sha256(old_wire).hexdigest() == expected
    await coordinator.complete(record.wait_id, claim, resolution_kind="signal", outcome=committed)
    control = json.loads((tmp_path / "waits" / "coordinator.json").read_text())
    reference = control["outcomes"][record.wait_id]
    assert reference["digest"] == control["event_bindings"][record.wait_id]["outcome_digest"] == expected
    namespace = json.dumps([record.wait_id, receipt.registration_id, "outcomes"])
    assert coordinator._values._path(namespace, expected).read_bytes() == old_wire
    cold = subprocess.run([sys.executable, "-c", r'''
import asyncio, json, sys
from datetime import datetime
from ai_workflow_engine import FileWaitCoordinator, WaitEvent
async def main():
    root, timestamp, wait_id, registration_id, event_json, expected = sys.argv[1:]
    now = datetime.fromisoformat(timestamp)
    result = await FileWaitCoordinator(root, clock=lambda: now).claim_event(
        wait_id, WaitEvent.model_validate_json(event_json), registration_id=registration_id,
        lease_until=now)
    assert result.kind == "duplicate"
    assert result.committed_outcome.content_digest() == expected
    print("cold written-byte digest exact")
asyncio.run(main())
''', str(tmp_path / "waits"), _NOW.isoformat(), record.wait_id, receipt.registration_id,
        event.model_dump_json(), expected], capture_output=True, text=True, timeout=_CHILD_TIMEOUT_S)
    assert cold.returncode == 0, cold.stdout + cold.stderr
    assert cold.stdout.strip() == "cold written-byte digest exact"


@pytest.mark.parametrize("adapter", ["memory", "file"])
async def test_outcome_storage_owns_input_before_publication(tmp_path, monkeypatch, adapter):
    from ai_workflow_engine import InMemoryWaitCoordinator

    fresh = _outcome_fixture(tmp_path, adapter)
    coordinator = fresh()
    record, receipt, event, claim, committed = await _claimed_outcome(coordinator)
    shared = {"items": [1, {"ordered": {"z": 2, "a": 1}}]}
    committed.result["output"] = [shared, shared]
    expected = json.dumps(committed.result, separators=(",", ":"))
    if adapter == "file":
        original = coordinator._values.put

        def intercept(namespace, value):
            shared["items"].clear()
            return original(namespace, value)

        monkeypatch.setattr(coordinator._values, "put", intercept)
    else:
        original = InMemoryWaitCoordinator._store_outcome

        def intercept(self, value):
            shared["items"].clear()
            return original(self, value)

        monkeypatch.setattr(InMemoryWaitCoordinator, "_store_outcome", intercept)
    await coordinator.complete(record.wait_id, claim, resolution_kind="signal", outcome=committed)
    duplicate = await fresh().claim_event(record.wait_id, event,
        registration_id=receipt.registration_id, lease_until=_NOW)
    assert json.dumps(duplicate.committed_outcome.result, separators=(",", ":")) == expected


@pytest.mark.asyncio
async def test_d0510_composed_history_body_cost_witness(tmp_path, monkeypatch, record_property):
    """D0510 diagnostic witness: where composed progress/capture work scales, never a speed gate.

    Three cells on the real composed path: a claim-fenced Jsonl journal behind a
    FileWaitCoordinator, full observation capture, and admitted immutable values. A = 16 prior
    rounds with 16 KiB bodies; B = 64 prior rounds with the same bodies; C = 16 prior rounds with
    256 KiB bodies. Both sizes sit above the 4 KiB inline observation threshold. Each cell first
    parks at one real durable admission wait, then runs its loop under the public claimed
    delivery. Every carry round admits a new value of the cell's size, one 64-byte file artifact
    and one known usage event. The measured window is the same W rounds in every cell: it starts
    after the H-th carry commit and ends at the (H+W)-th; the finish/result/envelope tail is
    reported separately. Wrappers only time or count and always delegate unchanged; phase stacks
    are context-local, and exclusive time subtracts measured children rather than summing
    overlaps. Byte counts come from lengths of bytes or strings the engine already produced
    (json.dumps uses ensure_ascii and the fixture is ASCII, so str length equals UTF-8 bytes).
    Assertions cover semantics and cold integrity only; timings and bytes go to the
    ``d0510_witness`` JUnit property and are never asserted. Tiny fixtures show sensitivity, not
    a real audit's magnitude.
    """
    import contextvars
    import functools
    import time

    import ai_workflow_engine.node_services as node_services
    from ai_workflow_engine import ObservationConfig, ObservationReader
    from ai_workflow_engine import (
        observability_capture, observation_contract, observation_finalization, observation_values, run_values,
    )
    from ai_workflow_engine.engine import checkpoints
    from ai_workflow_engine.engine.capability_observation import CapabilityObservationProjector
    from ai_workflow_engine.executor import WorkflowExecutor
    from ai_workflow_engine.file_waits import _ClaimFencedCheckpointStore
    from ai_workflow_engine.models import WorkflowArtifact
    from ai_workflow_engine.suspension import SuspensionCoordinator

    window, small, large = 8, 16 * 1024, 256 * 1024
    phase_keys = ("calls", "wall_s", "cpu_s", "thread_cpu_s", "excl_wall_s", "excl_cpu_s", "excl_thread_cpu_s")

    class Meter:
        def __init__(self):
            self.stack = contextvars.ContextVar("d0510_phase_stack", default=())
            self.reset(0)

        def reset(self, history):
            self.history, self.bucket, self.carry_commits = history, None, 0
            self.at_window, self.window_inputs = None, []
            self.data = {name: {"phases": {}, "bytes": Counter(), "calls": Counter(),
                                "executions": Counter(), "rows": []} for name in ("window", "tail")}

        def count(self, site, size=0, *, call=True):
            if self.bucket is not None:
                self.data[self.bucket]["bytes"][site] += size
                self.data[self.bucket]["calls"][site] += int(call)

        def run(self, name, original, args, kwargs):
            bucket = self.bucket
            if bucket is None:
                return original(*args, **kwargs)
            frame = [0.0, 0.0, 0.0, name]  # child wall, process CPU, thread CPU; phase name
            parent = self.stack.get()
            token = self.stack.set(parent + (frame,))
            wall, cpu, thread = time.perf_counter(), time.process_time(), time.thread_time()
            try:
                return original(*args, **kwargs)
            finally:
                spent = (time.perf_counter() - wall, time.process_time() - cpu, time.thread_time() - thread)
                self.stack.reset(token)
                entry = self.data[bucket]["phases"].setdefault(name, dict.fromkeys(phase_keys, 0))
                entry["calls"] += 1
                for key, value, child in zip(("wall_s", "cpu_s", "thread_cpu_s"), spent, frame):
                    entry[key] += value
                    entry["excl_" + key] += value - child
                if parent:
                    for index, value in enumerate(spent):
                        parent[-1][index] += value

        def timed(self, name, original):
            @functools.wraps(original)
            def wrapper(*args, **kwargs):
                return self.run(name, original, args, kwargs)
            return wrapper

        def parent_phase(self):
            parent = self.stack.get()
            return parent[-1][3] if parent else "outside"

        def sized(self, site, original):
            @functools.wraps(original)
            def wrapper(*args, **kwargs):
                produced = original(*args, **kwargs)
                self.count(site, len(produced))
                return produced
            return wrapper

        def chunked(self, site, original):
            @functools.wraps(original)
            def wrapper(*args, **kwargs):
                first = True
                for chunk in original(*args, **kwargs):
                    self.count(site, len(chunk), call=first)
                    first = False
                    yield chunk
            return wrapper

        def counted(self, site, original):
            @functools.wraps(original)
            def wrapper(*args, **kwargs):
                self.count(site)
                return original(*args, **kwargs)
            return wrapper

    meter = Meter()

    class JsonProxy:
        """checkpoints.json: counts json.dumps output length (ASCII str), delegates everything."""

        def dumps(self, *args, **kwargs):
            text = json.dumps(*args, **kwargs)
            site = "checkpoints.json.dumps[sort_keys]" if kwargs.get("sort_keys") else "checkpoints.json.dumps[unsorted]"
            meter.count(site, len(text))
            return text

        def __getattr__(self, name):
            return getattr(json, name)

    class HashlibProxy:
        """node_services.hashlib: counts initial sha256 data bytes, delegates everything."""

        def sha256(self, data=b"", **kwargs):
            meter.count("node_services.hashlib.sha256[data]", len(data))
            return hashlib.sha256(data, **kwargs)

        def __getattr__(self, name):
            return getattr(hashlib, name)

    timed_progress = meter.timed("progress", WorkflowExecutor._record_progress)

    def record_progress(self, definition, node, state, *, position="after", usage_only=False):
        bucket = meter.bucket
        timed_progress(self, definition, node, state, position=position, usage_only=usage_only)
        if bucket is not None and position == "after" and not usage_only:
            meter.data[bucket]["executions"][node.id] += 1
        if node.id == "carry" and position == "after" and not usage_only:
            meter.carry_commits += 1
            if meter.carry_commits == meter.history:
                usage = state.get("usage_summary")
                meter.at_window = {"node_results": len(state.get("node_results") or []),
                                   "artifacts": len(state.get("artifacts") or []),
                                   "usage_events": len(usage.events) if usage is not None else None}
                meter.bucket = "window"
            elif meter.carry_commits == meter.history + window:
                meter.bucket = "tail"

    timed_store = meter.timed("store", checkpoints.JsonlCheckpointStore.save)

    def store_save(self, checkpoint):
        if meter.bucket is not None:
            meter.data[meter.bucket]["rows"].append((checkpoint.workflow_id, checkpoint.step_index))
        return timed_store(self, checkpoint)

    def patch_preserving(owner, name, make):
        """Wrap one attribute WITHOUT changing its descriptor kind: a staticmethod or classmethod
        is re-wrapped around its own function, never rebound as an instance method."""
        raw = inspect.getattr_static(owner, name)
        descriptor = type(raw) if isinstance(raw, (staticmethod, classmethod)) else None
        monkeypatch.setattr(owner, name, descriptor(make(raw.__func__)) if descriptor else make(raw))
        assert type(inspect.getattr_static(owner, name)) is type(raw), (owner, name, type(raw))

    # Every engine is built AFTER these patches, so bound progress recorders see them. The two
    # custom wrappers replace plain instance methods only; that is asserted, not assumed.
    for owner, name, replacement in ((WorkflowExecutor, "_record_progress", record_progress),
                                     (checkpoints.JsonlCheckpointStore, "save", store_save)):
        assert inspect.isfunction(inspect.getattr_static(owner, name)), (owner, name)
        monkeypatch.setattr(owner, name, replacement)
    for owner, name, phase in (
        (SuspensionCoordinator, "build_snapshot", "snapshot"),
        (CompiledProgressJournal, "record", "journal_record"),
        (CompiledProgressJournal, "record_usage", "journal_record_usage"),
        (CompiledProgressJournal, "_pack_snapshot", "pack"),
        (CompiledProgressJournal, "_save", "journal_save"),
        (_ClaimFencedCheckpointStore, "save", "fence"),
        (CapabilityObservationProjector, "start", "capture_start"),
        (CapabilityObservationProjector, "terminal", "capture_terminal"),
        (observability_capture, "record_observation_detail", "capture_detail"),
        (observation_finalization, "persist_observation_body", "capture_persist"),
    ):
        patch_preserving(owner, name, functools.partial(meter.timed, phase))
    monkeypatch.setattr(checkpoints, "json", JsonProxy())
    monkeypatch.setattr(node_services, "hashlib", HashlibProxy())
    monkeypatch.setattr(run_values, "_value_json", meter.sized("run_values._value_json", run_values._value_json))
    for module in (observation_contract, observation_values):
        monkeypatch.setattr(module, "canonical_json_bytes",
                            meter.sized("canonical_json_bytes", module.canonical_json_bytes))
    monkeypatch.setattr(observation_values, "canonical_body_chunks",
                        meter.chunked("observation_values.canonical_body_chunks", observation_values.canonical_body_chunks))
    for owner, name, site in (
        (checkpoints._ImmutableValues, "get", "body_load:immutable_values.get"),
        (run_values.RunValues, "resolve", "body_load:run_values.resolve"),
        (observation_values.RunValueStore, "_validate_object", "body_load:observation_existing_object_validate"),
        (observation_values.RunValueStore, "publish", "observation_values.RunValueStore.publish"),
    ):
        patch_preserving(owner, name, functools.partial(meter.counted, site))

    # D0606 split: the shared byte-safety walk, timed under the phase that called it (record :844,
    # the store's payload check, usage, or "outside" for invocation input). Both module aliases of
    # the one function are wrapped; a call already inside byte validation is never timed twice.
    from ai_workflow_engine import byte_safety

    inside_byte_validation = contextvars.ContextVar("d0606_inside_byte_validation", default=False)

    def byte_validation(original):
        @functools.wraps(original)
        def wrapper(*args, **kwargs):
            if meter.bucket is None or inside_byte_validation.get():
                return original(*args, **kwargs)
            token = inside_byte_validation.set(True)
            try:
                return meter.run("byte_validation@" + meter.parent_phase(), original, args, kwargs)
            finally:
                inside_byte_validation.reset(token)
        return wrapper

    for module in (byte_safety, checkpoints):
        patch_preserving(module, "assert_byte_safe", byte_validation)

    def rounded(bucket):
        return {
            "phases": {name: {key: (round(value, 6) if isinstance(value, float) else value) for key, value in entry.items()}
                       for name, entry in sorted(bucket["phases"].items())},
            "bytes": dict(sorted(bucket["bytes"].items())), "calls": dict(sorted(bucket["calls"].items())),
            "executions": dict(sorted(bucket["executions"].items())),
        }

    async def run_cell(cell, history, body_bytes):
        meter.reset(history)
        total = history + window
        root = tmp_path / cell
        files = root / "artifacts"
        files.mkdir(parents=True)
        # Punctuation-bearing ASCII prose in a nonbinary field: the capture's base64/binary
        # fingerprint rule (observability_capture.py:372-385) must not shrink the measured body.
        blob = ("d0510 witness: ordinary body text. " * (body_bytes // 35 + 1))[:body_bytes]
        rounds = []

        def expected(index):
            return {"round": index, "blob": blob}

        def carry(_context, payload):
            index = len(rounds)
            rounds.append(index)
            if meter.bucket == "window":
                meter.window_inputs.append((index, payload))
            record_usage_event(WorkflowUsageEvent(
                provider="fixture", model="fixture", operation="tool", node="carry",
                event_id=f"d0510-{cell}-usage-{index:03d}", input_tokens=3, output_tokens=2, total_tokens=5))
            path = files / f"round-{index:03d}.txt"
            path.write_text(f"{index:03d}".ljust(64, "a"), encoding="ascii")
            return CapabilityResult(output=expected(index), artifacts=[WorkflowArtifact(
                path=str(path), kind="file", source="d0510", owner_node="carry", metadata={"round": index})])

        coordinator = FileWaitCoordinator(root / "native", clock=lambda: _NOW)
        builder = WorkflowEngineBuilder().with_wait_coordinator(coordinator, clock=lambda: _NOW)
        builder.with_checkpoint_store(coordinator.checkpoint_store(JsonlCheckpointStore(root / "native" / "journal.jsonl")))
        builder.with_observation(ObservationConfig(
            enabled=True, bundle_dir=str(root / "obs"), capture="full", artifacts="copy"))
        for name, handler in {
            "admission": lambda c, p: _Gate(status="answered" if c.metadata.get("resume_event") else "pending", data={}),
            "carry": carry,
            "again": lambda _c, _p: "more" if len(rounds) < total else "done",
            "finish": lambda _c, p: p, "expired": lambda _c, p: p,
        }.items():
            builder.register_capability_spec(CapabilitySpec(name=name, kind="deterministic", recovery="safe_retry"), handler)
        engine = builder.register_workflow(WorkflowBuilder("d0510-witness")
            .wait("admission", wait_policy=DurableWaitPolicy(timeout_s=600), timeout_to="expired")
            .step("carry")
            .branch("again", {"more": "carry", "done": "finish"}, decider="again",
                    bounds={"more": total}, exhausted={"more": "done"})
            .step("finish").step("expired").build()).build()
        initial = await engine.run("d0510-witness", {"cell": cell}, goal=WorkflowGoal(
            goal_id=f"d0510-{cell}", workflow_type="d0510-witness", objective="composed cost witness",
            metadata={"run_id": f"d0510-{cell}"}))
        assert initial.status == "requires_user_input" and rounds == [], initial
        assert meter.bucket is None
        outcome = await engine.deliver_wait_event(initial.wait_handle, WaitEvent(
            kind="signal", event_id=f"d0510-{cell}-admission", payload={"start": True}))
        assert meter.bucket == "tail", meter.bucket
        meter.bucket = None  # disarm: everything below is cold verification, never measured
        run_id = initial.wait_handle.run_id

        assert outcome.kind == "executed" and outcome.run_result.status == "completed", outcome
        assert rounds == list(range(total))
        assert outcome.run_result.read_output() == expected(total - 1)
        journal = root / "native" / "journal.jsonl"
        fresh = JsonlCheckpointStore(journal)
        rows = fresh.list(run_id)
        assert [row.step_index for row in rows] == list(range(len(rows)))
        predecessor = None
        for row in rows:
            assert row.data["schema_version"] == CompiledProgressJournal.schema
            assert row.metadata["content_sha256"] == CompiledProgressJournal._digest(row.data)
            assert row.metadata["previous_content_sha256"] == predecessor
            predecessor = row.metadata["content_sha256"]
        machine = rows[-1].data["machine"]
        carry_rows = [row for row in machine["node_results"] if row["node_id"] == "carry"]
        assert len(carry_rows) == total and len(machine["artifacts"]) == total
        events = [fresh.load_value(run_id, digest) for digest in machine["usage"]["event_refs"]]
        ours = [event for event in events if event["event_id"].startswith(f"d0510-{cell}-usage-")]
        assert [event["event_id"] for event in ours] == [f"d0510-{cell}-usage-{index:03d}" for index in range(total)]
        assert sum(event["total_tokens"] for event in ours) == 5 * total
        assert all(event["success"] and event["usage_error"] is None
                   and not event["metadata"].get("usage_unknown") for event in events)
        assert not machine["usage"].get("terminal_uncertainties")
        value_bytes = set()
        for index in range(history, total):
            reference = carry_rows[index]["output_ref"]
            assert fresh.load_value(run_id, reference["digest"]) == expected(index)
            value_bytes.add(reference["size"])
        assert len(value_bytes) == 1 and value_bytes.pop() > observation_values.INLINE_BODY_MAX_BYTES
        payload_bodies, result_bodies, usage_seen = [], [], 0
        for segment in sorted(path for path in (root / "obs" / run_id / "segments").iterdir() if path.is_dir()):
            reader = ObservationReader(segment)
            for item in reader.iter_detail_bodies(kinds={"tool_payload", "tool_result"}, max_body_bytes=4 * body_bytes):
                body = json.loads(item.body_bytes)
                if body.get("capability") == "carry":
                    (payload_bodies if item.envelope.kind == "tool_payload" else result_bodies).append(
                        (body, len(item.body_bytes)))
            usage_seen += sum(1 for _ in reader.iter_usage_events())
        assert len(payload_bodies) == len(result_bodies) == total and usage_seen == len(events)
        assert [index for index, _ in meter.window_inputs] == list(range(history, total))
        for index, received in meter.window_inputs:
            (payload_body, payload_length), (result_body, result_length) = payload_bodies[index], result_bodies[index]
            assert payload_body["payload"] == received and payload_length > observation_values.INLINE_BODY_MAX_BYTES
            assert result_body["output"] == expected(index) and len(result_body["output"]["blob"]) == body_bytes
            assert result_length > observation_values.INLINE_BODY_MAX_BYTES and len(result_body["artifact_refs"]) == 1
        lengths = {}
        with journal.open("rb") as source:
            for line in source:
                if line.strip():
                    row = json.loads(line)
                    lengths[(row["workflow_id"], row["step_index"])] = len(line.rstrip(b"\n"))
        entry = {"cell": cell, "history_rounds": history, "window_rounds": window, "body_param_bytes": body_bytes,
                 "window_value_bytes": carry_rows[history]["output_ref"]["size"], "history_at_window": meter.at_window,
                 "journal_rows": len(rows), "journal_bytes": journal.stat().st_size, "usage_events_total": len(events)}
        for name in ("window", "tail"):
            entry[name] = rounded(meter.data[name])
            entry[name]["journal_rows"] = len(meter.data[name]["rows"])
            entry[name]["journal_row_bytes"] = sum(lengths[key] for key in meter.data[name]["rows"])
        return entry

    cells = [await run_cell("A", 16, small), await run_cell("B", 64, small), await run_cell("C", 16, large)]
    assert cells[0]["window"]["executions"]["carry"] == window
    assert len({json.dumps(cell["window"]["executions"], sort_keys=True) for cell in cells}) == 1
    assert len({cell["window"]["phases"]["progress"]["calls"] for cell in cells}) == 1
    record_property("d0510_witness", json.dumps({
        "schema": "d0510-witness-v2",
        "cells": cells,
        "nesting": {
            "progress": ["snapshot", "journal_record", "journal_record_usage"],
            "journal_record": ["pack", "journal_save"], "journal_record_usage": ["journal_save"],
            "journal_save": ["fence"], "fence": ["store"],
            "capture_start": ["capture_detail"], "capture_terminal": ["capture_detail"],
            "capture_detail": ["capture_persist only if the detail sink persists at record time"],
            "byte_validation@<phase>": "the shared byte-safety walk, attributed to the timed phase that called it; never nested in itself; it is a child of that phase, so do not add it to the parent's own total",
        },
        "coverage": {
            "counted": [
                "checkpoints.json.dumps[sort_keys]: CompiledProgressJournal._digest (manifest hash, fence predecessor re-hash)",
                "checkpoints.json.dumps[unsorted]: checkpoints._value_json (_put value hashing, immutable value writes)",
                "run_values._value_json: run value admission and read verification encodings",
                "canonical_json_bytes: observation_contract and observation_values attributes",
                "observation_values.canonical_body_chunks: body measure, publish and body_sha256 passes",
                "node_services.hashlib.sha256[data]: initial data of sha256 calls in node_services (invocation input digest)",
                "journal_row_bytes: cold JSONL line lengths of rows saved inside each bucket",
            ],
            "not_counted": [
                "gzip-compressed object bytes", "pydantic dump/validate traversals and model_dump_json",
                "byte-safety walk bytes (walk time is the byte_validation@<phase> phases; calls through module-level imports in builder, flow_authoring, memory and planner are not timed)",
                "sha256 update() bytes beyond the counted encoders",
                "fence latest-row reverse read (its row length is in journal_row_bytes of the prior row)",
            ],
            "ascii": "json.dumps uses ensure_ascii=True and the fixture is ASCII: str length equals UTF-8 bytes",
            "cpu": "cpu_s is process_time (all threads); thread_cpu_s is the calling thread only",
        },
    }, sort_keys=True))


if __name__ == "__main__":
    asyncio.run(_phase(Path(sys.argv[1]), sys.argv[2], bool(int(sys.argv[3])), sys.argv[4], sys.argv[5], sys.argv[6] if len(sys.argv) > 6 else "deterministic-fixture"))


def _ordinary_time_out(tmp_path, monkeypatch, shape):
    """A one-second run that really runs out of time at ``work`` (review #44): real clock, no
    injected exhaustion. ``work`` queues for a lane that another run holds; ``shape`` places it
    after a step, after a fanout, or on a loop's second visit. In ``partial`` the time ends just
    after ``work`` was saved as partial."""
    from types import SimpleNamespace

    from ai_workflow_engine.models import SchedulingPolicy
    from ai_workflow_engine.node_replay import NodeReplayRuntime

    now = lambda: datetime.now(timezone.utc)
    lane = SchedulingPolicy(mode="queue", backend_key="gpu")
    case = SimpleNamespace(received=[], rounds=0, first=True,
                           hold=asyncio.Event(), held=asyncio.Event(), release=asyncio.Event())

    async def occupy():
        if case.first and shape != "partial" and case.rounds == (1 if shape == "loop" else 0):
            case.hold.set()
            await case.held.wait()

    async def admission(context, _payload):
        return _Gate(status="answered" if context.metadata.get("resume_event") else "pending", data={})

    async def work(_context, payload):
        case.received.append(payload)
        if case.first and shape == "partial":
            return CapabilityResult(status="partial", output=None, error="ran out of time")
        return {"work": payload}

    async def keep(_context, _payload):
        case.held.set()
        await case.release.wait()

    async def again(_context, _payload):
        case.rounds += 1
        return "again" if case.rounds == 1 else "done"

    async def prepare(_context, _payload):
        await occupy()
        return {"prepared": case.rounds}

    async def items(_context, _payload):
        await occupy()
        return ["a", "b"]

    async def item(_context, payload):
        return {"item": payload}

    async def finish(_context, payload):
        return payload

    wrap = NodeReplayRuntime.wrap

    def park_after_partial_work(replay, node, fn, *, definition=None):
        execute = wrap(replay, node, fn, definition=definition)

        async def held(state):
            update = await execute(state)
            if case.first and shape == "partial" and node.id == "work":
                await asyncio.Event().wait()
            return update

        return held

    monkeypatch.setattr(NodeReplayRuntime, "wrap", park_after_partial_work)
    coordinator = FileWaitCoordinator(tmp_path, clock=now)
    builder = WorkflowEngineBuilder().with_wait_coordinator(coordinator, clock=now)
    builder.with_checkpoint_store(coordinator.checkpoint_store(JsonlCheckpointStore(tmp_path / "progress.jsonl")))
    builder.with_profile(WorkflowProfile(workflow_type="ordinary", limits=RuntimeLimits(timeout_s=1.0)))
    for name, handler in {"admission": admission, "work": work, "again": again, "prepare": prepare, "keep": keep,
                          "items": items, "item": item, "finish": finish}.items():
        builder.register_capability_spec(
            CapabilitySpec(name=name, kind="deterministic", recovery="safe_retry"), handler)
    flow = WorkflowBuilder("ordinary").wait(
        "admission", wait_policy=DurableWaitPolicy(timeout_s=600), timeout_to="finish")
    if shape in {"fanout", "partial"}:
        flow = flow.step("items").fanout("all", capability="item", items_key="items").step("work", scheduling=lane)
    elif shape == "loop":
        flow = (flow.step("prepare").step("work", scheduling=lane)
                .branch("again", {"again": "prepare", "done": "finish"}, decider="again", bounds={"again": 2}))
    else:
        flow = flow.step("prepare").step("work", scheduling=lane)
    builder.register_workflow(flow.step("finish").build())
    builder.register_workflow(
        WorkflowBuilder("holder").step("keep", scheduling=lane).build(),
        profile=WorkflowProfile(workflow_type="holder", limits=RuntimeLimits(timeout_s=None)))
    case.engine = builder.build()
    return case


@pytest.mark.asyncio
@pytest.mark.parametrize("shape,expected", [
    ("step", {"prepared": 0}),
    ("fanout", [{"item": "a"}, {"item": "b"}]),
    ("partial", [{"item": "a"}, {"item": "b"}]),
    ("loop", {"prepared": 1}),
])
async def test_an_ordinary_time_out_can_be_continued_and_the_step_gets_its_own_input(
        tmp_path, monkeypatch, shape, expected):
    case = _ordinary_time_out(tmp_path, monkeypatch, shape)
    goal = WorkflowGoal(goal_id="ordinary", workflow_type="ordinary", objective="finish",
                        metadata={"run_id": "ordinary-run"})

    async def hold_the_lane():
        await case.hold.wait()
        await case.engine.run("holder", {})

    holder = asyncio.create_task(hold_the_lane())
    paused = await case.engine.run("ordinary", {"seed": 1}, goal=goal)
    assert paused.wait_handle is not None, paused
    failed = await case.engine.deliver_wait_event(
        paused.wait_handle, WaitEvent(kind="signal", event_id="go", payload={"continue": True}))
    assert failed.run_result.status == "failed", failed
    case.hold.set()
    case.release.set()
    await holder
    case.first, before = False, len(case.received)

    continued = await case.engine.continue_time_exhausted("ordinary", {"seed": 1}, goal=goal, amendment={
        "event_id": "more-time", "source_wait_id": paused.wait_handle.wait_id, "source_event_id": "go",
        "expected_timeout_s": 1.0, "new_total_timeout_s": 60.0, "reason": "It needs more time"})

    assert continued.kind == "executed", continued
    assert continued.run_result.status == "completed", continued.run_result.error
    assert case.received[before:] == [expected]


@pytest.mark.asyncio
async def test_time_that_ends_before_a_replan_does_not_bring_the_refused_plan_back(tmp_path):
    import time

    from ai_workflow_engine import PlanArtifact, PlanTask, Replan

    now = lambda: datetime.now(timezone.utc)
    calls, plans, slow = [], [], [True]

    class SlowStore(JsonlCheckpointStore):
        """The time ends after the run was sent back and before the planner is asked again."""

        def save(self, checkpoint):
            super().save(checkpoint)
            if (slow[0] and checkpoint.data["cursor"] == {"node_id": "round", "position": "before"}
                    and "review" in checkpoint.data["machine"]["routes"]):
                slow[0] = False
                time.sleep(1.2)

    async def admission(context, _payload):
        return _Gate(status="answered" if context.metadata.get("resume_event") else "pending", data={})

    async def compile_round(_context, _payload):
        plans.append(1)
        names = ("a", "b" if len(plans) == 1 else "b2")
        return PlanArtifact(goal="Collect.", tasks=[
            PlanTask(task_id=name, description=name, capability="collect", payload=name) for name in names])

    async def collect(_context, payload):
        calls.append(payload)
        return {"unit": payload}

    async def accept(_context, row):
        return "reject" if row["input"] == "b" else "accept"

    async def review(_context, payload):
        if "b2" not in calls:
            return CapabilityResult(status="rejected", error="b is wrong")
        return CapabilityResult(status="accepted", output={"ok": True})

    async def expired(_context, payload):
        return payload

    coordinator = FileWaitCoordinator(tmp_path, clock=now)
    builder = WorkflowEngineBuilder().with_wait_coordinator(coordinator, clock=now)
    builder.with_checkpoint_store(coordinator.checkpoint_store(SlowStore(tmp_path / "progress.jsonl")))
    builder.with_profile(WorkflowProfile(workflow_type="replanned", limits=RuntimeLimits(timeout_s=1.0)))
    for name, handler in {"admission": admission, "compile": compile_round, "collect": collect, "accept": accept,
                          "review": review, "expired": expired}.items():
        builder.register_capability_spec(
            CapabilitySpec(name=name, kind="deterministic", recovery="safe_retry"), handler)
    builder.register_workflow(
        WorkflowBuilder("replanned")
        .wait("admission", wait_policy=DurableWaitPolicy(timeout_s=600), timeout_to="expired")
        .plan("round", capability="compile", item_gate="accept")
        .evaluate("review", target="collect", on_reject=Replan("round")).step("expired").build())
    engine = builder.build()
    goal = WorkflowGoal(goal_id="replanned", workflow_type="replanned", objective="finish",
                        metadata={"run_id": "replanned-run"})
    paused = await engine.run("replanned", {}, goal=goal)
    failed = await engine.deliver_wait_event(
        paused.wait_handle, WaitEvent(kind="signal", event_id="go", payload={"continue": True}))
    assert failed.run_result.status == "failed" and len(plans) == 1, failed

    continued = await engine.continue_time_exhausted("replanned", {}, goal=goal, amendment={
        "event_id": "more-time", "source_wait_id": paused.wait_handle.wait_id, "source_event_id": "go",
        "expected_timeout_s": 1.0, "new_total_timeout_s": 60.0, "reason": "It needs more time"})

    assert continued.kind == "executed", continued
    assert continued.run_result.status == "completed", continued.run_result.error
    assert len(plans) == 2 and calls == ["a", "b", "b2"]


@pytest.mark.asyncio
async def test_g1_adopts_a_child_whose_attempt_limit_was_raised(tmp_path, monkeypatch):
    import shutil

    root = tmp_path / "store"
    shutil.copytree(_G1_FIXTURES / "legacy_fbfab1e_time_recovery" / "store", root)
    case = await _time_exhausted_case(root, monkeypatch, prepared=False, state_bytes=8, state_tail=_G1_TAIL)
    request = dict(goal=case.goal, amendment=case.amendment)
    child = next(record for record in await case.build().wait_coordinator.stalled(_clock(root))
                 if record.time_recovery is not None)
    amended = await case.build().amend_wait_recovery_policy(
        case.amendment, workflow_id="time-exhausted", amendment=dict(
            command_id="raise", expected_version=child.version, reason="raise the limit",
            expected_max_resume_attempts=child.policy.max_resume_attempts, new_max_resume_attempts=9))

    source = await case.build().saved_run_adoption_source("time-exhausted", case.payload, **request)
    pair = dict(source_revision=source.source_revision, source_digest=source.source_digest)
    receipt = await case.build().adopt_saved_run("time-exhausted", case.payload, **request, **pair)
    assert await case.build().adopt_saved_run("time-exhausted", case.payload, **request, **pair) == receipt

    successor = await case.build().wait_coordinator.get(receipt.target.wait_id)
    assert successor.policy.max_resume_attempts == 9
    assert successor.recovery_policy_changes == amended.recovery_policy_changes
    done = await case.build().continue_time_exhausted("time-exhausted", case.payload, **request)
    assert done.kind == "executed" and done.run_result.status == "completed", done


@pytest.mark.asyncio
async def test_g1_adopted_run_is_recorded_as_the_next_segment(tmp_path, monkeypatch):
    """Observation on: the child died in segment 2, so the adopted run is another attempt of segment 2."""
    import shutil

    from ai_workflow_engine.observation_bundle import ObservationSegment, open_observation_run_bundle
    from ai_workflow_engine.segment_lifecycle import attempt_segment_id, commit_attempt
    from ai_workflow_viewer import FileEventSource

    root = tmp_path / "store"
    shutil.copytree(_G1_FIXTURES / "legacy_fbfab1e_time_recovery" / "store", root)
    # The fixture ran without observation: give the child and its last row the numbers it would have had.
    rows = (root / "progress.jsonl").read_text().splitlines()
    head = json.loads(rows[-1])
    head["data"]["machine"]["segment_index"] = 2
    head["metadata"]["content_sha256"] = CompiledProgressJournal._digest(head["data"])
    (root / "progress.jsonl").write_text("\n".join([*rows[:-1], json.dumps(head)]) + "\n")
    control = json.loads((root / "coordinator.json").read_text())
    child = next(record for record in control["records"].values() if record.get("time_recovery"))
    child["origin_segment_index"] = 1
    (root / "coordinator.json").write_text(json.dumps(control))

    case = await _time_exhausted_case(root, monkeypatch, prepared=False, state_bytes=8, state_tail=_G1_TAIL,
                                      observation=True)
    request = dict(goal=case.goal, amendment=case.amendment)
    engine = case.build()
    definition, bundles = engine.workflows["time-exhausted"], root / "observation"
    run_id = child["run_id"]
    open_observation_run_bundle(bundles, run_id).finalize(definition, status="requires_user_input")
    first = attempt_segment_id(run_id, 1, 1)
    open_observation_run_bundle(bundles, run_id, segment=ObservationSegment(
        segment_id=first, segment_index=1, kind="resume", attempt=1,
        definition_digest=definition.definition_digest())).finalize(definition, status="failed")
    assert commit_attempt(bundles, run_id, first)

    source = await engine.saved_run_adoption_source("time-exhausted", case.payload, **request)
    await engine.adopt_saved_run("time-exhausted", case.payload, **request,
                                 source_revision=source.source_revision, source_digest=source.source_digest)
    done = await case.build().continue_time_exhausted("time-exhausted", case.payload, **request)

    assert done.run_result.status == "completed" and done.terminal_observation == "recorded", done
    group = FileEventSource(bundles).read_group(run_id)
    assert [segment.segment_index for segment in group.segments] == [0, 1, 2]
    assert group.segments[-1].data.meta.status == "completed"
