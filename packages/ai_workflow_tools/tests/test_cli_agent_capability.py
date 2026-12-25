from __future__ import annotations

import asyncio
import hashlib
import json
import os
import sys
import time
from pathlib import Path

import pytest
from ai_workflow_engine import (
    ObservationConfig,
    ObservationReader,
    WorkflowBuilder,
    WorkflowEngineBuilder,
    WorkflowGoal,
    WorkflowProfile,
)
from ai_workflow_engine.engine.capabilities import CapabilityRegistry, CapabilityRuntime, InMemoryTraceSink
from ai_workflow_engine.execution_window import (
    ExecutionWindowInputs,
    TaskExecutionRequest,
    resolve_execution_window,
)
from ai_workflow_engine.models import (
    CapabilityResult,
    EvidenceRef,
    SafetyPolicy,
    WorkflowUsageSummary,
)
from ai_workflow_engine.budget import WorkflowBudget, WorkflowUsageContext, workflow_usage_scope
from ai_workflow_tools.cli_agents import (
    CliAgentCapability,
    CliAgentRequest,
    McpServerConfig,
    claude_p,
    codex_exec,
)

pytestmark = pytest.mark.unit


def _fake_flavor(flavor, fake_cli_path: Path):
    return flavor.model_copy(update={"base_argv": [sys.executable, str(fake_cli_path)]})


def _configure_fake_cli(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    workspace: Path,
    *,
    mode: str,
    result: str = '{"ok": true}',
    sleep_s: str = "5",
) -> Path:
    record_path = tmp_path / f"record-{mode}.json"
    monkeypatch.setenv("FAKE_CLI_MODE", mode)
    monkeypatch.setenv("FAKE_CLI_RESULT", result)
    monkeypatch.setenv("FAKE_CLI_RECORD", str(record_path))
    monkeypatch.setenv("FAKE_CLI_WORKSPACE", str(workspace))
    monkeypatch.setenv("FAKE_CLI_SLEEP_S", sleep_s)
    return record_path


class _ObservationCaptureSpy:
    def __init__(self) -> None:
        self.records: list[dict] = []

    def record(self, **record) -> None:
        self.records.append(record)


async def test_claude_flavor_happy_path_maps_envelope_usage_and_subscription_cost(
    capability_context,
    fake_cli_path,
    monkeypatch,
    tmp_path,
):
    workspace = tmp_path / "workspace"
    record_path = _configure_fake_cli(monkeypatch, tmp_path, workspace, mode="envelope")
    cap = CliAgentCapability(_fake_flavor(claude_p, fake_cli_path), name="browser_agent")
    request = CliAgentRequest(
        prompt="Open the dashboard",
        workspace_dir=str(workspace),
        mcp_servers=[McpServerConfig(name="browser", command="npx", args=["@playwright/mcp"])],
        allowed_tools=["mcp__browser__click"],
        timeout_s=30,
    )
    summary = WorkflowUsageSummary()
    usage_context = WorkflowUsageContext(
        capability_context.run_context,
        summary,
        WorkflowBudget(max_estimated_usd=0.01),
    )

    with workflow_usage_scope(usage_context):
        cap_result = await cap(capability_context, request)

    result = cap_result.output
    assert cap_result.status == "accepted"
    assert result.status == "completed"
    assert result.text == '{"ok": true}'
    assert result.parsed == {"ok": True}
    assert result.input_tokens == 11
    assert result.output_tokens == 7
    assert result.cache_read_tokens == 3
    assert result.cache_creation_tokens == 5
    assert result.num_turns == 2
    assert result.duration_ms == 50
    assert result.notional_cost_usd == 0.123

    record = json.loads(record_path.read_text(encoding="utf-8"))
    assert record["stdin"] == "Open the dashboard"
    assert record["argv"] == [
        str(fake_cli_path),
        "--mcp-config",
        record["argv"][2],
        "--strict-mcp-config",
        "--allowedTools",
        "mcp__browser__click",
        "--output-format",
        "json",
    ]
    assert summary.metered_usd is None
    assert summary.notional_usd == 0.123
    usage = summary.events[0]
    assert usage.provider == "claude_p"
    assert usage.operation == "tool"
    assert usage.cost_class == "subscription_notional"
    assert usage.notional_usd == 0.123


async def test_claude_metered_mode_books_provider_total_only_as_metered_cost(
    capability_context,
    fake_cli_path,
    monkeypatch,
    tmp_path,
):
    workspace = tmp_path / "workspace-metered"
    _configure_fake_cli(monkeypatch, tmp_path, workspace, mode="envelope")
    cap = CliAgentCapability(_fake_flavor(claude_p, fake_cli_path), name="metered_agent")
    request = CliAgentRequest(
        prompt="Inspect",
        workspace_dir=str(workspace),
        timeout_s=30,
        subscription_mode=False,
    )
    summary = WorkflowUsageSummary()

    with workflow_usage_scope(
        WorkflowUsageContext(capability_context.run_context, summary, WorkflowBudget())
    ):
        cap_result = await cap(capability_context, request)

    assert cap_result.status == "accepted"
    assert summary.metered_usd == pytest.approx(0.123)
    assert summary.notional_usd is None
    usage = summary.events[0]
    assert usage.cost_class == "metered"
    assert usage.estimated_usd == pytest.approx(0.123)
    assert usage.notional_usd is None
    assert usage.provider_reported_notional_usd is None
    assert usage.notional_pricing is None


async def test_claude_zero_exit_error_envelope_fails_capability_and_records_burn(
    capability_context,
    fake_cli_path,
    monkeypatch,
    tmp_path,
):
    workspace = tmp_path / "workspace-error-envelope"
    _configure_fake_cli(monkeypatch, tmp_path, workspace, mode="envelope")
    monkeypatch.setenv(
        "FAKE_CLI_STDOUT_OVERRIDE",
        json.dumps(
            {
                "type": "result",
                "subtype": "error_during_execution",
                "is_error": True,
                "result": "",
                "total_cost_usd": 0.044,
                "usage": {"input_tokens": 15, "output_tokens": 4},
            }
        ),
    )
    monkeypatch.setenv("FAKE_CLI_EXIT_CODE", "0")
    cap = CliAgentCapability(_fake_flavor(claude_p, fake_cli_path), name="agent")
    summary = WorkflowUsageSummary()

    with workflow_usage_scope(
        WorkflowUsageContext(
            capability_context.run_context,
            summary,
            WorkflowBudget(),
        )
    ):
        result = await cap(
            capability_context,
            CliAgentRequest(
                prompt="Inspect",
                workspace_dir=str(workspace),
                timeout_s=30,
            ),
        )

    assert result.status == "failed"
    assert result.output.status == "error"
    assert "error_during_execution" in (result.error or "")
    assert summary.events[0].success is False
    assert summary.events[0].notional_usd == pytest.approx(0.044)


async def test_mcp_startup_failure_is_a_loud_diagnosable_episode(
    capability_context,
    fake_cli_path,
    monkeypatch,
    tmp_path,
):
    """V1 (MageQA §2): a broken MCP config must yield a diagnosable FAILED episode —
    never an empty success. claude_p runs with --strict-mcp-config (assembly-tested),
    so a server that cannot start makes the worker exit nonzero with the diagnostic
    on stderr; the capability must surface that, not swallow it."""

    workspace = tmp_path / "workspace"
    _configure_fake_cli(monkeypatch, tmp_path, workspace, mode="mcp_startup_failure")
    cap = CliAgentCapability(_fake_flavor(claude_p, fake_cli_path), name="browser_agent")
    request = CliAgentRequest(
        prompt="Open the dashboard",
        workspace_dir=str(workspace),
        mcp_servers=[McpServerConfig(name="browser", command="definitely-not-installed")],
        timeout_s=30,
    )
    summary = WorkflowUsageSummary()
    usage_context = WorkflowUsageContext(
        capability_context.run_context,
        summary,
        WorkflowBudget(max_estimated_usd=0.01),
    )

    with workflow_usage_scope(usage_context):
        cap_result = await cap(capability_context, request)

    assert cap_result.status == "failed"
    assert cap_result.error, "MCP startup failure produced no error message"
    result = cap_result.output
    assert result.status == "error"
    assert result.returncode == 1
    assert "MCP server 'browser' failed to start" in result.stderr_tail
    # the failed run is still a recorded episode (visible in usage/observability),
    # not a silently missing one
    assert summary.events, "failed MCP startup left no usage episode"


