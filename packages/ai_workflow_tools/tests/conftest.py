from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from ai_workflow_engine.models import CapabilityContext, RuntimePlan, SafetyPolicy, WorkflowGoal, WorkflowRunContext


@pytest.fixture
def capability_context():
    plan = RuntimePlan(
        workflow_type="tools_test",
        safety=SafetyPolicy(allowed_side_effects=[]),
    )
    return CapabilityContext(
        goal=WorkflowGoal(workflow_type="tools_test", objective="test tool"),
        run_context=WorkflowRunContext(workflow_id="tools-test-123", workflow_type="tools_test"),
        plan=plan,
    )


@pytest.fixture
def fake_cli_path() -> Path:
    return Path(__file__).with_name("fake_cli.py")


@pytest.fixture
def run_fake_cli(fake_cli_path):
    def run(*, mode: str, tmp_path: Path, input_text: str = "", args: list[str] | None = None):
        record_path = tmp_path / "record.json"
        workspace = tmp_path / "workspace"
        workspace.mkdir(exist_ok=True)
        env = {
            **os.environ,
            "FAKE_CLI_MODE": mode,
            "FAKE_CLI_RECORD": str(record_path),
            "FAKE_CLI_WORKSPACE": str(workspace),
            "FAKE_CLI_SLEEP_S": "0.01",
        }
        completed = subprocess.run(
            [sys.executable, str(fake_cli_path), *(args or [])],
            input=input_text,
            text=True,
            capture_output=True,
            env=env,
            # The fake lists every file under its working directory before it answers, and the
            # inherited one is the whole mounted checkout.
            cwd=workspace,
            # 20s: generous for a trivial subprocess, immune to parallel docker-build
            # load (this flaked 3x on 2026-07-12 at 2s, passing isolated every time)
            timeout=20,
            check=False,
        )
        return completed, record_path, workspace

    return run


# Stands in for `claude` and `codex`: their allowance reads and one ordinary run. The answers have
# the shapes of real ones (Codex 0.177.4 and 0.169.0, Claude Code 2.1.358, 25 Dec 2026).
ALLOWANCE_CLI = """
import json, os, sys, time
from pathlib import Path
here = Path(__file__).parent
plan = json.loads((here / "plan.json").read_text())
kind = ("codex-read" if "app-server" in sys.argv else "claude-read" if "stream-json" in sys.argv else "run")
with (here / "calls.jsonl").open("a") as log:
    log.write(json.dumps({"kind": kind, "argv": sys.argv[1:], "pid": os.getpid(), "home": os.environ.get("CODEX_HOME"),
                          "paid": [n for n in os.environ if n.startswith("ANTHROPIC_") or "_USE_" in n]}) + "\\n")
if kind == "codex-read":
    for line in sys.stdin:
        asked = json.loads(line)
        if asked["method"] == "initialize":
            print(json.dumps({"id": asked["id"], "result": {"userAgent": "x"}}), flush=True)
        elif asked["method"] == "account/rateLimits/read":
            for said in plan["said"]:
                print(json.dumps(said), flush=True)
elif kind == "claude-read":
    sys.stdin.read()
    for said in plan["said"]:
        print(json.dumps(said), flush=True)
else:
    print(json.dumps({"result": "ok", "usage": {"input_tokens": 1, "output_tokens": 1}}))
    raise SystemExit
time.sleep(plan["then_sleep"])
"""


class AllowanceCli:
    def __init__(self, folder: Path) -> None:
        self.folder = folder
        (folder / "cli.py").write_text(ALLOWANCE_CLI)

    def flavor(self, flavor, *said, then_sleep=0):
        (self.folder / "plan.json").write_text(json.dumps({"said": said, "then_sleep": then_sleep}))
        return flavor.model_copy(
            update={"base_argv": [sys.executable, str(self.folder / "cli.py"), *flavor.base_argv[1:]]})

    @property
    def calls(self):
        log = self.folder / "calls.jsonl"
        return [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []

    @property
    def kinds(self):
        return [call["kind"] for call in self.calls]


@pytest.fixture
def allowance_cli(tmp_path, monkeypatch):
    from ai_workflow_tools.cli_agents import allowance
    from ai_workflow_tools.cli_agents.assembly import PAID_ENVIRONMENT

    for name in PAID_ENVIRONMENT:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(allowance, "_KEPT", {})
    folder = tmp_path / "allowance"
    folder.mkdir()
    return AllowanceCli(folder)


@pytest.fixture
def codex_allowance():
    """What Codex answers; ``five_hour`` is the used percent of a second window."""

    def build(weekly=95, five_hour=None, resets_at=4102444800, **more):
        window = lambda used, minutes: None if used is None else {
            "usedPercent": used, "windowDurationMins": minutes, "resetsAt": resets_at}
        return {"id": 2, "result": {
            "ordinaryUsageAllowed": True,
            "rateLimits": {
                "limitId": "codex", "primary": window(weekly, 10080), "secondary": window(five_hour, 300),
                "credits": {"hasCredits": True, "unlimited": False, "balance": "1"},
                "spendControlReached": False, "planType": "pro", "rateLimitReachedType": None,
                **more.pop("limits", {})},
            "rateLimitResetCredits": None, **more}}

    return build


@pytest.fixture
def scope_limit():
    """What Claude says when one model's own limit is reached: to that model, and to the others."""

    scope = {"utilization": 1, "resets_at": 4102444800, "at_limit": True}
    spent = {"utilization": 1, "resetsAt": 4102444800, "status": "rejected"}
    shared = {"utilization": 0.75, "resetsAt": 4102444800, "status": "allowed_warning"}
    return {
        "own": {
            "status": "rejected", "rateLimitType": "seven_day_overage_included",
            "unifiedWindows": {"seven_day": shared, "seven_day_overage_included": spent},
            "usageScopes": {"claimed": {"usage_scope": "0a1b", **scope}, "others": {}}},
        "others": {
            "status": "allowed_warning", "unifiedWindows": {"seven_day": shared},
            "usageScopes": {"others": {"0a1b": scope}}},
    }


@pytest.fixture
def claude_allowance():
    """Claude's stream up to the allowance event, as ``(init, event)``."""

    def build(weekly=0.55, five_hour=None, key="none", **info):
        window = lambda used: {"utilization": used, "resetsAt": 4102444800, "status": "allowed"}
        windows = {"seven_day": window(weekly)}
        if five_hour is not None:
            windows["five_hour"] = window(five_hour)
        return (
            {"type": "system", "subtype": "init", "tools": [], "mcp_servers": [], "apiKeySource": key},
            {"type": "rate_limit_event", "rate_limit_info": {
                "status": "allowed", "rateLimitType": "seven_day", "overageStatus": "rejected",
                "isUsingOverage": False, "unifiedWindows": windows,
                "usageScopes": {"others": {"0a1b": {"utilization": 0.99, "at_limit": False}}}, **info}})

    return build
