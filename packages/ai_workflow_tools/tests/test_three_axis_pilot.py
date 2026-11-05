from __future__ import annotations

import json

import pytest
from ai_workflow_tools.cli_agents.models import CliAgentResult
from ai_workflow_tools.pilots import (
    ThreeAxisPilotReport,
    ThreeAxisSiteAuditInput,
    run_toy_three_axis_site_audit_pilot,
)
from ai_workflow_engine import AgentRunResult, PlanArtifact
from ai_workflow_engine.models import EvidenceRef

pytestmark = pytest.mark.unit


async def test_three_axis_pilot_runs_cli_console_retrace_and_replay(
    fake_cli_path,
    monkeypatch,
    tmp_path,
):
    record_path = tmp_path / "fake-cli-records.json"
    monkeypatch.setenv("FAKE_CLI_MODE", "artifacts")
    monkeypatch.setenv("FAKE_CLI_RECORD", str(record_path))
    monkeypatch.setenv("FAKE_CLI_RECORD_APPEND", "1")
    monkeypatch.setenv("FAKE_CLI_COUNTER_FILE", str(tmp_path / "fake-cli-counter.txt"))
    monkeypatch.setenv(
        "FAKE_CLI_RESULTS_JSON",
        json.dumps(
            [
                '{"axis": "flexible", "finding": "first CLI artifact"}',
                (
                    '{"summary": "3 axes accepted after retrace", '
                    '"accepted_axes": ["rigid", "semi", "flexible"], '
                    '"flexible_new_artifact_count": 1}'
                ),
            ]
        ),
    )
    seed = EvidenceRef(
        role="seed",
        uri="memory://seed/site-map",
        media_type="text/plain",
        summary="Seed site-map evidence",
    )

    outcome = await run_toy_three_axis_site_audit_pilot(
        ThreeAxisSiteAuditInput(
            url="https://example.test",
            workspace_dir=str(tmp_path / "pilot-workspace"),
            input_assets=[seed],
        ),
        fake_cli_path=str(fake_cli_path),
    )

    report = outcome.result.read_output(model=ThreeAxisPilotReport)  # S1: typed read
    assert outcome.result.status == "completed"
    assert report.summary == "3 axes accepted after retrace"
    assert report.accepted_axes == ["rigid", "semi", "flexible"]
    assert report.flexible_new_artifact_count == 1

    plan = outcome.result.read("scenario_plan", model=PlanArtifact)
    outputs = plan.metadata["task_outputs"]  # accepted task outputs are JSON data
    flexible = CliAgentResult.model_validate(outputs["scenario_plan.flexible_axis"])
    semirigid = AgentRunResult.model_validate(outputs["scenario_plan.semi_axis"])
    assert flexible.new_artifact_count == 1
    assert flexible.input_fingerprints[0]["role"] == "seed"
    assert flexible.input_fingerprints[0]["length"] > 0
    assert semirigid.output["axis"] == "semi"  # the agent output field is JSON data
    assert [step.call.tool_name for step in semirigid.steps] == ["collect_semirigid_evidence"]
    assert any(
        event.node == "three_axis_coordinator"
        and event.metadata["set_composition"] == "semi_rigid"
        for event in outcome.result.usage.events
    )

    assert outcome.replay_result.status == "completed"
    assert outcome.replay_result.usage.events == []
    replayed = outcome.replay_result.read_output(model=AgentRunResult)
    assert replayed.output == semirigid.output
    assert [step.call.tool_name for step in replayed.steps] == [
        "collect_semirigid_evidence"
    ]

    assert sum(1 for node in outcome.result.node_results if node.node_id == "scenario_plan") == 2
    assert any(event.node == "adjudicate_three_axis" and event.decision == "retrace" for event in outcome.trace_events)
    assert any(event.decision == "inputs_staged" for event in outcome.trace_events)
    assert any(
        event.decision == "artifacts_salvaged" and event.metadata["new_artifact_count"] == 1
        for event in outcome.trace_events
    )
    assert [event.model_dump() for event in outcome.live_events] == [
        event.model_dump() for event in outcome.trace_events
    ]
    assert "billed (API)" in outcome.trace_dump
    assert "subscription" in outcome.trace_dump  # plan-value segment for CLI console calls
    assert "artifacts_salvaged" in outcome.trace_dump
    assert "memory://seed" not in outcome.trace_dump

    records = json.loads(record_path.read_text(encoding="utf-8"))
    assert len(records) == 2
    assert records[0]["stdin"].startswith("Inspect https://example.test")
    assert "Report on this three-axis audit" in records[-1]["stdin"]