async def test_codex_flavor_reads_result_file_and_records_final_structured_usage(
    capability_context,
    fake_cli_path,
    monkeypatch,
    tmp_path,
):
    workspace = tmp_path / "workspace"
    record_path = _configure_fake_cli(
        monkeypatch,
        tmp_path,
        workspace,
        mode="result_file",
        result='Done: {"ok": true}',
    )
    cap = CliAgentCapability(_fake_flavor(codex_exec, fake_cli_path), name="codex_agent")
    request = CliAgentRequest(
        prompt="Inspect", workspace_dir=str(workspace), model="gpt-5.4-codex", timeout_s=30
    )
    summary = WorkflowUsageSummary()

    with workflow_usage_scope(WorkflowUsageContext(capability_context.run_context, summary, WorkflowBudget())):
        cap_result = await cap(capability_context, request)

    result = cap_result.output
    assert cap_result.status == "accepted"
    assert result.status == "completed"
    assert result.text == 'Done: {"ok": true}'
    assert result.parsed == {"ok": True}
    assert result.input_tokens == 120
    assert result.output_tokens == 30
    assert result.cache_read_tokens == 20
    assert result.notional_cost_usd == pytest.approx(0.000705)
    assert summary.notional_usd == pytest.approx(0.000705)
    usage = summary.events[0]
    assert usage.input_tokens == 120
    assert usage.output_tokens == 30
    assert usage.invocation_id == result.invocation_id
    assert usage.elapsed_ms == result.elapsed_ms
    assert usage.input_token_details["cache_read"] == 20
    assert usage.output_token_details["reasoning"] == 10
    assert usage.estimated_usd is None
    assert usage.notional_usd == pytest.approx(0.000705)

    record = json.loads(record_path.read_text(encoding="utf-8"))
    # v0.11.16: the prompt travels as stdin bytes; argv carries only the stdin marker.
    assert record["stdin"] == "Inspect"
    assert record["argv"][-1] == "-"
    assert "Inspect" not in record["argv"]
    assert "--output-last-message" in record["argv"]
    assert record["argv"].count("--json") == 1


async def test_codex_image_agent_persists_one_linked_provider_invocation_graph(
    fake_cli_path,
    monkeypatch,
    tmp_path,
):
    # ai_workflow_viewer is NOT a dependency of ai_workflow_tools (neither required nor optional),
    # so this cross-package observation assertion imports it locally and skips when absent. A
    # module-level import made the entire tools suite uncollectable in a standalone tools venv.
    FileEventSource = pytest.importorskip("ai_workflow_viewer").FileEventSource
    build_observation_graph = pytest.importorskip("ai_workflow_viewer").build_observation_graph
    observation_graph_to_html = pytest.importorskip(
        "ai_workflow_viewer"
    ).observation_graph_to_html

    from ai_workflow_tools.toolsets import BASH_SIDE_EFFECTS

    workspace = tmp_path / "workspace-linked"
    bundle_root = tmp_path / "bundles"
    _configure_fake_cli(
        monkeypatch,
        tmp_path,
        workspace,
        mode="result_file",
        result='Inspected image: {"label": "banner"}',
    )
    image_ref = EvidenceRef(
        role="image",
        uri="file:///fixture/banner.png",
        media_type="image/png",
    )
    cap = CliAgentCapability(
        _fake_flavor(codex_exec, fake_cli_path),
        name="codex_agent",
        asset_loader=lambda ref: b"\x89PNG\r\n\x1a\nfixture" if ref == image_ref else b"",
    )
    builder = WorkflowEngineBuilder().with_observation(
        ObservationConfig(
            enabled=True,
            bundle_dir=str(bundle_root),
            capture="full",
        )
    )
    builder.register_capability_spec(cap.spec, cap)
    builder.register_workflow(
        WorkflowBuilder("codex_linked").step("codex_agent").build(),
        profile=WorkflowProfile(
            workflow_type="codex_linked",
            safety=SafetyPolicy(allowed_side_effects=list(BASH_SIDE_EFFECTS)),
        ),
    )
    engine = builder.build()

    result = await engine.run(
        "codex_linked",
        CliAgentRequest(
            prompt="Inspect the staged banner image.",
            workspace_dir=str(workspace),
            input_assets=[image_ref],
            model="gpt-5.4-codex",
            timeout_s=30,
        ),
        goal=WorkflowGoal(
            workflow_type="codex_linked",
            objective="Prove provider evidence linkage.",
            metadata={"run_id": "codex-linked-run"},
        ),
    )

    assert result.status == "completed"
    run = FileEventSource(result.observation_bundle_path).read()
    assert len(run.usage_events) == 1
    usage = run.usage_events[0]
    assert usage.invocation_id
    assert usage.elapsed_ms is not None and usage.elapsed_ms >= 0
    linked_traces = [
        trace for trace in run.trace_events
        if trace.invocation_id == usage.invocation_id
    ]
    assert {trace.phase for trace in linked_traces} >= {
        "provider:request",
        "provider:response",
        "tool:result",
    }
    linked_details = [
        detail for detail in run.details
        if detail.invocation_id == usage.invocation_id
    ]
    assert linked_details
    assert all(trace.detail_capture == "captured" for trace in linked_traces)
    assert all(detail.invocation_id == usage.invocation_id for detail in linked_details)
    detail_json = json.dumps(
        [detail.model_dump(by_alias=True) for detail in linked_details],
        default=str,
    )
    assert "input_fingerprints" in detail_json
    assert "process_result" in detail_json

    graph = build_observation_graph(
        run.definition,
        run.trace_events,
        run.usage_events,
        run.details,
        run_id=run.run_id,
    )
    page = observation_graph_to_html(
        run.definition,
        graph,
        usage_events=run.usage_events,
    )
    assert str(usage.invocation_id) in page
    assert f"{usage.elapsed_ms} ms" in page

    persisted = ObservationReader(result.observation_bundle_path)
    usage_path = Path(result.observation_bundle_path) / persisted.meta.usage_path
    row = json.loads(usage_path.read_text(encoding="utf-8"))
    row.pop("invocation_id")
    usage_path.write_text(json.dumps(row) + "\n", encoding="utf-8")
    with pytest.raises(ValueError, match=r"usage\.jsonl failed SHA-256 validation"):
        FileEventSource(result.observation_bundle_path).read()

    meta_path = Path(result.observation_bundle_path) / "meta.json"
    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    meta["usage_sha256"] = hashlib.sha256(usage_path.read_bytes()).hexdigest()
    meta_path.write_text(json.dumps(meta) + "\n", encoding="utf-8")
    with pytest.raises(ValueError, match="exactly one usage event"):
        FileEventSource(result.observation_bundle_path).read()


@pytest.mark.parametrize(
    ("mode", "expected_status"),
    [("usage_then_fail", "failed"), ("usage_then_sleep", "partial")],
)
async def test_codex_failure_and_timeout_keep_latest_structured_usage(
    capability_context,
    fake_cli_path,
    monkeypatch,
    tmp_path,
    mode,
    expected_status,
):
    workspace = tmp_path / f"workspace-{mode}"
    _configure_fake_cli(
        monkeypatch,
        tmp_path,
        workspace,
        mode=mode,
        sleep_s="30",
    )
    cap = CliAgentCapability(_fake_flavor(codex_exec, fake_cli_path), name="codex_agent")
    request = CliAgentRequest(
        prompt="Inspect",
        workspace_dir=str(workspace),
        model="gpt-5.4-codex",
        timeout_s=0.5 if mode == "usage_then_sleep" else 30,
    )
    summary = WorkflowUsageSummary()

    with workflow_usage_scope(
        WorkflowUsageContext(
            capability_context.run_context,
            summary,
            WorkflowBudget(),
        )
    ):
        cap_result = await cap(capability_context, request)

    assert cap_result.status == expected_status
    assert len(summary.events) == 1
    usage = summary.events[0]
    assert usage.success is False
    assert usage.input_tokens == 120
    assert usage.output_tokens == 30
    assert usage.notional_usd == pytest.approx(0.000705)
    assert usage.notional_pricing is not None
    assert usage.notional_pricing.source == "configured_public_rate"


async def test_codex_agent_nonzero_exit_exposes_same_stdout_failure_diagnostic(
    capability_context,
    fake_cli_path,
    monkeypatch,
    tmp_path,
):
    workspace = tmp_path / "workspace-codex-provider-failure"
    _configure_fake_cli(
        monkeypatch,
        tmp_path,
        workspace,
        mode="codex_failure",
    )
    monkeypatch.setenv(
        "FAKE_CLI_STDOUT_OVERRIDE",
        json.dumps(
            {
                "type": "error",
                "message": 'Reconnecting... TOP SECRET {"prompt":"private body"}',
                "prompt": "must-not-survive",
            }
        ),
    )
    cap = CliAgentCapability(
        _fake_flavor(codex_exec, fake_cli_path),
        name="codex_agent",
    )
    summary = WorkflowUsageSummary()

    with workflow_usage_scope(
        WorkflowUsageContext(
            capability_context.run_context,
            summary,
            WorkflowBudget(),
        )
    ):
        cap_result = await cap(
            capability_context,
            CliAgentRequest(
                prompt="Inspect",
                workspace_dir=str(workspace),
                model="gpt-5.4-codex",
                timeout_s=30,
                invocation_id="inv-codex-agent-stdout-failure",
            ),
        )

    assert cap_result.status == "failed"
    assert cap_result.error == (
        "external process exited 1: "
        "codex error [connectivity]: Codex connection failed"
    )
    result = cap_result.output
    assert result.status == "error"
    assert result.text == '{"ok": true}'
    assert result.returncode == 1
    assert result.stderr_tail == ""
    assert result.invocation_id == "inv-codex-agent-stdout-failure"
    assert result.input_tokens == 0
    assert result.output_tokens == 0
    assert result.normalized_usage is None
    assert result.usage_error == "usage_event_missing"
    assert cap_result.metadata["process_execution_bound"]["work_timeout_s"] == 30
    assert cap_result.metadata["provider_error_diagnostic"] == {
        "provider": "codex",
        "subtype": "error",
        "category": "connectivity",
        "message": "Codex connection failed",
    }
    assert len(summary.events) == 1
    usage = summary.events[0]
    assert usage.success is False
    assert usage.input_tokens == 0
    assert usage.output_tokens == 0
    assert usage.notional_usd is None
    assert usage.error == cap_result.error
    assert "must-not-survive" not in (cap_result.error or "")
    assert "TOP SECRET" not in (cap_result.error or "")
    assert "TOP SECRET" not in (usage.error or "")
    assert "private body" not in json.dumps(cap_result.metadata, sort_keys=True)


