"""Execute, assemble, and verify an engine release without importing runtime code.

The release contract is latest-only. This script deliberately has no compatibility commands for
the pre-v0.11.5 manifest shape: evidence is created by commands this process actually executes,
builds are bound to a clean annotated-tag checkout, and consumers verify one closed directory
before installing any wheel.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import signal
import subprocess
import sys
import threading
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

_SCRIPT_DIR = Path(__file__).resolve().parent
if str(_SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPT_DIR))

# This script ships INSIDE the closed release directory it validates, so importing its sibling
# must not write __pycache__ there and make the bundle reject its own inventory. Scoped to
# standalone execution and set before the sibling import: importing this module from tests or
# tooling must not mutate the caller's process-global bytecode policy.
if __name__ == "__main__":
    sys.dont_write_bytecode = True

from release_contract import (  # noqa: E402
    VERIFIER_FILENAMES,
    assemble_manifest,
    copy_regular_file,
    hash_path,
    inspect_wheel,
    load_evidence_record,
    manifest_bundle_filenames,
    tagged_source,
    validate_gate_record,
    verify_bundle,
    write_sha256sums,
    _normalize_utc_now,
)
from release_toolchain import (  # noqa: E402
    EXPECTED_PACKAGES,
    ReleaseError,
    candidate_source,
)

MAX_RETAINED_LOG_BYTES = 16 << 20


def _atomic_json(path: Path, value: Mapping[str, Any]) -> None:
    if path.exists():
        raise ReleaseError(f"refusing to overwrite evidence file: {path}")
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.tmp-{os.getpid()}")
    try:
        with temporary.open("x", encoding="utf-8") as handle:
            json.dump(value, handle, sort_keys=True, indent=2)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    finally:
        try:
            temporary.unlink()
        except FileNotFoundError:
            pass


def _strict_command(command: Sequence[str]) -> list[str]:
    if not command:
        raise ReleaseError("gate command must be a nonempty argv list")
    argv: list[str] = []
    for index, token in enumerate(command):
        if type(token) is not str or not token or "\x00" in token:
            raise ReleaseError(f"gate command token {index} must be a nonblank string")
        argv.append(token)
    return argv


def _strict_timeout(value: float | None) -> float | None:
    if value is None:
        return None
    if type(value) not in {int, float} or not math.isfinite(value) or value <= 0:
        raise ReleaseError("timeout_s must be finite and > 0")
    return float(value)


def _signal_group(pid: int, sig: signal.Signals) -> None:
    try:
        os.killpg(pid, sig)
    except PermissionError:
        os.kill(pid, 0)  # macOS: raises again unless the process has ended and is not reaped yet


def _stop_process(process: subprocess.Popen[bytes]) -> None:
    if process.poll() is not None:
        return
    try:
        if os.name == "posix":
            _signal_group(process.pid, signal.SIGTERM)
        else:
            process.terminate()
        process.wait(timeout=2)
        return
    except (ProcessLookupError, subprocess.TimeoutExpired):
        pass
    try:
        if os.name == "posix":
            _signal_group(process.pid, signal.SIGKILL)
        else:
            process.kill()
    except ProcessLookupError:
        pass
    process.wait()


def execute_gate(
    *,
    name: str,
    command: Sequence[str],
    cwd: Path,
    record_path: Path,
    log_path: Path,
    timeout_s: float | None,
    environment: Mapping[str, str] | None = None,
    build_fields: Mapping[str, Any] | None = None,
    child_umask: int | None = None,
    post_success: Callable[[], Mapping[str, Any] | None] | None = None,
) -> dict[str, Any]:
    """Execute one command and create evidence from the observed process and retained log."""

    if name not in {"build", "test", "smoke"}:
        raise ReleaseError("gate name must be build, test, or smoke")
    argv = _strict_command(command)
    timeout_s = _strict_timeout(timeout_s)
    working_directory = cwd.resolve(strict=True)
    if not working_directory.is_dir():
        raise ReleaseError("gate working directory must be a directory")
    observed_source_commit = _git(working_directory, "rev-parse", "HEAD")
    if _git(working_directory, "status", "--porcelain=v1", "--untracked-files=all"):
        raise ReleaseError("gate checkout must be clean before command execution")
    if (
        build_fields is not None
        and build_fields.get("source_commit") != observed_source_commit
    ):
        raise ReleaseError(
            "build evidence source_commit does not equal the working directory HEAD"
        )
    if record_path.resolve(strict=False) == log_path.resolve(strict=False):
        raise ReleaseError("gate record and log must be different files")
    if record_path.exists() or log_path.exists():
        raise ReleaseError("gate evidence paths must not already exist")
    record_path.parent.mkdir(parents=True, exist_ok=True)
    log_path.parent.mkdir(parents=True, exist_ok=True)

    started_at = _normalize_utc_now()
    total_bytes = 0
    retained_bytes = 0
    drain_error: BaseException | None = None
    process: subprocess.Popen[bytes] | None = None
    process_error: BaseException | None = None
    timed_out = False
    post_fields: dict[str, Any] = {}
    old_umask: int | None = None

    with log_path.open("xb") as log:
        try:
            if child_umask is not None:
                old_umask = os.umask(child_umask)
            process = subprocess.Popen(
                argv,
                cwd=str(working_directory),
                env=dict(environment) if environment is not None else None,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                start_new_session=(os.name == "posix"),
            )
        except BaseException as exc:
            process_error = exc
        finally:
            if old_umask is not None:
                os.umask(old_umask)

        def drain() -> None:
            nonlocal total_bytes, retained_bytes, drain_error
            try:
                assert process is not None and process.stdout is not None
                while True:
                    chunk = process.stdout.read(64 << 10)
                    if not chunk:
                        break
                    total_bytes += len(chunk)
                    remaining = MAX_RETAINED_LOG_BYTES - retained_bytes
                    if remaining > 0:
                        kept = chunk[:remaining]
                        log.write(kept)
                        retained_bytes += len(kept)
            except BaseException as exc:
                drain_error = exc

        thread: threading.Thread | None = None
        if process is not None:
            thread = threading.Thread(target=drain, name=f"release-{name}-log", daemon=True)
            thread.start()
            try:
                process.wait(timeout=timeout_s)
            except subprocess.TimeoutExpired:
                timed_out = True
                _stop_process(process)
            except BaseException as exc:
                process_error = exc
                _stop_process(process)
            thread.join(timeout=5)
            if thread.is_alive():
                process_error = ReleaseError("gate output drainer did not settle")
                _stop_process(process)
                thread.join(timeout=2)
        if drain_error is not None and process_error is None:
            process_error = drain_error

        exit_code = (
            127
            if process is None
            else 124
            if timed_out
            else process.returncode
            if process.returncode is not None
            else 1
        )
        if process_error is None and exit_code == 0:
            try:
                if _git(working_directory, "rev-parse", "HEAD") != observed_source_commit:
                    raise ReleaseError("gate command changed the checkout HEAD")
                if _git(
                    working_directory,
                    "status",
                    "--porcelain=v1",
                    "--untracked-files=all",
                ):
                    raise ReleaseError("gate command left the checkout dirty")
                if post_success is not None:
                    post_fields.update(dict(post_success() or {}))
            except BaseException as exc:
                process_error = exc
                exit_code = 1
                diagnostic = f"\nrelease post-check failed: {exc}\n".encode("utf-8")
                total_bytes += len(diagnostic)
                remaining = MAX_RETAINED_LOG_BYTES - retained_bytes
                if remaining > 0:
                    kept = diagnostic[:remaining]
                    log.write(kept)
                    retained_bytes += len(kept)
        log.flush()
        os.fsync(log.fileno())

    log_size, log_sha = hash_path(log_path)
    completed_at = _normalize_utc_now()
    status = "passed" if process_error is None and exit_code == 0 and not timed_out else "failed"
    record: dict[str, Any] = {
        "name": name,
        "command_argv": argv,
        "status": status,
        "started_at_utc": started_at,
        "completed_at_utc": completed_at,
        "exit_code": int(exit_code),
        "working_directory": str(working_directory),
        "source_commit": observed_source_commit,
        "log_filename": log_path.name,
        "log_size_bytes": log_size,
        "log_total_bytes": total_bytes,
        "log_truncated": total_bytes > log_size,
        "log_sha256": log_sha,
    }
    if build_fields is not None:
        record.update(dict(build_fields))
    record.update(post_fields)
    if status == "passed":
        validate_gate_record(record, expected_name=name, build=(name == "build"))
    _atomic_json(record_path, record)

    if timed_out:
        raise ReleaseError(f"{name} gate timed out after {timeout_s:g}s")
    if process_error is not None:
        if isinstance(process_error, (KeyboardInterrupt, SystemExit)):
            raise process_error
        raise ReleaseError(f"{name} gate failed before evidence approval: {process_error}")
    if exit_code != 0:
        raise ReleaseError(f"{name} gate command exited with {exit_code}")
    return record


def _git(repo: Path, *args: str) -> str:
    try:
        return subprocess.run(
            ["git", "-C", str(repo), *args],
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()
    except subprocess.CalledProcessError as exc:
        detail = exc.stderr.strip() or exc.stdout.strip() or str(exc)
        raise ReleaseError(f"git {' '.join(args)} failed: {detail}") from exc


def _inspect_wheel_directory(directory: Path, matrix: Mapping[str, str]) -> dict[str, dict[str, Any]]:
    root = directory.resolve(strict=True)
    if not root.is_dir():
        raise ReleaseError(f"wheel output is not a directory: {root}")
    children = list(root.iterdir())
    if not children:
        raise ReleaseError(f"wheel output is empty: {root}")
    if any(child.suffix != ".whl" for child in children):
        raise ReleaseError("wheel output directory must contain wheels only")
    inspected = [inspect_wheel(child) for child in children]
    by_package = {item["package"]: item for item in inspected}
    if len(by_package) != len(inspected) or set(by_package) != set(EXPECTED_PACKAGES):
        raise ReleaseError("wheel output must contain exactly one wheel for each release package")
    for package, version in matrix.items():
        if by_package[package]["version"] != version:
            raise ReleaseError(f"wheel output version disagrees with tagged source for {package}")
    return by_package


def run_reproducible_build(
    *,
    repo: Path,
    tag: str | None = None,
    source_commit: str | None = None,
    wheel_dir: Path,
    record_path: Path,
    log_path: Path,
    timeout_s: float,
) -> dict[str, Any]:
    """Build all three wheels from an exact commit using the closed release toolchain."""

    if (tag is None) == (source_commit is None):
        raise ReleaseError("build requires exactly one of tag or source_commit")
    source = (
        tagged_source(repo, tag)
        if tag is not None
        else candidate_source(repo, str(source_commit))
    )
    from release_build import run_recorded_build

    return run_recorded_build(
        repo=repo,
        source=source,
        wheel_dir=wheel_dir,
        record_path=record_path,
        log_path=log_path,
        timeout_s=timeout_s,
        execute_gate=execute_gate,
        inspect_wheel_directory=_inspect_wheel_directory,
    )


def compare_builds(
    *,
    repo: Path,
    first: Path,
    second: Path,
    tag: str | None = None,
    source_commit: str | None = None,
) -> dict[str, str]:
    if (tag is None) == (source_commit is None):
        raise ReleaseError("compare-builds requires exactly one of tag or source_commit")
    source = (
        tagged_source(repo, tag)
        if tag is not None
        else candidate_source(repo, str(source_commit))
    )
    first_matrix = _inspect_wheel_directory(first, source["matrix"])
    second_matrix = _inspect_wheel_directory(second, source["matrix"])
    result: dict[str, str] = {}
    for package in sorted(EXPECTED_PACKAGES):
        left = first_matrix[package]
        right = second_matrix[package]
        for field in (
            "package",
            "version",
            "filename",
            "size_bytes",
            "sha256",
            "generator",
        ):
            if left[field] != right[field]:
                raise ReleaseError(
                    f"reproducible build mismatch for {package}.{field}: "
                    f"{left[field]!r} != {right[field]!r}"
                )
        result[left["filename"]] = left["sha256"]
    return result


def run_installed_smoke(
    *,
    wheels: list[Path],
    venv_dir: Path,
    work_dir: Path,
) -> None:
    """Install the exact matrix outside the repository and exercise public runtime doors."""

    inspected = [inspect_wheel(path) for path in wheels]
    matrix = {item["package"]: item for item in inspected}
    if len(matrix) != len(inspected) or set(matrix) != set(EXPECTED_PACKAGES):
        raise ReleaseError("installed smoke requires the exact three-package wheel matrix")
    for label, directory in (("venv", venv_dir), ("smoke work", work_dir)):
        if directory.exists() and any(directory.iterdir()):
            raise ReleaseError(f"{label} directory must start empty: {directory}")
        directory.mkdir(parents=True, exist_ok=True)
    smoke_environment = dict(os.environ)
    smoke_environment.pop("PYTHONPATH", None)
    smoke_environment.pop("PYTHONHOME", None)
    smoke_environment["PYTHONDONTWRITEBYTECODE"] = "1"
    subprocess.run([sys.executable, "-m", "venv", str(venv_dir)], check=True)
    venv_python = (
        venv_dir / "Scripts" / "python.exe"
        if os.name == "nt"
        else venv_dir / "bin" / "python"
    )
    subprocess.run(
        [
            str(venv_python),
            "-m",
            "pip",
            "install",
            *[
                (
                    f"ai-workflow-tools[openai] @ {path.resolve(strict=True).as_uri()}"
                    if inspect_wheel(path)["package"] == "ai-workflow-tools"
                    else str(path.resolve(strict=True))
                )
                for path in wheels
            ],
        ],
        check=True,
        cwd=str(work_dir),
        env=smoke_environment,
    )
    expected_versions = {
        package: item["version"] for package, item in matrix.items()
    }
    smoke_program = r'''
import asyncio
import importlib.metadata
import json
import shutil
import sys
import threading
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote

import ai_workflow_engine
from ai_workflow_engine import (
    DurableWaitPolicy,
    HydratedObservationDetail,
    InMemoryWaitCoordinator,
    JsonlCheckpointStore,
    ObservationConfig,
    ObservationDetail,
    ObservationJsonBody,
    WaitEvent,
    WorkflowArtifact,
    WorkflowBuilder,
    WorkflowEngineBuilder,
    WorkflowGoal,
    WorkflowTraceEvent,
    open_observation_run_bundle,
)
from ai_workflow_engine.models import (
    CapabilityResult,
    RuntimeLimits,
    WorkflowProfile,
    WorkflowUsageEvent,
)
from ai_workflow_engine.llm_protocol import LLMRequest
from ai_workflow_engine.usage_events import record_usage_event
from ai_workflow_engine.observation_values import body_sha256
from ai_workflow_engine.workflow import Retry
from ai_workflow_tools.providers.openai_compatible import (
    NoAuth,
    OpenAICompatibleLLMClient,
    OpenAICompatibleProviderConfig,
)
from ai_workflow_tools.testing.openai_compatible import (
    OpenAICompatibleTestServer,
    ProviderTestResponse,
)
from ai_workflow_viewer import (
    FileEventSource,
    JsonlObservationViewer,
    build_observation_graph,
    export_observation_group,
    observation_group_to_html,
    serve_viewer,
)
from ai_workflow_viewer.detail_delivery import PREVIEW_BYTES, prepare_detail_delivery
from pydantic import BaseModel
import ai_workflow_tools
import ai_workflow_viewer

root = Path(sys.argv[1]).resolve()
expected = json.loads(sys.argv[2])
for package, version in expected.items():
    assert importlib.metadata.version(package) == version

class GateState(BaseModel):
    status: str
    value: str = ""

def durable_engine(coordinator, clock, *, workflow_id, two_gates=False):
    calls = {"gate": 0, "second": 0, "finish": 0, "escalate": 0}

    def gate(context, _payload):
        calls["gate"] += 1
        event = context.metadata.get("resume_event")
        return GateState(
            status="answered" if event is not None else "pending",
            value="" if event is None else str(event),
        )

    def second(context, _payload):
        calls["second"] += 1
        event = context.metadata.get("resume_event")
        return GateState(status="answered" if event is not None else "pending")

    def finish(_context, payload):
        calls["finish"] += 1
        # Declared typed boundary (input_model=GateState): the gate's value really arrives.
        return {"finished": True, "value": payload.value}

    def escalate(_context, _payload):
        calls["escalate"] += 1
        return {"escalated": True}

    builder = WorkflowEngineBuilder().with_wait_coordinator(coordinator, clock=clock)
    builder.register_capability("gate", gate)
    builder.register_capability("second", second)
    builder.register_capability("finish", finish, input_model=GateState)
    builder.register_capability("escalate", escalate)
    flow = WorkflowBuilder(workflow_id).human(
        "gate",
        wait_policy=DurableWaitPolicy(timeout_s=60),
        timeout_to="escalate",
    )
    if two_gates:
        flow = flow.human(
            "second",
            wait_policy=DurableWaitPolicy(timeout_s=60),
            timeout_to="escalate",
        )
    builder.register_workflow(flow.step("finish").step("escalate").build())
    return builder.build(), calls

async def main():
    recorded_provider_requests = []

    def provider_response(request):
        recorded_provider_requests.append(request)
        return ProviderTestResponse(
            200,
            {
                "id": "provider-request-installed",
                "model": "installed-model",
                "choices": [
                    {
                        "message": {"content": "installed-provider-ok"},
                        "finish_reason": "stop",
                    }
                ],
                "usage": {
                    "prompt_tokens": 5,
                    "completion_tokens": 3,
                    "total_tokens": 8,
                    "prompt_tokens_details": {"cached_tokens": 2},
                    "completion_tokens_details": {"reasoning_tokens": 1},
                },
            },
            headers={"x-request-id": "provider-request-installed"},
        )

    with OpenAICompatibleTestServer(provider_response) as provider_server:
        provider_client = OpenAICompatibleLLMClient(
            OpenAICompatibleProviderConfig(
                base_url=provider_server.base_url,
                model="installed-model",
                provider="installed-loopback",
                auth=NoAuth(),
                timeout_s=5,
            )
        )
        try:
            provider_result = await provider_client(
                LLMRequest(
                    user="installed provider smoke",
                    invocation_id="installed-provider-invocation",
                )
            )
        finally:
            await provider_client.aclose()
    assert provider_result.text == "installed-provider-ok"
    assert provider_result.invocation_id == "installed-provider-invocation"
    assert provider_result.metadata["provider_request_id"] == "provider-request-installed"
    assert provider_result.normalized_usage.uncached_input_tokens == 3
    assert provider_result.normalized_usage.cache_read_input_tokens == 2
    assert provider_result.normalized_usage.non_reasoning_output_tokens == 2
    assert provider_result.normalized_usage.reasoning_output_tokens == 1
    assert len(recorded_provider_requests) == 1
    assert "authorization" not in recorded_provider_requests[0].headers

    ordinary_root = root / "ordinary"
    ordinary_builder = WorkflowEngineBuilder().with_observation(
        ObservationConfig(enabled=True, bundle_dir=str(ordinary_root))
    ).with_checkpoint_store(JsonlCheckpointStore(root / "ordinary-progress.jsonl"))
    ordinary_builder.register_capability(
        "double", lambda _context, payload: {"value": payload["value"] * 2},
        kind="deterministic",
    )
    ordinary_builder.register_workflow(
        WorkflowBuilder("ordinary").step("double").build()
    )
    ordinary = await ordinary_builder.build().run(
        "ordinary",
        {"value": 21},
        goal=WorkflowGoal(
            workflow_type="ordinary",
            objective="installed wheel smoke",
            metadata={"run_id": "installed-ordinary"},
        ),
    )
    assert ordinary.status == "completed"
    assert ordinary.read_output() == {"value": 42}
    ordinary_group = FileEventSource(ordinary_root).read_group("installed-ordinary")
    assert ordinary_group.status == "completed"
    starts = [event for event in ordinary_group.trace_events if event.phase == "node:execution:start"]
    ends = [event for event in ordinary_group.trace_events if event.phase == "node:execution:end"]
    progress = [event for event in ordinary_group.trace_events if event.phase == "node:progress:end"]
    assert len(starts) == len(ends) == 1 and progress
    assert starts[0].metadata["span_id"] == ends[0].metadata["span_id"]
    assert ends[0].metadata["elapsed_ns"] >= sum(event.metadata["elapsed_ns"] for event in progress)
    calls = [event for event in ordinary_group.trace_events if event.phase in {"tool:request", "tool:result"}]
    assert len(calls) == 2 and calls[0].metadata["capability_call_id"] == calls[1].metadata["capability_call_id"]
    graph = build_observation_graph(ordinary_group.definition, ordinary_group.trace_events)
    assert graph.nodes["double"].elapsed_ms == ends[0].metadata["elapsed_ns"] // 1_000_000

    # v4 viewer qualification from installed wheels: the initial page remains envelope-only,
    # while preview, exact download, and static export cross the engine-owned integrity door.
    viewer_root = root / "viewer-v4"
    viewer_bundle = open_observation_run_bundle(viewer_root, "installed-viewer-v4")
    viewer_body = ObservationJsonBody(
        value={
            "payload": "VIEWER-HEAD" + ("v" * (512 * 1024)) + "VIEWER-TAIL"
        }
    )
    viewer_detail = ObservationDetail(
        detail_id="installed-viewer-detail",
        event_id="installed-viewer-event",
        invocation_id="installed-viewer-invocation",
        kind="llm_response",
        content_type="application/json",
        body=viewer_body,
        digest=body_sha256(viewer_body),
    )
    viewer_bundle.trace_sink.record(
        WorkflowTraceEvent(
            event_id="installed-viewer-request",
            node="inspect",
            phase="llm:request",
            invocation_id="installed-viewer-invocation",
            detail_capture="capture_mode_off",
        )
    )
    viewer_bundle.trace_sink.record(
        WorkflowTraceEvent(
            event_id="installed-viewer-event",
            node="inspect",
            phase="llm:response",
            invocation_id="installed-viewer-invocation",
            detail_capture="captured",
            detail_refs=[viewer_detail.detail_id],
        )
    )
    viewer_bundle.detail_sink.record(viewer_detail)
    viewer_bundle.usage_sink.record(
        WorkflowUsageEvent(
            event_id="installed-viewer-usage",
            node="inspect",
            invocation_id="installed-viewer-invocation",
            provider="installed-smoke",
            operation="chat",
            success=True,
        )
    )
    viewer_artifact_source = root / "viewer-artifact-source.png"
    viewer_artifact_bytes = b"\x89PNG\r\n\x1a\ninstalled-viewer-artifact"
    viewer_artifact_source.write_bytes(viewer_artifact_bytes)
    viewer_definition = WorkflowBuilder("installed-viewer").step("inspect").build()
    viewer_bundle.finalize(
        viewer_definition,
        status="completed",
        artifacts=[
            WorkflowArtifact(
                artifact_id="installed-viewer-artifact",
                path=str(viewer_artifact_source),
                kind="media",
                source="installed-smoke",
                owner_node="inspect",
                metadata={"role": "screenshot", "media_type": "image/png"},
            )
        ],
    )
    viewer_source = FileEventSource(viewer_root)
    viewer_group = viewer_source.read_group("installed-viewer-v4")
    viewer_html = observation_group_to_html(viewer_group)
    assert "installed-viewer-detail" in viewer_html
    assert "VIEWER-HEAD" not in viewer_html and "VIEWER-TAIL" not in viewer_html

    viewer_reader = viewer_source.reader_for_segment(
        "installed-viewer-v4", viewer_bundle.path.name
    )
    persisted_viewer_detail = viewer_reader.get_detail(
        "installed-viewer-detail",
        invocation_id="installed-viewer-invocation",
    )
    [hydrated_viewer_detail] = viewer_reader.iter_detail_bodies(
        kinds={"llm_response"},
        max_body_bytes=persisted_viewer_detail.body.byte_length,
    )
    assert isinstance(hydrated_viewer_detail, HydratedObservationDetail)
    assert hydrated_viewer_detail.envelope == persisted_viewer_detail
    expected_viewer_body = viewer_reader.read_body_bytes(
        persisted_viewer_detail,
        max_bytes=persisted_viewer_detail.body.byte_length,
    )
    assert hydrated_viewer_detail.body_bytes == expected_viewer_body
    preview_delivery = prepare_detail_delivery(
        viewer_source,
        run_id="installed-viewer-v4",
        segment_id=viewer_bundle.path.name,
        detail_id="installed-viewer-detail",
        invocation_id="installed-viewer-invocation",
        mode="preview",
    )
    preview_body = b"".join(preview_delivery.chunks)
    assert preview_body == expected_viewer_body[:PREVIEW_BYTES]
    assert b"VIEWER-HEAD" in preview_body and b"VIEWER-TAIL" not in preview_body
    exact_delivery = prepare_detail_delivery(
        viewer_source,
        run_id="installed-viewer-v4",
        segment_id=viewer_bundle.path.name,
        detail_id="installed-viewer-detail",
        invocation_id="installed-viewer-invocation",
        mode="download",
    )
    assert b"".join(exact_delivery.chunks) == expected_viewer_body
    export_root = root / "viewer-export"
    export_index = export_observation_group(viewer_group, export_root)
    [exported_body] = (export_root / "details").glob("body-*.bin")
    assert exported_body.read_bytes() == expected_viewer_body
    [exported_artifact] = export_root.glob("artifacts/segment-*/artifacts/*")
    assert exported_artifact.read_bytes() == viewer_artifact_bytes
    assert "file://" not in export_index.read_text(encoding="utf-8")
    [viewer_artifact_row] = json.loads(
        (viewer_bundle.path / "artifacts.json").read_text(encoding="utf-8")
    )
    archived_artifact = viewer_bundle.path / viewer_artifact_row["bundle_path"]
    tampered_artifact = bytearray(viewer_artifact_bytes)
    tampered_artifact[-1] ^= 0x01
    archived_artifact.write_bytes(tampered_artifact)
    viewer_server = serve_viewer(JsonlObservationViewer(viewer_source), port=0)
    viewer_thread = threading.Thread(target=viewer_server.serve_forever, daemon=True)
    viewer_thread.start()
    encoded_artifact_path = "/".join(
        quote(part, safe="") for part in viewer_artifact_row["bundle_path"].split("/")
    )
    artifact_url = (
        f"http://127.0.0.1:{viewer_server.server_address[1]}/artifact/"
        f"installed-viewer-v4/{quote(viewer_bundle.path.name, safe='')}/"
        f"{encoded_artifact_path}"
    )
    try:
        try:
            response = urllib.request.urlopen(artifact_url, timeout=5)
        except urllib.error.HTTPError as exc:
            assert exc.code == 500
            assert "manifest identity" in exc.read().decode("utf-8")
        else:
            response.close()
            raise AssertionError("installed live viewer served a tampered artifact as success")
    finally:
        viewer_server.shutdown()
        viewer_server.server_close()
        viewer_thread.join(timeout=5)
    shutil.rmtree(viewer_root)
    viewer_artifact_source.unlink()
    assert exported_body.read_bytes() == expected_viewer_body
    assert exported_artifact.read_bytes() == viewer_artifact_bytes

    # v0.11.18 child-window qualification from installed wheels. Both public child doors apply
    # one complete-workflow breaker, retries consume its shrinking published remainder, and
    # consumer soft targets remain descriptive payload data under one common hard ceiling.
    async def child_work(_context, payload):
        await asyncio.sleep(float(payload.get("sleep_s", 0)))
        return payload

    async def run_bounded_child_door(door):
        child_id = f"installed-{door}-child"
        child = (
            WorkflowBuilder(child_id)
            .step("child_work")
            .with_limits(RuntimeLimits(timeout_s=0.3))
            .build()
        )
        builder = WorkflowEngineBuilder().register_capability(
            "child_work", child_work, kind="deterministic"
        ).register_workflow(child)
        engine = builder.build()
        if door == "capability":
            engine.register_workflow_capability("run_child", child_id)
            parent = WorkflowBuilder(f"installed-{door}-parent").step("run_child").build()
        else:
            parent = (
                WorkflowBuilder(f"installed-{door}-parent")
                .subworkflow("run_child", workflow=child)
                .build()
            )
        engine.register_workflow(parent)
        result = await engine.run(parent.workflow_id, {"sleep_s": 3.0})
        assert result.status == "partial", (door, result.status, result.error)
        events = [event for event in result.trace if event.phase == "child:window"]
        assert events and events[-1].metadata["configured_timeout_s"] == 0.3
        assert events[-1].metadata["limiting_source"] == ["capability_limit"]

    await run_bounded_child_door("capability")
    await run_bounded_child_door("subworkflow")

    retry_calls = {"count": 0}

    async def retrying_child(_context, payload):
        retry_calls["count"] += 1
        await asyncio.sleep(0.15)
        raise RuntimeError("installed retry rejection")

    retry_child = (
        WorkflowBuilder("installed-retry-child")
        .step("retrying_child", retry=Retry(max_attempts=20))
        .with_limits(RuntimeLimits(timeout_s=0.6))
        .build()
    )
    retry_engine = (
        WorkflowEngineBuilder()
        .register_capability("retrying_child", retrying_child, kind="deterministic")
        .register_workflow(retry_child)
        .build()
    )
    retry_parent = (
        WorkflowBuilder("installed-retry-parent")
        .subworkflow("run_child", workflow=retry_child)
        .build()
    )
    retry_engine.register_workflow(retry_parent)
    retry_result = await retry_engine.run("installed-retry-parent", {})
    assert retry_result.status == "partial"
    assert 1 < retry_calls["count"] < 20

    soft_targets_seen = []
    usage_scenarios = []
    both_soft_targets = asyncio.Event()

    async def mixed_soft_work(_context, payload):
        soft_targets_seen.append(payload["soft_target_s"])
        if len(soft_targets_seen) == 2:
            both_soft_targets.set()
        await asyncio.wait_for(both_soft_targets.wait(), timeout=2)
        usage_scenarios.append(payload["scenario"])
        record_usage_event(
            WorkflowUsageEvent(
                node="mixed_soft_work",
                operation="chat",
                input_tokens=1,
                output_tokens=1,
                total_tokens=2,
                invocation_id=f"installed-{payload['scenario']}",
                metadata={"scenario": payload["scenario"]},
            )
        )
        return payload

    mixed_child = (
        WorkflowBuilder("installed-mixed-soft-child")
        .step("mixed_soft_work")
        .with_limits(RuntimeLimits(timeout_s=1.0))
        .build()
    )
    mixed_engine = (
        WorkflowEngineBuilder()
        .register_capability("mixed_soft_work", mixed_soft_work, kind="llm")
        .register_workflow(mixed_child)
        .build()
    )
    mixed_engine.register_workflow_capability("run_mixed_child", mixed_child.workflow_id)
    mixed_parent = (
        WorkflowBuilder("installed-mixed-soft-parent")
        .step("mixed_items")
        .fanout(
            "mixed_fanout",
            capability="run_mixed_child",
            items_key="mixed_items",
            max_parallel=2,
        )
        .build()
    )
    mixed_engine.register_capability(
        "mixed_items",
        lambda _context, _payload: [
            {"scenario": "quick", "soft_target_s": 0.1},
            {"scenario": "deep", "soft_target_s": 0.25},
        ],
        kind="deterministic",
    )
    mixed_engine.register_workflow(
        mixed_parent,
        profile=WorkflowProfile(workflow_type=mixed_parent.workflow_id),
    )
    mixed_result = await mixed_engine.run(mixed_parent.workflow_id, {})
    assert mixed_result.status == "completed"
    assert sorted(soft_targets_seen) == [0.1, 0.25]
    assert set(usage_scenarios) == {"quick", "deep"}
    mixed_usage = [event for event in mixed_result.usage.events if event.node == "mixed_soft_work"]
    assert len(mixed_usage) == 2
    assert {event.invocation_id for event in mixed_usage} == {
        "installed-quick", "installed-deep"
    }
    assert mixed_result.usage.total_tokens == 4

    cancel_root = root / "cancelled"
    artifact_path = root / "completed.txt"
    blocked = asyncio.Event()

    async def capture(_context, payload):
        artifact_path.write_text("completed", encoding="utf-8")
        return CapabilityResult(
            output=payload,
            artifacts=[
                WorkflowArtifact(
                    artifact_id="installed-artifact",
                    path=str(artifact_path),
                    source="installed-smoke",
                )
            ],
        )

    async def block(_context, payload):
        blocked.set()
        await asyncio.Event().wait()
        return payload

    cancel_builder = WorkflowEngineBuilder().with_observation(
        ObservationConfig(
            enabled=True,
            bundle_dir=str(cancel_root),
            artifacts="copy",
        )
    )
    cancel_builder.register_capability("capture", capture, kind="deterministic")
    cancel_builder.register_capability("block", block, kind="deterministic")
    cancel_builder.register_workflow(
        WorkflowBuilder("cancel").step("capture").step("block").build()
    )
    task = asyncio.create_task(
        cancel_builder.build().run(
            "cancel",
            {},
            goal=WorkflowGoal(
                workflow_type="cancel",
                objective="installed cancellation smoke",
                metadata={"run_id": "installed-cancel"},
            ),
        )
    )
    await asyncio.wait_for(blocked.wait(), timeout=5)
    task.cancel("installed-smoke")
    try:
        await task
    except asyncio.CancelledError as exc:
        assert exc.args == ("installed-smoke",)
    else:
        raise AssertionError("caller cancellation was swallowed")
    cancelled_group = FileEventSource(cancel_root).read_group("installed-cancel")
    meta = cancelled_group.segments[-1].data.meta
    assert meta.status == "cancelled" and meta.artifact_count == 1
    assert cancelled_group.status == "cancelled"

    fixed_now = datetime(2036, 1, 1, tzinfo=timezone.utc)
    clock = lambda: fixed_now

    # MageQA blocker 1: cancellation after coordinator commit but before receipt exposure.
    committed = asyncio.Event()
    seen = {}

    class CommitThenBlock(InMemoryWaitCoordinator):
        async def register(self, record, snapshot_json, definition_json):
            receipt = await super().register(record, snapshot_json, definition_json)
            seen["receipt"] = receipt
            committed.set()
            await asyncio.Event().wait()
            return receipt

    cancel_coordinator = CommitThenBlock(clock=clock)
    cancel_engine, cancel_calls = durable_engine(
        cancel_coordinator, clock, workflow_id="cancel-registration"
    )
    register_task = asyncio.create_task(
        cancel_engine.run("cancel-registration", {})
    )
    await asyncio.wait_for(committed.wait(), timeout=5)
    register_task.cancel("registration-cancel")
    try:
        await register_task
    except asyncio.CancelledError as exc:
        assert exc.args == ("registration-cancel",)
    else:
        raise AssertionError("registration cancellation was swallowed")
    cancelled_record = await cancel_coordinator.get(seen["receipt"].wait_id)
    assert cancelled_record.status == "cancelled"
    cancelled_claim = await cancel_coordinator.claim_event(
        cancelled_record.wait_id,
        WaitEvent(kind="signal", event_id="hidden-cancelled"),
        registration_id=seen["receipt"].registration_id,
        lease_until=fixed_now,
    )
    assert cancelled_claim.kind == "terminal"
    assert cancel_calls["finish"] == 0

    # MageQA blocker 2: registration commits but acknowledgement is lost.
    ack_seen = {}

    class AckLoss(InMemoryWaitCoordinator):
        async def register(self, record, snapshot_json, definition_json):
            receipt = await super().register(record, snapshot_json, definition_json)
            ack_seen["receipt"] = receipt
            raise RuntimeError("registration acknowledgement lost")

    ack_coordinator = AckLoss(clock=clock)
    ack_engine, ack_calls = durable_engine(
        ack_coordinator, clock, workflow_id="ack-loss"
    )
    ack_result = await ack_engine.run("ack-loss", {})
    assert ack_result.status == "failed" and ack_result.wait_handle is None
    ack_record = await ack_coordinator.get(ack_seen["receipt"].wait_id)
    assert ack_record.status == "cancelled"
    ack_claim = await ack_coordinator.claim_event(
        ack_record.wait_id,
        WaitEvent(kind="signal", event_id="hidden-ack-loss"),
        registration_id=ack_seen["receipt"].registration_id,
        lease_until=fixed_now,
    )
    assert ack_claim.kind == "terminal"
    assert ack_calls["finish"] == 0

    # Abrupt process death remains recoverable by an identical retry. The accepted
    # receipt is reused and duplicate event delivery never executes twice.
    class SimulatedProcessDeath(BaseException):
        pass

    class CrashAfterCommit(InMemoryWaitCoordinator):
        async def register(self, record, snapshot_json, definition_json):
            await super().register(record, snapshot_json, definition_json)
            raise SimulatedProcessDeath("worker disappeared before receipt exposure")

    crash_state = {}
    crash_first = CrashAfterCommit(clock=clock, shared_state=crash_state)
    crash_engine, _ = durable_engine(crash_first, clock, workflow_id="crash-retry")
    crash_goal = WorkflowGoal(
        workflow_type="crash-retry",
        objective="installed crash retry",
        metadata={"run_id": "installed-crash-retry"},
    )
    try:
        await crash_engine.run("crash-retry", {}, goal=crash_goal)
    except SimulatedProcessDeath:
        pass
    else:
        raise AssertionError("simulated process death did not escape")
    wait_id = next(iter(crash_state["records"]))
    stored_receipt = await crash_first.load_receipt(wait_id)
    crash_second = InMemoryWaitCoordinator(clock=clock, shared_state=crash_state)
    recovered_engine, recovered_calls = durable_engine(
        crash_second, clock, workflow_id="crash-retry"
    )
    recovered = await recovered_engine.run("crash-retry", {}, goal=crash_goal)
    assert recovered.wait_handle.registration_id == stored_receipt.registration_id
    crash_event = WaitEvent(
        kind="signal",
        event_id="crash-event",
        payload="approved",
    )
    crash_done = await recovered_engine.deliver_wait_event(recovered.wait_handle, crash_event)
    crash_duplicate = await recovered_engine.deliver_wait_event(
        recovered.wait_handle, crash_event
    )
    assert crash_done.kind == "executed"
    assert crash_duplicate.kind == "duplicate"
    assert recovered_calls["finish"] == 1
    # The gate's accepted value reaches finish, and the committed duplicate rebinds it.
    assert crash_done.run_result.read_output() == {"finished": True, "value": "approved"}
    assert crash_duplicate.run_result.read_output() == {"finished": True, "value": "approved"}

    # Timeout uses the same complete-handle door, and a resumed run may expose another
    # complete handle without losing the first claim's terminal truth.
    timeout_coordinator = InMemoryWaitCoordinator(clock=clock)
    timeout_engine, timeout_calls = durable_engine(
        timeout_coordinator, clock, workflow_id="timeout-delivery"
    )
    timed = await timeout_engine.run("timeout-delivery", {})
    timed_out = await timeout_engine.deliver_wait_event(
        timed.wait_handle,
        WaitEvent(kind="timeout", event_id="timeout-event"),
    )
    assert timed_out.kind == "executed" and timeout_calls["escalate"] == 1

    chain_coordinator = InMemoryWaitCoordinator(clock=clock)
    chain_engine, chain_calls = durable_engine(
        chain_coordinator, clock, workflow_id="chained-waits", two_gates=True
    )
    first_wait = await chain_engine.run("chained-waits", {})
    second_wait = await chain_engine.deliver_wait_event(
        first_wait.wait_handle,
        WaitEvent(kind="signal", event_id="first-gate", payload="approved"),
    )
    assert second_wait.run_result.status == "requires_user_input"
    assert second_wait.run_result.wait_handle is not None
    chain_done = await chain_engine.deliver_wait_event(
        second_wait.run_result.wait_handle,
        WaitEvent(kind="signal", event_id="second-gate", payload="approved"),
    )
    assert chain_done.run_result.status == "completed"
    assert chain_calls["finish"] == 1

    coordinator = InMemoryWaitCoordinator(
        clock=lambda: datetime.now(timezone.utc),
        shared_state={},
    )
    health = await coordinator.health()
    assert health.failed == 0 and health.integrity_errors == 0

asyncio.run(main())

# v0.11.16 wheel-transport proof: the Codex prompt transport must hold in the INSTALLED package,
# not just in the source tree. Executed here so the release smoke is the tracked, reproducible
# evidence that a large prompt travels on stdin and never in argv.
from ai_workflow_tools.cli_agents.assembly import CODEX_STDIN_MARKER, codex_prompt_transport
from ai_workflow_tools.cli_agents.flavors import codex_exec
from ai_workflow_tools.cli_agents.models import CliFlavor as _CliFlavor
import pathlib as _pathlib
import pydantic as _pydantic

assert "site-packages" in ai_workflow_engine.__file__, ai_workflow_engine.__file__
assert "site-packages" in ai_workflow_tools.__file__, ai_workflow_tools.__file__
assert "site-packages" in ai_workflow_viewer.__file__, ai_workflow_viewer.__file__
assert codex_exec.prompt_delivery == "stdin"
_argv, _stdin = codex_prompt_transport("X" * (256 * 1024))
assert _argv == [CODEX_STDIN_MARKER] and len(_stdin) == 256 * 1024
try:
    _CliFlavor(name="legacy", prompt_delivery="argv_last", result_source="result_file", base_argv=["codex"])
    raise AssertionError("argv_last must be rejected by the installed model")
except _pydantic.ValidationError:
    pass
print("codex stdin transport verified from", _pathlib.Path(ai_workflow_tools.__file__).parent)
'''
    subprocess.run(
        [
            str(venv_python),
            "-I",
            "-c",
            smoke_program,
            str(work_dir),
            json.dumps(expected_versions, sort_keys=True),
        ],
        check=True,
        cwd=str(work_dir),
        env=smoke_environment,
    )


def assemble_release_bundle(
    *,
    repo: Path,
    tag: str,
    bundle_dir: Path,
    uri_base: str,
    wheels: list[Path],
    build_evidence_path: Path,
    second_wheels: list[Path],
    second_build_evidence_path: Path,
    test_evidence_path: Path,
    smoke_evidence_path: Path,
    verifier_paths: list[Path],
) -> dict[str, Any]:
    """Stage one exact release directory, then verify it from the staged bytes."""

    bundle_dir.mkdir(parents=True, exist_ok=True)
    if any(bundle_dir.iterdir()):
        raise ReleaseError("release bundle directory must start empty")
    if {path.name for path in verifier_paths} != VERIFIER_FILENAMES:
        raise ReleaseError("release bundle requires the exact verifier source set")

    manifest = assemble_manifest(
        repo=repo,
        tag=tag,
        wheels=wheels,
        build_evidence_path=build_evidence_path,
        second_wheels=second_wheels,
        second_build_evidence_path=second_build_evidence_path,
        test_evidence_path=test_evidence_path,
        smoke_evidence_path=smoke_evidence_path,
        uri_base=uri_base,
        verifier_paths=verifier_paths,
    )
    evidence = [
        (build_evidence_path, load_evidence_record(build_evidence_path, "build", build=True)),
        (
            second_build_evidence_path,
            load_evidence_record(second_build_evidence_path, "build", build=True),
        ),
        (test_evidence_path, load_evidence_record(test_evidence_path, "test")),
        (smoke_evidence_path, load_evidence_record(smoke_evidence_path, "smoke")),
    ]
    sources = list(wheels) + list(verifier_paths)
    for record_path, record in evidence:
        sources.extend([record_path, record_path.parent / record["log_filename"]])
    names = [path.name for path in sources]
    if len(names) != len(set(names)):
        raise ReleaseError("release input filenames must be unique")
    for source in sources:
        copy_regular_file(source, bundle_dir / source.name)

    manifest_path = bundle_dir / "release-manifest.json"
    _atomic_json(manifest_path, manifest)
    expected = manifest_bundle_filenames(manifest)
    if {path.name for path in bundle_dir.iterdir()} != expected:
        raise ReleaseError("staged release files disagree with the manifest before checksums")
    write_sha256sums(
        [bundle_dir / filename for filename in sorted(expected)],
        bundle_dir / "SHA256SUMS",
    )
    return verify_bundle(bundle_dir, "release-manifest.json", "SHA256SUMS")


def _command_after_separator(tokens: list[str]) -> list[str]:
    return tokens[1:] if tokens and tokens[0] == "--" else tokens


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="release_artifacts")
    sub = parser.add_subparsers(dest="command", required=True)

    gate = sub.add_parser("run-gate")
    gate.add_argument("--name", choices=("test", "smoke"), required=True)
    gate.add_argument("--record", required=True)
    gate.add_argument("--log", required=True)
    gate.add_argument("--cwd", default=".")
    gate.add_argument("--timeout-s", type=float, required=True)
    gate.add_argument("argv", nargs=argparse.REMAINDER)

    build = sub.add_parser("run-build")
    build.add_argument("--repo", default=".")
    build_source = build.add_mutually_exclusive_group(required=True)
    build_source.add_argument("--tag")
    build_source.add_argument("--source-commit")
    build.add_argument("--wheel-dir", required=True)
    build.add_argument("--record", required=True)
    build.add_argument("--log", required=True)
    build.add_argument("--timeout-s", type=float, default=900)

    compare = sub.add_parser("compare-builds")
    compare.add_argument("--repo", default=".")
    compare_source = compare.add_mutually_exclusive_group(required=True)
    compare_source.add_argument("--tag")
    compare_source.add_argument("--source-commit")
    compare.add_argument("--first", required=True)
    compare.add_argument("--second", required=True)

    assemble = sub.add_parser("assemble")
    assemble.add_argument("--repo", default=".")
    assemble.add_argument("--tag", required=True)
    assemble.add_argument("--bundle-dir", required=True)
    assemble.add_argument("--uri-base", required=True)
    assemble.add_argument("--build-evidence", required=True)
    assemble.add_argument("--second-build-evidence", required=True)
    assemble.add_argument("--test-evidence", required=True)
    assemble.add_argument("--smoke-evidence", required=True)
    assemble.add_argument("--wheel", action="append", required=True)
    assemble.add_argument("--second-wheel", action="append", required=True)
    assemble.add_argument("--verifier", action="append")

    verify = sub.add_parser("verify-bundle")
    verify.add_argument("--dir", required=True)
    verify.add_argument("--manifest", default="release-manifest.json")
    verify.add_argument("--sums", default="SHA256SUMS")

    inspect = sub.add_parser("inspect-wheel")
    inspect.add_argument("wheel")

    smoke = sub.add_parser("smoke-installed")
    smoke.add_argument("--venv-dir", required=True)
    smoke.add_argument("--work-dir", required=True)
    smoke.add_argument("--wheel", action="append", required=True)
    return parser


def main(argv: list[str]) -> int:
    args = _build_parser().parse_args(argv)
    try:
        if args.command == "run-gate":
            execute_gate(
                name=args.name,
                command=_command_after_separator(args.argv),
                cwd=Path(args.cwd),
                record_path=Path(args.record),
                log_path=Path(args.log),
                timeout_s=args.timeout_s,
            )
            print(f"{args.name} evidence PASSED: {args.record}")
        elif args.command == "run-build":
            run_reproducible_build(
                repo=Path(args.repo),
                tag=args.tag,
                source_commit=args.source_commit,
                wheel_dir=Path(args.wheel_dir),
                record_path=Path(args.record),
                log_path=Path(args.log),
                timeout_s=args.timeout_s,
            )
            print(f"build evidence PASSED: {args.record}")
        elif args.command == "compare-builds":
            result = compare_builds(
                repo=Path(args.repo),
                tag=args.tag,
                source_commit=args.source_commit,
                first=Path(args.first),
                second=Path(args.second),
            )
            print(json.dumps(result, sort_keys=True, indent=2))
        elif args.command == "assemble":
            verifier_paths = (
                [Path(item) for item in args.verifier]
                if args.verifier
                else [_SCRIPT_DIR / name for name in sorted(VERIFIER_FILENAMES)]
            )
            manifest = assemble_release_bundle(
                repo=Path(args.repo),
                tag=args.tag,
                bundle_dir=Path(args.bundle_dir),
                uri_base=args.uri_base,
                wheels=[Path(item) for item in args.wheel],
                build_evidence_path=Path(args.build_evidence),
                second_wheels=[Path(item) for item in args.second_wheel],
                second_build_evidence_path=Path(args.second_build_evidence),
                test_evidence_path=Path(args.test_evidence),
                smoke_evidence_path=Path(args.smoke_evidence),
                verifier_paths=verifier_paths,
            )
            print(
                f"release bundle PASSED: {args.bundle_dir} "
                f"({manifest['tag']} {manifest['source_commit']})"
            )
        elif args.command == "verify-bundle":
            manifest = verify_bundle(Path(args.dir), args.manifest, args.sums)
            print(
                f"release bundle verification PASSED: "
                f"{manifest['tag']} {manifest['source_commit']}"
            )
        elif args.command == "inspect-wheel":
            print(json.dumps(inspect_wheel(Path(args.wheel)), sort_keys=True, indent=2))
        else:
            run_installed_smoke(
                wheels=[Path(item) for item in args.wheel],
                venv_dir=Path(args.venv_dir),
                work_dir=Path(args.work_dir),
            )
            print("installed-wheel smoke PASSED")
        return 0
    except ReleaseError as exc:
        print(f"release contract FAILED: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