async def test_codex_agent_reconnect_notices_then_completion_succeeds(
    capability_context,
    fake_cli_path,
    monkeypatch,
    tmp_path,
):
    workspace = tmp_path / "workspace-codex-reconnect-success"
    _configure_fake_cli(
        monkeypatch,
        tmp_path,
        workspace,
        mode="codex_failure",
        result="recovered answer",
    )
    completed = {
        "type": "turn.completed",
        "usage": {
            "input_tokens": 12,
            "cached_input_tokens": 2,
            "output_tokens": 3,
            "reasoning_output_tokens": 1,
            "total_tokens": 15,
        },
    }
    monkeypatch.setenv(
        "FAKE_CLI_STDOUT_OVERRIDE",
        "\n".join(
            [
                json.dumps({"type": "error", "message": "Reconnecting... 1/5"}),
                json.dumps({"type": "error", "message": "Reconnecting... 2/5"}),
                json.dumps(completed),
            ]
        ),
    )
    monkeypatch.setenv("FAKE_CLI_EXIT_CODE", "0")
    cap = CliAgentCapability(
        _fake_flavor(codex_exec, fake_cli_path), name="codex_agent"
    )
    summary = WorkflowUsageSummary()

    with workflow_usage_scope(
        WorkflowUsageContext(
            capability_context.run_context,
            summary,
            WorkflowBudget(),
        )
    ):
        cap_result = await cap(
            capability_context,
            CliAgentRequest(
                prompt="Inspect",
                workspace_dir=str(workspace),
                model="gpt-5.4-codex",
                timeout_s=30,
            ),
        )

    assert cap_result.status == "accepted"
    assert cap_result.error is None
    assert cap_result.output.status == "completed"
    assert cap_result.output.text == "recovered answer"
    assert cap_result.output.input_tokens == 12
    assert cap_result.metadata.get("provider_error_diagnostic") is None
    assert len(summary.events) == 1
    assert summary.events[0].success is True


async def test_codex_terminal_provider_failure_is_not_a_process_failure_and_keeps_result(
    capability_context,
    fake_cli_path,
    monkeypatch,
    tmp_path,
):
    from ai_workflow_tools.cli_agents.usage import ParsedCliOutput

    workspace = tmp_path / "workspace-codex-terminal-provider-failure"
    _configure_fake_cli(
        monkeypatch,
        tmp_path,
        workspace,
        mode="codex_failure",
        result='{"ok": true}',
    )
    completed = {
        "type": "turn.completed",
        "usage": {
            "input_tokens": 12,
            "cached_input_tokens": 2,
            "output_tokens": 3,
            "reasoning_output_tokens": 1,
            "total_tokens": 15,
        },
    }
    monkeypatch.setenv(
        "FAKE_CLI_STDOUT_OVERRIDE",
        "\n".join(
            [
                json.dumps(completed),
                json.dumps(
                    {
                        "type": "turn.failed",
                        "error": {"message": "model access denied"},
                    }
                ),
            ]
        ),
    )
    monkeypatch.setenv("FAKE_CLI_EXIT_CODE", "0")
    observed_process_failed: list[bool] = []
    original = ParsedCliOutput.failure_diagnostic

    def observe_process_semantics(self, *, process_failed):
        observed_process_failed.append(process_failed)
        return original(self, process_failed=process_failed)

    monkeypatch.setattr(ParsedCliOutput, "failure_diagnostic", observe_process_semantics)
    cap = CliAgentCapability(
        _fake_flavor(codex_exec, fake_cli_path), name="codex_agent"
    )

    cap_result = await cap(
        capability_context,
        CliAgentRequest(
            prompt="Inspect",
            workspace_dir=str(workspace),
            model="gpt-5.4-codex",
            timeout_s=30,
            expect_json_result=True,
        ),
    )

    assert cap_result.status == "failed"
    assert cap_result.output.status == "error"
    assert cap_result.output.returncode == 0
    assert cap_result.output.text == '{"ok": true}'
    assert cap_result.output.parsed == {"ok": True}
    assert cap_result.output.input_tokens == 12
    assert cap_result.metadata["provider_error_diagnostic"]["subtype"] == "turn.failed"
    assert observed_process_failed == [False]


async def test_codex_failure_observation_keeps_raw_process_evidence_separate(
    fake_cli_path,
    monkeypatch,
    tmp_path,
):
    from ai_workflow_tools.toolsets import BASH_SIDE_EFFECTS

    workspace = tmp_path / "workspace-codex-failure-observation"
    bundle_root = tmp_path / "bundles-codex-failure"
    _configure_fake_cli(
        monkeypatch,
        tmp_path,
        workspace,
        mode="codex_failure",
    )
    monkeypatch.setenv(
        "FAKE_CLI_STDOUT_OVERRIDE",
        json.dumps(
            {
                "type": "turn.failed",
                "error": {"message": "model access denied"},
                "prompt": "RAW-FAILURE-PROMPT-SENTINEL",
                "credentials": {"token": "RAW-FAILURE-CREDENTIAL-SENTINEL"},
                "arbitrary": {"payload": "RAW-FAILURE-PAYLOAD-SENTINEL"},
            }
        ),
    )
    cap = CliAgentCapability(
        _fake_flavor(codex_exec, fake_cli_path),
        name="codex_agent",
    )
    builder = WorkflowEngineBuilder().with_observation(
        ObservationConfig(
            enabled=True,
            bundle_dir=str(bundle_root),
            capture="full",
        )
    )
    builder.register_capability_spec(cap.spec, cap)
    builder.register_workflow(
        WorkflowBuilder("codex_failure_observation").step("codex_agent").build(),
        profile=WorkflowProfile(
            workflow_type="codex_failure_observation",
            safety=SafetyPolicy(allowed_side_effects=list(BASH_SIDE_EFFECTS)),
        ),
    )

    run_result = await builder.build().run(
        "codex_failure_observation",
        CliAgentRequest(
            prompt="Inspect",
            workspace_dir=str(workspace),
            model="gpt-5.4-codex",
            timeout_s=30,
            invocation_id="inv-codex-failure-observation",
        ),
        goal=WorkflowGoal(
            workflow_type="codex_failure_observation",
            objective="Prove bounded provider failure persistence.",
        ),
    )

    assert run_result.status == "failed"
    assert run_result.observation_bundle_path
    reader = ObservationReader(run_result.observation_bundle_path)
    tool_results = [
        reader.parse_json(detail, max_bytes=64 * 1024)
        for detail in reader.iter_detail_envelopes()
        if detail.kind == "tool_result"
    ]
    persisted = json.dumps(tool_results, sort_keys=True)
    assert "codex turn.failed [model_access]: Codex model access denied" in persisted
    assert '"provider_error_diagnostic": {' in persisted
    assert '"category": "model_access"' in persisted
    assert '"stdout": "{\\"type\\": \\"turn.failed\\"' in persisted
    assert '"result": "{\\"ok\\": true}"' in persisted
    assert '"text": "{\\"ok\\": true}"' in persisted
    assert persisted.count("RAW-FAILURE-PROMPT-SENTINEL") == 1
    assert persisted.count("RAW-FAILURE-CREDENTIAL-SENTINEL") == 1
    assert persisted.count("RAW-FAILURE-PAYLOAD-SENTINEL") == 1


async def test_codex_cancellation_records_latest_usage_once_and_reaps_process(
    capability_context,
    fake_cli_path,
    monkeypatch,
    tmp_path,
):
    workspace = tmp_path / "workspace-cancel"
    ready = tmp_path / "codex-ready.pid"
    _configure_fake_cli(
        monkeypatch,
        tmp_path,
        workspace,
        mode="usage_then_sleep",
        sleep_s="30",
    )
    monkeypatch.setenv("FAKE_CLI_READY_FILE", str(ready))
    cap = CliAgentCapability(_fake_flavor(codex_exec, fake_cli_path), name="codex_agent")
    request = CliAgentRequest(
        prompt="Inspect",
        workspace_dir=str(workspace),
        model="gpt-5.4-codex",
        timeout_s=30,
    )
    summary = WorkflowUsageSummary()

    with workflow_usage_scope(
        WorkflowUsageContext(
            capability_context.run_context,
            summary,
            WorkflowBudget(),
        )
    ):
        task = asyncio.create_task(cap(capability_context, request))
        for _ in range(200):
            if ready.exists():
                break
            await asyncio.sleep(0.01)
        assert ready.exists(), "fake Codex process never reached the cancellation barrier"
        pid = int(ready.read_text(encoding="utf-8"))
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    assert len(summary.events) == 1
    usage = summary.events[0]
    assert usage.node == "codex_agent"
    assert usage.success is False
    assert usage.input_tokens == 120
    assert usage.notional_usd == pytest.approx(0.000705)
    assert usage.invocation_id
    assert usage.elapsed_ms is not None and usage.elapsed_ms >= 0
    with pytest.raises(ProcessLookupError):
        os.kill(pid, 0)


async def test_timeout_returns_partial_and_salvages_png(
    capability_context,
    fake_cli_path,
    monkeypatch,
    tmp_path,
):
    workspace = tmp_path / "workspace"
    _configure_fake_cli(monkeypatch, tmp_path, workspace, mode="sleep", sleep_s="5")
    cap = CliAgentCapability(_fake_flavor(claude_p, fake_cli_path), name="browser_agent")
    # 0.5s (not 0.1s): the fake needs python-startup + stdin + PNG-write headroom under
    # parallel-suite CPU load; 0.1s flaked while still being a real timeout test.
    request = CliAgentRequest(prompt="Capture", workspace_dir=str(workspace), timeout_s=0.5)

    cap_result = await cap(capability_context, request)

    result = cap_result.output
    assert cap_result.status == "partial"
    assert result.status == "truncated"
    assert result.new_artifact_count == 1
    assert [artifact.role for artifact in result.artifacts] == ["screenshot"]
    assert cap_result.artifacts[0].kind == "media"


async def test_codex_timeout_keeps_raw_partial_process_evidence(
    capability_context,
    fake_cli_path,
    monkeypatch,
    tmp_path,
):
    workspace = tmp_path / "workspace-codex-partial-evidence"
    _configure_fake_cli(
        monkeypatch,
        tmp_path,
        workspace,
        mode="usage_then_sleep",
        result="partial result evidence",
        sleep_s="30",
    )
    capture = _ObservationCaptureSpy()
    monkeypatch.setattr(
        "ai_workflow_tools.cli_agents.capability.current_observation_capture",
        lambda: capture,
    )
    cap = CliAgentCapability(
        _fake_flavor(codex_exec, fake_cli_path), name="codex_agent"
    )

    cap_result = await cap(
        capability_context,
        CliAgentRequest(
            prompt="Inspect",
            workspace_dir=str(workspace),
            model="gpt-5.4-codex",
            timeout_s=0.5,
        ),
    )

    response = next(
        record for record in capture.records if record["phase"] == "provider:response"
    )
    process_result = response["payload"]["process_result"]
    assert cap_result.status == "partial"
    assert '"type": "turn.completed"' in process_result["stdout"]
    assert process_result["result"] == "partial result evidence"
    assert process_result["stderr"] == ""
    assert process_result["returncode"] == -15


async def test_lenient_json_parses_chatter_and_preserves_garbage(
    capability_context,
    fake_cli_path,
    monkeypatch,
    tmp_path,
):
    workspace = tmp_path / "workspace"
    cap = CliAgentCapability(_fake_flavor(claude_p, fake_cli_path), name="browser_agent")
    request = CliAgentRequest(prompt="Inspect", workspace_dir=str(workspace), timeout_s=30)
    _configure_fake_cli(
        monkeypatch,
        tmp_path,
        workspace,
        mode="envelope",
        result='Here:\n```json\n{"value": 42}\n```',
    )

    parsed_result = await cap(capability_context, request)

    assert parsed_result.output.parsed == {"value": 42}

    _configure_fake_cli(monkeypatch, tmp_path, workspace, mode="garbage")
    garbage_result = await cap(capability_context, request)

    assert garbage_result.output.text == "not json at all\n"
    assert garbage_result.output.parsed is None


async def test_side_effect_denial_happens_before_process_spawn(
    capability_context,
    fake_cli_path,
    monkeypatch,
    tmp_path,
):
    workspace = tmp_path / "workspace"
    record_path = _configure_fake_cli(monkeypatch, tmp_path, workspace, mode="envelope")
    cap = CliAgentCapability(
        _fake_flavor(claude_p, fake_cli_path),
        name="browser_agent",
        side_effects=["browser_drive"],
    )
    registry = CapabilityRegistry()
    registry.register(cap.spec, cap)
    runtime = CapabilityRuntime(registry)

    result = await runtime.invoke(
        "browser_agent",
        CliAgentRequest(prompt="Drive browser", workspace_dir=str(workspace)),
        capability_context,
    )

    assert result.status == "rejected"
    assert "browser_drive" in result.error
    assert not record_path.exists()


async def test_workspace_snapshot_excludes_pre_existing_artifacts_from_new_count(
    capability_context,
    fake_cli_path,
    monkeypatch,
    tmp_path,
):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "screenshot.png").write_bytes(b"old")
    _configure_fake_cli(monkeypatch, tmp_path, workspace, mode="artifacts")
    cap = CliAgentCapability(_fake_flavor(claude_p, fake_cli_path), name="browser_agent")

    cap_result = await cap(
        capability_context,
        CliAgentRequest(prompt="Collect", workspace_dir=str(workspace), timeout_s=30),
    )

    result = cap_result.output
    assert result.new_artifact_count == 2
    assert sorted(artifact.role for artifact in result.artifacts) == ["page_record", "screenshot", "session"]
    screenshot = next(artifact for artifact in cap_result.artifacts if artifact.metadata["role"] == "screenshot")
    assert screenshot.metadata["new"] is False


async def test_input_assets_are_staged_with_fingerprint_trace_and_not_counted_as_new(
    capability_context,
    fake_cli_path,
    monkeypatch,
    tmp_path,
):
    workspace = tmp_path / "workspace"
    _configure_fake_cli(monkeypatch, tmp_path, workspace, mode="envelope")
    trace_sink = InMemoryTraceSink()
    payloads = {"image": b"image-bytes", "note": b"note-bytes"}

    def load_asset(ref: EvidenceRef) -> bytes:
        return payloads[ref.role]

    cap = CliAgentCapability(
        _fake_flavor(claude_p, fake_cli_path),
        name="browser_agent",
        asset_loader=load_asset,
        trace_sink=trace_sink,
    )
    request = CliAgentRequest(
        prompt="Use inputs",
        workspace_dir=str(workspace),
        input_assets=[
            EvidenceRef(role="image", uri="file:///source/input.png", media_type="image/png"),
            EvidenceRef(role="note", uri="file:///source/note.txt", media_type="text/plain"),
        ],
        timeout_s=30,
    )

    cap_result = await cap(capability_context, request)

    assert (workspace / "inputs" / "input-1.png").read_bytes() == b"image-bytes"
    assert (workspace / "inputs" / "input-2.txt").read_bytes() == b"note-bytes"
    assert cap_result.output.new_artifact_count == 0
    assert trace_sink.events[0].decision == "inputs_staged"
    trace_json = trace_sink.events[0].model_dump_json()
    assert "image-bytes" not in trace_json
    assert "note-bytes" not in trace_json
    fingerprints = trace_sink.events[0].metadata["inputs"]
    assert fingerprints == [
        {
            "sha12": "2c8648d103e3",
            "length": 11,
            "role": "image",
            "media_type": "image/png",
            "path": "inputs/input-1.png",
        },
        {
            "sha12": "88965fd2aaf0",
            "length": 10,
            "role": "note",
            "media_type": "text/plain",
            "path": "inputs/input-2.txt",
        },
    ]
    # Provenance is part of the episode RECORD (freeze-to-replay covers inputs), not only the
    # optional trace sink: same fingerprints on the result and the capability metadata.
    assert cap_result.output.input_fingerprints == fingerprints
    assert cap_result.metadata["input_fingerprints"] == fingerprints
    assert "image-bytes" not in cap_result.output.model_dump_json()


async def test_input_assets_without_loader_fail_before_spawn(
    capability_context,
    fake_cli_path,
    monkeypatch,
    tmp_path,
):
    workspace = tmp_path / "workspace"
    record_path = _configure_fake_cli(monkeypatch, tmp_path, workspace, mode="envelope")
    cap = CliAgentCapability(_fake_flavor(claude_p, fake_cli_path), name="browser_agent")
    request = CliAgentRequest(
        prompt="Use inputs",
        workspace_dir=str(workspace),
        input_assets=[EvidenceRef(role="image", uri="file:///source/input.png", media_type="image/png")],
        timeout_s=30,
    )

    with pytest.raises(ValueError, match="asset_loader"):
        await cap(capability_context, request)

    assert not record_path.exists()


def test_capability_default_spec_declares_bash_side_effects_honestly():
    # Owner decision 2026-07-04: the default tool set includes Bash (shell writes +
    # network), so the DEFAULT spec must declare it — the safety ledger must not lie.
    from ai_workflow_tools.toolsets import BASH_SIDE_EFFECTS

    cap = CliAgentCapability(claude_p)
    assert list(BASH_SIDE_EFFECTS) == cap.spec.side_effects

    narrowed = CliAgentCapability(claude_p, side_effects=["workspace_write"])
    assert narrowed.spec.side_effects == ["workspace_write"]


async def test_capability_pre_spawn_denial_when_bash_granted_but_side_effects_undeclared(
    capability_context, tmp_path
):
    class _MustNotSpawn:
        calls = 0

        async def __call__(self, *_args, **_kwargs):
            type(self).calls += 1
            raise AssertionError("external process must not spawn after pre-spawn denial")

    runner = _MustNotSpawn()
    cap = CliAgentCapability(claude_p, side_effects=[], external_runner=runner)
    # allowed_tools=None -> DEFAULT_AGENT_TOOLS (includes Bash) against an empty ledger.
    result = await cap(
        capability_context,
        CliAgentRequest(prompt="investigate", workspace_dir=str(tmp_path / "ws")),
    )

    assert result.status == "failed"
    assert "pre-spawn denial" in result.error
    assert result.metadata["pre_spawn_denial"] is True
    assert _MustNotSpawn.calls == 0


async def test_codex_exec_pre_spawn_denial_when_workspace_side_effects_undeclared(
    capability_context, tmp_path
):
    class _MustNotSpawn:
        calls = 0

        async def __call__(self, *_args, **_kwargs):
            type(self).calls += 1
            raise AssertionError("codex process must not spawn after pre-spawn denial")

    runner = _MustNotSpawn()
    cap = CliAgentCapability(codex_exec, side_effects=[], external_runner=runner)

    result = await cap(
        capability_context,
        CliAgentRequest(prompt="inspect", workspace_dir=str(tmp_path / "ws")),
    )

    assert result.status == "failed"
    assert "codex_exec" in result.error
    assert "workspace_write" in result.error
    assert result.metadata["pre_spawn_denial"] is True
    assert _MustNotSpawn.calls == 0


async def test_capability_narrowed_spec_allows_bashless_requests(
    capability_context, fake_cli_path, monkeypatch, tmp_path
):
    workspace = tmp_path / "workspace"
    _configure_fake_cli(monkeypatch, tmp_path, workspace, mode="envelope")
    cap = CliAgentCapability(_fake_flavor(claude_p, fake_cli_path), side_effects=[])

    result = await cap(
        capability_context,
        CliAgentRequest(
            prompt="read only",
            workspace_dir=str(workspace),
            allowed_tools=["Read", "Grep"],
            timeout_s=30,
        ),
    )

    assert result.status == "accepted"


# --------------------------------------------------------------------------------------
# v0.10 Phase 3: CLI agents inherit the engine execution window (soft deadline drives the
# subprocess; an explicit request may narrow but NEVER enlarge it; a missing window with no
# explicit timeout fails loudly instead of resurrecting a hidden 600s default).
# --------------------------------------------------------------------------------------


class _SpyRunner:
    """Captures the ExternalProcessRequest without spawning; returns a canned success."""

    def __init__(self) -> None:
        self.request = None
        self.calls = 0

    async def __call__(self, _context, request):
        self.calls += 1
        self.request = request
        return CapabilityResult(
            status="accepted",
            output={"returncode": 0, "stdout": '{"ok": true}', "stderr": "", "result": '{"ok": true}'},
        )


def _windowed(context, *, hard, reserve=0.0, enforcement="process"):
    window = resolve_execution_window(
        ExecutionWindowInputs(
            request=TaskExecutionRequest(timeout_s=hard, completion_reserve_s=reserve)
        ),
        enforcement=enforcement,
    )
    return context.model_copy(update={"execution_window": window})


def _bashless(flavor, **kwargs):
    return CliAgentCapability(flavor, side_effects=[], **kwargs)


def test_cli_agent_declares_process_enforcement_truthfully():
    # It owns a killable subprocess, so it declares process — kind alone no longer implies it.
    assert CliAgentCapability(claude_p).spec.timeout_enforcement == "process"


async def test_engine_soft_window_drives_subprocess_bound_and_finalization_notice(
    capability_context, tmp_path
):
    spy = _SpyRunner()
    cap = _bashless(claude_p, external_runner=spy)
    context = _windowed(capability_context, hard=10.0, reserve=2.0)  # soft work = 8s

    await cap(
        context,
        CliAgentRequest(prompt="Investigate", workspace_dir=str(tmp_path), allowed_tools=["Read"]),
    )

    assert spy.request.timeout_s == 8.0  # inherited the SOFT window, no explicit request timeout
    assert spy.request.kill_grace_s <= 2.0  # terminate/kill/reap fits inside the reserve
    # finalization notice rides in the prompt (stdin for claude_p) — no host paths / secrets
    assert "Execution window" in spy.request.stdin_data
    assert str(tmp_path) not in spy.request.stdin_data
    assert spy.request.metadata["execution_bound_source"] == "engine_window"


async def test_explicit_request_narrows_the_engine_window(capability_context, tmp_path):
    spy = _SpyRunner()
    cap = _bashless(claude_p, external_runner=spy)
    context = _windowed(capability_context, hard=100.0)  # soft = 100s

    await cap(
        context,
        CliAgentRequest(
            prompt="q", workspace_dir=str(tmp_path), allowed_tools=["Read"], timeout_s=5.0
        ),
    )

    assert spy.request.timeout_s == 5.0  # explicit 5s narrowed the 100s window
    assert spy.request.metadata["execution_bound_source"] == "explicit_request"


async def test_explicit_request_can_never_enlarge_the_engine_window(capability_context, tmp_path):
    """The authoritative guard: a larger explicit request must NOT extend a tighter engine
    window — the engine's bound always wins the ceiling. With no completion reserve
    (soft == hard), represented cleanup headroom is carved from WORK time so terminate/kill/
    reap finishes BEFORE the hard deadline instead of racing it (codex 5R finding 2)."""

    spy = _SpyRunner()
    cap = _bashless(claude_p, external_runner=spy)
    context = _windowed(capability_context, hard=5.0)  # soft = 5s, reserve = 0

    await cap(
        context,
        CliAgentRequest(
            prompt="q", workspace_dir=str(tmp_path), allowed_tools=["Read"], timeout_s=100.0
        ),
    )

    # engine wins the ceiling; 1s cleanup headroom carved from the reserveless window:
    # work 4s + kill grace <= 1s all complete before the 5s hard boundary.
    assert spy.request.timeout_s == 4.0
    assert spy.request.timeout_s + spy.request.kill_grace_s <= 5.0
    assert spy.request.metadata["execution_bound_source"] == "engine_window"


async def test_missing_window_and_no_explicit_timeout_fails_loudly_without_spawning(
    capability_context, tmp_path
):
    spy = _SpyRunner()
    cap = _bashless(claude_p, external_runner=spy)

    result = await cap(
        capability_context,  # no execution_window
        CliAgentRequest(prompt="q", workspace_dir=str(tmp_path), allowed_tools=["Read"]),
    )

    assert result.status == "failed"
    assert "no execution bound" in result.error
    assert result.metadata["no_execution_bound"] is True
    assert spy.calls == 0  # never spawned — a missing window is not a hidden default


@pytest.mark.parametrize("flavor", [claude_p, codex_exec], ids=["claude_p", "codex_exec"])
async def test_both_flavors_share_window_inheritance_semantics(flavor, capability_context, tmp_path):
    spy = _SpyRunner()
    # codex_exec requires workspace_write; declare it so we exercise inheritance, not denial.
    from ai_workflow_tools.toolsets import BASH_SIDE_EFFECTS

    cap = CliAgentCapability(flavor, side_effects=list(BASH_SIDE_EFFECTS), external_runner=spy)
    context = _windowed(capability_context, hard=12.0)  # soft = 12s, reserve = 0

    await cap(context, CliAgentRequest(prompt="q", workspace_dir=str(tmp_path)))

    # both flavors share the same algebra: 1s cleanup headroom carved from the reserveless
    # window → 11s work, reap complete before the 12s hard boundary.
    assert spy.request.timeout_s == 11.0
    assert spy.request.timeout_s + spy.request.kill_grace_s <= 12.0
    assert spy.request.metadata["execution_bound_source"] == "engine_window"


async def test_engine_invoke_resolves_the_window_the_cli_agent_then_inherits(
    capability_context, tmp_path
):
    """End-to-end through the real CapabilityRuntime: a per-task execution request becomes an
    engine window that the CLI capability inherits as its subprocess bound — no product
    timeout arithmetic anywhere in between."""

    spy = _SpyRunner()
    cap = _bashless(claude_p, name="browser_agent", external_runner=spy)
    registry = CapabilityRegistry()
    registry.register(cap.spec, cap)
    runtime = CapabilityRuntime(registry)
    context = capability_context.model_copy(
        update={"execution_request": TaskExecutionRequest(timeout_s=8.0, completion_reserve_s=1.0)}
    )

    result = await runtime.invoke(
        "browser_agent",
        CliAgentRequest(prompt="q", workspace_dir=str(tmp_path), allowed_tools=["Read"]),
        context,
    )

    assert result.status == "accepted"
    assert spy.request.timeout_s == pytest.approx(7.0, abs=0.01)


async def test_engine_window_actually_bounds_a_real_slow_subprocess_and_salvages(
    capability_context, fake_cli_path, monkeypatch, tmp_path
):
    """Real subprocess, engine-window-driven (NO explicit request timeout): the soft window
    stops a 5s worker, the PNG it wrote survives as a partial, and the child is reaped."""

    workspace = tmp_path / "workspace"
    _configure_fake_cli(monkeypatch, tmp_path, workspace, mode="sleep", sleep_s="5")
    cap = _bashless(_fake_flavor(claude_p, fake_cli_path))
    # 1.2s reserveless engine window, no explicit request timeout: 0.3s cleanup headroom is
    # carved (represented) → ~0.9s work for the fake to start + write its PNG under load.
    context = _windowed(capability_context, hard=1.2)

    cap_result = await cap(
        context,
        CliAgentRequest(prompt="Capture", workspace_dir=str(workspace), allowed_tools=["Read"]),
    )

    result = cap_result.output
    assert cap_result.status == "partial"
    assert result.status == "truncated"
    assert result.new_artifact_count == 1
    assert [artifact.role for artifact in result.artifacts] == ["screenshot"]
    assert cap_result.metadata["execution_bound_source"] == "engine_window"


# --------------------------------------------------------------------------------------
# v0.10.1 door sweep: the CLI agent inherits the shared bounded-process-I/O semantics and
# surfaces the same capture truth — the invariant must not drift between process doors.
# --------------------------------------------------------------------------------------


async def test_cli_agent_bounds_a_stdout_flood_and_surfaces_process_io_truth(
    capability_context, fake_cli_path, monkeypatch, tmp_path
):
    workspace = tmp_path / "workspace"
    _configure_fake_cli(monkeypatch, tmp_path, workspace, mode="flood")
    monkeypatch.setenv("FAKE_CLI_FLOOD_BYTES", str(6 * 1024 * 1024))  # 6 MiB, well over the cap
    cap = _bashless(_fake_flavor(claude_p, fake_cli_path))
    context = _windowed(capability_context, hard=30.0)

    cap_result = await cap(
        context,
        CliAgentRequest(prompt="flood", workspace_dir=str(workspace), allowed_tools=["Read"]),
    )

    # the child ran to completion; the door retained only a bounded slice, not 6 MiB
    io_meta = cap_result.metadata.get("process_io")
    assert io_meta is not None, "the CLI door must surface process_io capture truth"
    assert io_meta["stdout"]["total_bytes"] >= 6 * 1024 * 1024
    assert io_meta["stdout"]["truncated"] is True
    assert io_meta["stdout"]["retained_bytes"] <= 2 * 1024 * 1024
    assert len(cap_result.output.text) <= 2 * 1024 * 1024, "retained text must be bounded"
    assert cap_result.status == "partial"
    assert cap_result.output.status == "truncated"


# --- v0.11.16 stdin prompt transport (RED before repair) -------------------------------------

_SENTINEL = "PROMPT-SENTINEL-b3f1a9c7"


def _large_prompt(marker: str = _SENTINEL) -> str:
    """A deterministic prompt larger than Linux's per-argument limit (MAX_ARG_STRLEN, 128 KiB).

    MageQA's real failure was a 125,799-character prompt; >200 KiB keeps the reproducer
    unambiguously over the boundary on every supported host without depending on that private
    payload, which is not retained anywhere on disk.
    """

    body = "curated finding line with enough text to be representative\n" * 4000
    assert len(body) > 200 * 1024, "reproducer must exceed the per-argument limit"
    return f"{marker}\n{body}"


async def test_repository_owned_codex_qualification_runs_the_real_engine_contract(
    fake_cli_path,
    monkeypatch,
    tmp_path,
):
    """The paid release gate is opt-in, but its harness is permanent and fake-CLI testable."""

    import hashlib
    import importlib

    scripts_dir = Path(__file__).parents[1] / "scripts"
    monkeypatch.syspath_prepend(str(scripts_dir))
    qualification = importlib.import_module("qualify_codex_stdin")

    prompt = _large_prompt("QUALIFICATION_HARNESS_SENTINEL")
    prompt_file = tmp_path / "protected-prompt.txt"
    prompt_file.write_text(prompt, encoding="utf-8")
    workspace = tmp_path / "qualification-workspace"
    (workspace / ".git").mkdir(parents=True)
    _configure_fake_cli(
        monkeypatch,
        tmp_path,
        workspace,
        mode="result_file",
        result="stdin transport qualified",
    )

    evidence = await qualification.run_qualification(
        qualification.QualificationConfig(
            prompt_file=prompt_file,
            expected_length=len(prompt),
            expected_sha256=hashlib.sha256(prompt.encode("utf-8")).hexdigest(),
            workspace_dir=workspace,
            bundle_dir=tmp_path / "qualification-bundles",
            model="gpt-5.4-codex",
            timeout_s=60,
            expected_output="stdin transport qualified",
            require_installed=False,
        ),
        flavor=_fake_flavor(codex_exec, fake_cli_path),
    )

    assert evidence["status"] == "completed"
    assert evidence["provider"] == "codex_exec"
    assert evidence["provider_attempts"] == 1
    assert evidence["prompt_length"] == len(prompt)
    assert evidence["prompt_sha256"] == hashlib.sha256(prompt.encode("utf-8")).hexdigest()
    assert evidence["notional_usd"] == pytest.approx(0.000705)
    assert Path(evidence["bundle"]).is_dir()


def test_repository_owned_codex_qualification_rejects_prompt_identity_drift(
    monkeypatch,
    tmp_path,
):
    import importlib

    scripts_dir = Path(__file__).parents[1] / "scripts"
    monkeypatch.syspath_prepend(str(scripts_dir))
    qualification = importlib.import_module("qualify_codex_stdin")
    prompt_file = tmp_path / "protected-prompt.txt"
    prompt_file.write_text("actual prompt", encoding="utf-8")
    config = qualification.QualificationConfig(
        prompt_file=prompt_file,
        expected_length=len("actual prompt"),
        expected_sha256="0" * 64,
        workspace_dir=tmp_path / "workspace",
        bundle_dir=tmp_path / "bundles",
        model="gpt-5.4-codex",
        timeout_s=60,
        expected_output="qualified",
        require_installed=False,
    )

    with pytest.raises(ValueError, match="prompt SHA-256 mismatch"):
        qualification._read_verified_prompt(config)


async def test_codex_agent_sends_large_prompt_through_stdin_not_argv(
    capability_context,
    fake_cli_path,
    monkeypatch,
    tmp_path,
):
    """MageQA: `[Errno 7] Argument list too long: 'codex'` before Codex started, on a legitimate
    125,799-character curation prompt. Process creation — not the provider — rejected it, because
    `codex_exec` put the whole prompt in argv. The prompt must travel as stdin bytes instead."""

    workspace = tmp_path / "workspace"
    record_path = _configure_fake_cli(
        monkeypatch, tmp_path, workspace, mode="result_file", result="curated"
    )
    prompt = _large_prompt()
    cap = CliAgentCapability(_fake_flavor(codex_exec, fake_cli_path), name="codex_agent")
    request = CliAgentRequest(prompt=prompt, workspace_dir=str(workspace), timeout_s=60)
    summary = WorkflowUsageSummary()

    with workflow_usage_scope(
        WorkflowUsageContext(capability_context.run_context, summary, WorkflowBudget())
    ):
        cap_result = await cap(capability_context, request)

    assert cap_result.status == "accepted", f"large prompt must reach the CLI: {cap_result.error}"
    assert cap_result.output.status == "completed"

    record = json.loads(record_path.read_text(encoding="utf-8"))
    assert record["stdin"] == prompt, "the CLI must receive the exact prompt bytes on stdin"
    assert record["argv"].count(prompt) == 0, "the prompt must not appear in argv"
    assert not any(_SENTINEL in item for item in record["argv"]), (
        "no prompt fragment may appear in argv"
    )
    assert record["argv"][-1] != prompt


async def test_codex_agent_prompt_is_absent_from_kernel_process_command_line(
    capability_context,
    fake_cli_path,
    monkeypatch,
    tmp_path,
):
    """Even a small prompt in argv is readable by any process on the host through
    /proc/<pid>/cmdline. Asserting on the Python argv list would not prove that; this reads the
    command line as the kernel reports it for the live CLI process."""

    workspace = tmp_path / "workspace"
    record_path = _configure_fake_cli(
        monkeypatch, tmp_path, workspace, mode="result_file", result="ok"
    )
    prompt = f"{_SENTINEL} small confidential instruction"
    cap = CliAgentCapability(_fake_flavor(codex_exec, fake_cli_path), name="codex_agent")
    request = CliAgentRequest(prompt=prompt, workspace_dir=str(workspace), timeout_s=30)
    summary = WorkflowUsageSummary()

    with workflow_usage_scope(
        WorkflowUsageContext(capability_context.run_context, summary, WorkflowBudget())
    ):
        cap_result = await cap(capability_context, request)

    assert cap_result.status == "accepted"
    record = json.loads(record_path.read_text(encoding="utf-8"))
    os_cmdline = record["os_cmdline"]
    if os_cmdline is None:
        # /proc is Linux-only. The Docker tier that gates releases runs Linux and DOES verify this;
        # on a host without /proc the claim is unverifiable, so skip rather than assert falsely.
        pytest.skip("kernel command line unavailable on this platform (/proc absent)")
    assert _SENTINEL not in os_cmdline, (
        "prompt text is exposed through process command-line inspection"
    )
    assert record["stdin"] == prompt


async def test_codex_large_stdin_prompt_to_a_child_that_never_reads_times_out_and_is_reaped(
    capability_context,
    fake_cli_path,
    monkeypatch,
    tmp_path,
):
    """Delivering the prompt as stdin creates a backpressure surface argv never had: a child that
    ignores stdin lets the pipe buffer fill (~64 KiB), so a naive synchronous write would deadlock
    past the execution window. The engine's bounded process owner must instead honour the window,
    terminate the process tree, and reap it — with the original prompt bytes never reaching argv."""

    workspace = tmp_path / "workspace"
    ready = tmp_path / "backpressure-ready.pid"
    record_path = _configure_fake_cli(
        monkeypatch, tmp_path, workspace, mode="ignore_stdin_then_sleep", sleep_s="60"
    )
    monkeypatch.setenv("FAKE_CLI_READY_FILE", str(ready))
    # Well past a single pipe buffer, so the write cannot complete before the child is killed.
    prompt = _SENTINEL + ("x" * (2 * 1024 * 1024))
    cap = CliAgentCapability(_fake_flavor(codex_exec, fake_cli_path), name="codex_agent")
    request = CliAgentRequest(prompt=prompt, workspace_dir=str(workspace), timeout_s=3)
    summary = WorkflowUsageSummary()

    started = asyncio.get_running_loop().time()
    with workflow_usage_scope(
        WorkflowUsageContext(capability_context.run_context, summary, WorkflowBudget())
    ):
        cap_result = await cap(capability_context, request)
    elapsed = asyncio.get_running_loop().time() - started

    # Bounded by the declared window, not by the child's 60s sleep.
    assert elapsed < 30, f"blocked on stdin backpressure for {elapsed:.1f}s"
    # Established convention for a window-terminated process (same as the bounded-output tests):
    # capability `partial` + agent `truncated`, with the timeout named and SIGTERM recorded.
    assert cap_result.status == "partial"
    assert cap_result.output.status == "truncated"
    assert "timed out after 3.0s" in (cap_result.error or "")
    assert cap_result.output.returncode == -15, "process tree must be signalled, not left running"
    assert ready.exists(), "the fake CLI never started; the test would prove nothing"

    pid = int(ready.read_text(encoding="utf-8"))
    with pytest.raises(ProcessLookupError):
        os.kill(pid, 0)  # terminated and reaped, no orphan holding the pipe

    record = json.loads(record_path.read_text(encoding="utf-8"))
    assert not any(_SENTINEL in item for item in record["argv"])
    assert record["os_cmdline"] is None or _SENTINEL not in record["os_cmdline"]


async def test_codex_caller_cancellation_mid_stdin_drain_reaps_and_reraises(
    capability_context,
    fake_cli_path,
    monkeypatch,
    tmp_path,
):
    """Cancellation while the prompt is still being written.

    Argv delivery had no such window: the payload was handed to execve atomically. With a 2 MiB
    stdin payload and a child that never drains it, the write is still in flight when the caller
    cancels, so the engine must terminate and reap the process tree AND re-raise the original
    `CancelledError` rather than converting an interrupted write into a provider error.
    """

    workspace = tmp_path / "workspace-cancel-drain"
    ready = tmp_path / "drain-ready.pid"
    descendant = tmp_path / "drain-descendant.pid"
    _configure_fake_cli(
        monkeypatch,
        tmp_path,
        workspace,
        mode="ignore_stdin_spawn_descendant_then_sleep",
        sleep_s="60",
    )
    monkeypatch.setenv("FAKE_CLI_READY_FILE", str(ready))
    monkeypatch.setenv("FAKE_CLI_DESCENDANT_FILE", str(descendant))
    prompt = _SENTINEL + ("y" * (2 * 1024 * 1024))
    cap = CliAgentCapability(_fake_flavor(codex_exec, fake_cli_path), name="codex_agent")
    request = CliAgentRequest(prompt=prompt, workspace_dir=str(workspace), timeout_s=60)
    summary = WorkflowUsageSummary()

    with workflow_usage_scope(
        WorkflowUsageContext(capability_context.run_context, summary, WorkflowBudget())
    ):
        task = asyncio.create_task(cap(capability_context, request))
        for _ in range(500):
            if ready.exists():
                break
            await asyncio.sleep(0.01)
        assert ready.exists(), "fake Codex process never started; the test would prove nothing"
        pid = int(ready.read_text(encoding="utf-8"))
        for _ in range(500):
            if descendant.exists():
                break
            await asyncio.sleep(0.01)
        assert descendant.exists(), "fake CLI never spawned its descendant"
        descendant_pid = int(descendant.read_text(encoding="utf-8"))
        assert descendant_pid != pid

        task.cancel("stdin-drain cancellation reason")
        # Bounded wait, not a bare await: if the engine signals only the direct child, the
        # descendant keeps the process group alive and the cleanup path never settles. Without this
        # bound that regression manifests as a hung run instead of a named failure.
        done, _pending = await asyncio.wait({task}, timeout=30)
        assert task in done, (
            "cancellation did not settle within 30s — the engine is waiting on a descendant it "
            "failed to terminate (process-tree cleanup regressed to direct-child-only)"
        )
        # The ORIGINAL cancellation identity AND its message must survive the cleanup path.
        with pytest.raises(asyncio.CancelledError) as caught:
            task.result()
        assert caught.value.args == ("stdin-drain cancellation reason",), (
            f"cancellation message not preserved: {caught.value.args!r}"
        )

    # The whole process GROUP must be gone, not just the direct child. The engine spawns with
    # start_new_session, so the child is its own group leader and the grandchild joins that group;
    # a group id outlives its leader while any member is alive. Probing the group is therefore the
    # assertion that distinguishes real tree cleanup from killing only the direct child.
    # A killed grandchild stays listed until the container's first process collects it, up to about
    # 20 ms later. One that was not killed sleeps for 600 seconds, so this wait cannot hide it.
    for _ in range(500):
        try:
            os.killpg(pid, 0)
        except ProcessLookupError:
            break
        await asyncio.sleep(0.01)
    with pytest.raises(ProcessLookupError):
        os.killpg(pid, 0)
    with pytest.raises(ProcessLookupError):
        os.kill(descendant_pid, 0)


async def test_codex_stdin_prompt_never_leaks_into_result_usage_or_observation_metadata(
    capability_context,
    fake_cli_path,
    monkeypatch,
    tmp_path,
):
    """Equivalence + privacy: moving the prompt to stdin must preserve every contract consumers
    read, and must not relocate the prompt into some other observable surface. The prompt is the
    one thing that moved, so it must appear in NONE of the result, usage event, capability
    metadata, or error text — while result parsing, usage normalization, and artifact accounting
    stay exactly as before."""

    workspace = tmp_path / "workspace-leak"
    _configure_fake_cli(
        monkeypatch, tmp_path, workspace, mode="result_file", result='Done: {"ok": true}'
    )
    prompt = f"{_SENTINEL} confidential audited-site content"
    cap = CliAgentCapability(_fake_flavor(codex_exec, fake_cli_path), name="codex_agent")
    request = CliAgentRequest(
        prompt=prompt, workspace_dir=str(workspace), model="gpt-5.4-codex", timeout_s=30
    )
    summary = WorkflowUsageSummary()

    with workflow_usage_scope(
        WorkflowUsageContext(capability_context.run_context, summary, WorkflowBudget())
    ):
        cap_result = await cap(capability_context, request)

    # Contracts preserved, field by field, exactly as the pre-stdin happy path asserted.
    assert cap_result.status == "accepted"
    result = cap_result.output
    assert result.status == "completed"
    assert result.text == 'Done: {"ok": true}'
    assert result.parsed == {"ok": True}
    assert result.input_tokens == 120
    assert result.output_tokens == 30
    assert result.cache_read_tokens == 20
    assert result.notional_cost_usd == pytest.approx(0.000705)
    usage = summary.events[0]
    assert len(summary.events) == 1, "one provider attempt must still record exactly one event"
    assert usage.input_tokens == 120
    assert usage.output_tokens == 30
    assert usage.invocation_id == result.invocation_id
    assert usage.input_token_details["cache_read"] == 20
    assert usage.output_token_details["reasoning"] == 10

    # The prompt moved to stdin; it must not have reappeared anywhere observable.
    surfaces = {
        "capability metadata": json.dumps(cap_result.metadata, default=str),
        "capability error": str(cap_result.error),
        "agent result": result.model_dump_json(),
        "usage event": usage.model_dump_json(),
    }
    for name, payload in surfaces.items():
        assert _SENTINEL not in payload, f"prompt text leaked into {name}"

    # Process accounting still describes the real invocation.
    assert cap_result.metadata["flavor"] == "codex_exec"
    assert cap_result.metadata["process_io"]["result_file"]["status"] != "missing"


@pytest.mark.parametrize("capture", ["full", "off"])
async def test_large_stdin_prompt_run_produces_a_truthful_observation_bundle(
    fake_cli_path,
    monkeypatch,
    tmp_path,
    capture,
):
    """One real engine run, one real bundle, read back from disk, asserted against the contract.

    A weaker earlier version passed even when the captured prompt payload was blanked, priced the
    call as unknown, and only checked the ``input_fingerprints`` key existed. This binds the full
    Phase 2 contract: exact usage normalization with a non-null subscription notional, and under
    full capture the linked rendered_prompt detail carrying the COMPLETE prompt, its digest against
    an independently computed SHA-256, and the staged image fingerprint. Under off capture it proves
    no prompt detail survives and the projection is truthfully ``capture_mode_off``.
    """

    import hashlib

    FileEventSource = pytest.importorskip("ai_workflow_viewer").FileEventSource

    from ai_workflow_tools.toolsets import BASH_SIDE_EFFECTS

    workspace = tmp_path / f"workspace-bundle-{capture}"
    bundle_root = tmp_path / f"bundles-{capture}"
    _configure_fake_cli(
        monkeypatch, tmp_path, workspace, mode="result_file", result='{"label": "curated"}'
    )
    image_bytes = b"\x89PNG\r\n\x1a\nfixture-banner"
    image_ref = EvidenceRef(
        role="image", uri="file:///fixture/banner.png", media_type="image/png"
    )
    prompt = _large_prompt()
    prompt_sha256 = hashlib.sha256(prompt.encode("utf-8")).hexdigest()
    cap = CliAgentCapability(
        _fake_flavor(codex_exec, fake_cli_path),
        name="codex_agent",
        asset_loader=lambda ref: image_bytes if ref == image_ref else b"",
    )
    builder = WorkflowEngineBuilder().with_observation(
        ObservationConfig(
            enabled=True, bundle_dir=str(bundle_root), capture=capture, artifacts="copy"
        )
    )
    builder.register_capability_spec(cap.spec, cap)
    builder.register_workflow(
        WorkflowBuilder("codex_bundle").step("codex_agent").build(),
        profile=WorkflowProfile(
            workflow_type="codex_bundle",
            safety=SafetyPolicy(allowed_side_effects=list(BASH_SIDE_EFFECTS)),
        ),
    )
    engine = builder.build()

    result = await engine.run(
        "codex_bundle",
        CliAgentRequest(
            prompt=prompt,
            workspace_dir=str(workspace),
            input_assets=[image_ref],
            model="gpt-5.4-codex",
            timeout_s=60,
        ),
        goal=WorkflowGoal(
            workflow_type="codex_bundle",
            objective="Prove a large stdin prompt still yields truthful observation.",
            metadata={"run_id": f"codex-bundle-{capture}"},
        ),
    )

    assert result.status == "completed", result.error
    assert result.observation_bundle_path, "the engine reported no bundle location"
    run = FileEventSource(result.observation_bundle_path)
    data = run.read()

    # Exactly one usage event, normalized as the final cumulative turn, with a NON-NULL
    # subscription notional (the prior version recorded unknown pricing).
    assert len(data.usage_events) == 1
    usage = data.usage_events[0]
    assert usage.input_tokens == 120
    assert usage.output_tokens == 30
    assert usage.input_token_details["cache_read"] == 20
    assert usage.output_token_details["reasoning"] == 10
    assert usage.cost_class == "subscription_notional"
    assert usage.notional_usd == pytest.approx(0.000705)
    assert usage.notional_pricing is not None
    assert usage.notional_pricing.source == "configured_public_rate"
    assert usage.estimated_usd is None

    rendered = [d for d in data.details if d.kind == "rendered_prompt"]

    if capture == "full":
        # The linked rendered_prompt detail must carry the COMPLETE prompt and its digest, and the
        # staged image must be fingerprinted. Blanking "prompt": request.prompt must break this.
        assert rendered, "full capture recorded no rendered_prompt detail"
        detail = next(d for d in rendered if d.invocation_id == usage.invocation_id)
        reader = ObservationReader(result.observation_bundle_path)
        payload = reader.parse_json(detail, max_bytes=512 * 1024)
        assert payload.get("prompt") == prompt, "captured prompt is not the complete rendered prompt"
        # The stored digest is the payload digest (sha256 of the canonical-JSON payload), recomputed
        # here independently over the read-back payload — so a decoupled or fabricated digest fails.
        # Combined with the exact prompt-equality above, blanking "prompt": request.prompt is caught
        # twice: the read-back prompt would differ, and this recomputation would diverge from what a
        # complete-prompt payload hashes to.
        import hashlib as _hashlib

        from ai_workflow_engine.observation_values import canonical_json_bytes

        recomputed = _hashlib.sha256(canonical_json_bytes(payload)).hexdigest()
        assert detail.body.sha256 == recomputed, (
            "stored digest is decoupled from the captured payload"
        )
        prompt_trace = next(
            tr for tr in data.trace_events
            if tr.phase == "provider:request" and tr.invocation_id == usage.invocation_id
        )
        assert prompt_trace.metadata.get("prompt_digest") == detail.body.sha256, (
            "trace prompt_digest missing or disagrees with the detail digest"
        )
        # Independent proof the digest actually binds THIS prompt: a payload with the prompt blanked
        # must hash differently, which is exactly the mutation codex requires this test to kill.
        blanked = dict(payload, prompt="")
        blanked_digest = _hashlib.sha256(canonical_json_bytes(blanked)).hexdigest()
        assert detail.body.sha256 != blanked_digest, "digest does not bind the prompt content"
        fingerprints = payload["input_fingerprints"]
        assert len(fingerprints) == 1
        fp = fingerprints[0]
        # The staged image is fingerprinted by content (sha12 = first 12 hex of its sha256), length,
        # and role — proving the input evidence is bound alongside the stdin prompt, not dropped.
        assert fp["sha12"] == hashlib.sha256(image_bytes).hexdigest()[:12]
        assert fp["length"] == len(image_bytes)
        assert fp["role"] == "image"
        assert fp["media_type"] == "image/png"
        # The trace that owns the detail must project truthful capture.
        owning = [tr for tr in data.trace_events if tr.detail_capture is not None]
        assert any(tr.detail_capture == "captured" for tr in owning)
    else:
        # Off capture: no prompt content anywhere, no rendered_prompt detail refs, truthful
        # projection. This is what proves capture=off is honestly empty, not merely sentinel-free.
        bundle_text = "\n".join(
            path.read_text(encoding="utf-8", errors="replace")
            for path in Path(result.observation_bundle_path).rglob("*")
            if path.is_file() and path.suffix in {".json", ".jsonl"}
        )
        assert _SENTINEL not in bundle_text, "capture=off retained prompt content"
        assert not rendered
        request_traces = [tr for tr in data.trace_events if tr.phase == "provider:request"]
        assert request_traces, "no provider:request trace to project capture truth"
        assert all(tr.detail_capture == "capture_mode_off" for tr in request_traces)


@pytest.mark.parametrize("flavor", [claude_p, codex_exec], ids=lambda f: f.name)
async def test_mcp_secrets_reach_the_cli_but_not_argv_and_no_file_is_left(
    flavor, capability_context, fake_cli_path, monkeypatch, tmp_path
):
    workspace = tmp_path / "workspace"
    record_path = _configure_fake_cli(monkeypatch, tmp_path, workspace, mode="envelope")
    cap = CliAgentCapability(_fake_flavor(flavor, fake_cli_path), name="browser_agent")
    request = CliAgentRequest(
        prompt="Open the dashboard",
        workspace_dir=str(workspace),
        mcp_servers=[McpServerConfig(name="browser", command="npx", env={"SITE_LOGIN": "s3cret-value"})],
        timeout_s=30,
    )
    await cap(capability_context, request)

    record = json.loads(record_path.read_text(encoding="utf-8"))
    assert "s3cret-value" not in json.dumps(record["argv"])
    if flavor is codex_exec:
        assert record["env"]["SITE_LOGIN"] == "s3cret-value"
        assert record["env"]["PATH"]
    else:
        assert record["mcp_config"]["mcpServers"]["browser"]["env"] == {"SITE_LOGIN": "s3cret-value"}
    left = [path for path in workspace.rglob("*") if path.is_file() and "s3cret-value" in path.read_text("utf-8", "replace")]
    assert left == []


async def test_a_codex_run_that_times_out_does_not_carry_the_previous_answer(
    capability_context, fake_cli_path, monkeypatch, tmp_path
):
    workspace = tmp_path / "reused"
    workspace.mkdir()
    (workspace / "codex-last-message.txt").write_text("the previous answer")
    _configure_fake_cli(monkeypatch, tmp_path, workspace, mode="sleep", sleep_s="30")
    cap = CliAgentCapability(_fake_flavor(codex_exec, fake_cli_path), name="codex_agent")

    result = await cap(
        capability_context, CliAgentRequest(prompt="Inspect", workspace_dir=str(workspace), timeout_s=0.5)
    )

    assert result.status == "partial"
    assert "the previous answer" not in result.model_dump_json()


def test_a_console_codex_call_starts_without_the_previous_answer(tmp_path):
    from ai_workflow_tools.cli_agents import console

    stale = tmp_path / "codex-last-message.txt"
    stale.write_text("the previous answer")
    console._build_console_invocation(codex_exec, "prompt", tmp_path, [])

    assert not stale.exists()


async def test_agent_run_is_refused_before_it_starts_when_the_allowance_is_used_up(
    allowance_cli, codex_allowance, capability_context, tmp_path
):
    capability = CliAgentCapability(allowance_cli.flavor(codex_exec, codex_allowance(99)))
    request = {"prompt": "x", "timeout_s": 30, "workspace_dir": str(tmp_path / "ws")}
    refused = await capability(capability_context, {**request, "allowance_floor": 0.02})
    assert refused.status == "failed" and "weekly" in refused.error and "1% left" in refused.error
    assert refused.metadata["pre_spawn_denial"] is True
    assert refused.metadata["allowance_error"] == {
        "kind": "AllowanceExhausted", "route": "codex_exec", "window": "weekly", "left": 0.01, "resets_at": 4102444800}
    assert allowance_cli.kinds == ["codex-read"]

    await capability(capability_context, {**request, "allowance_floor": 0.005})
    await capability(capability_context, request)
    assert allowance_cli.kinds == ["codex-read", "run", "run"]
