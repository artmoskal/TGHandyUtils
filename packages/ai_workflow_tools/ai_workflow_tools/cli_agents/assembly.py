"""Flavor-specific subprocess argv/config assembly."""

from __future__ import annotations

import json
import math
import os
import tempfile
from pathlib import Path

from ai_workflow_tools.toolsets import DEFAULT_AGENT_TOOLS

from .flavors import claude_p, codex_exec
from .models import CliAgentInvocation, CliAgentRequest, CliFlavor, McpServerConfig

# Runs `claude -p` without this machine's settings, hooks, plugins and MCP servers.
CLAUDE_ISOLATED_ARGV = (
    "--safe-mode", "--strict-mcp-config", "--setting-sources", "", "--disable-slash-commands",
    "--no-chrome", "--no-session-persistence", "--permission-mode", "dontAsk",
    "--output-format", "stream-json", "--verbose",
)

# Other ways to pay for Claude than the subscription.
PAID_ENVIRONMENT = (
    "ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_BASE_URL",
    "CLAUDE_CODE_USE_BEDROCK", "CLAUDE_CODE_USE_VERTEX", "CLAUDE_CODE_USE_FOUNDRY",
)


def inherited_environment(flavor: CliFlavor, *, subscription_mode: bool) -> dict[str, str]:
    """Our environment for the child. A Claude run on the subscription never sees a way to pay."""

    hidden = PAID_ENVIRONMENT if subscription_mode and flavor.name == claude_p.name else ()
    return {name: value for name, value in os.environ.items() if name not in hidden}


def resolve_effective_tools(flavor: CliFlavor, request: CliAgentRequest) -> tuple[str, ...]:
    """The tool set the CLI will actually run with, after tri-state resolution.

    claude_p: ``None`` -> ``DEFAULT_AGENT_TOOLS``; ``[]`` -> no tools; list -> exact.
    codex_exec: tools are governed by ``--sandbox`` — explicit ``allowed_tools`` is a
    contract misuse and fails loudly (silently ignoring a security-relevant field is
    exactly the dishonesty the tri-state removes).
    """

    if flavor.name == codex_exec.name:
        if request.locked_subscription_run:
            raise ValueError("codex_exec does not support locked_subscription_run")
        if request.allowed_tools is not None:
            raise ValueError(
                "codex_exec governs its tool surface via --sandbox; allowed_tools cannot "
                "be mapped — leave it None (the tri-state applies to claude_p flavors)"
            )
        return ()
    if request.allowed_tools is None:
        return DEFAULT_AGENT_TOOLS
    return tuple(request.allowed_tools)


def build_cli_agent_invocation(flavor: CliFlavor, request: CliAgentRequest) -> CliAgentInvocation:
    """Build the subprocess invocation for a supported CLI flavor."""

    if request.images and not request.locked_subscription_run:  # only a locked run sends them
        raise ValueError("images works only with locked_subscription_run=True")
    if flavor.name == claude_p.name:
        return _build_claude_p_invocation(flavor, request)
    if flavor.name == codex_exec.name:
        return _build_codex_exec_invocation(flavor, request)
    raise ValueError(f"unsupported CLI flavor: {flavor.name}")


def claude_control_argv(
    model: "str | None",
    cli_max_budget_usd: "float | None",
    existing_argv: "list[str] | tuple[str, ...]",
) -> "list[str]":
    """Q0.1: typed Claude control flags — the ONE mapping both the capability and console
    paths use. A typed value plus the same raw flag in caller argv is a CONFLICT (loud),
    never a silent duplicate the CLI resolves arbitrarily. Zero/negative budgets are
    rejected here too (belt for callers that bypass the pydantic schema)."""

    controls: list[str] = []
    if model:
        _reject_raw_flag_conflict(existing_argv, "--model", typed_source="model")
        controls.extend(["--model", model])
    if cli_max_budget_usd is not None:
        if not math.isfinite(cli_max_budget_usd) or cli_max_budget_usd <= 0:
            # Q0-C1: inf/NaN would emit `--max-budget-usd inf` — a fake cap, worse than none.
            raise ValueError(
                f"cli_max_budget_usd must be a finite positive number, got {cli_max_budget_usd}"
            )
        _reject_raw_flag_conflict(
            existing_argv, "--max-budget-usd", typed_source="cli_max_budget_usd"
        )
        controls.extend(["--max-budget-usd", f"{cli_max_budget_usd}"])
    return controls


def _reject_raw_flag_conflict(argv, flag: str, *, typed_source: str) -> None:
    if any(item == flag or item.startswith(f"{flag}=") for item in argv):
        raise ValueError(
            f"conflicting {flag}: set via typed {typed_source}= AND raw extra_argv — "
            "pass exactly one"
        )


def codex_structured_output_argv(existing_argv: "list[str] | tuple[str, ...]") -> list[str]:
    """Enable the one Codex JSONL protocol stream without permitting duplicate controls."""

    _reject_raw_flag_conflict(existing_argv, "--json", typed_source="structured usage")
    return ["--json"]


CODEX_STDIN_MARKER = "-"


def codex_prompt_transport(prompt: str) -> "tuple[list[str], str]":
    """Return the prompt-positional argv and the stdin bytes for one Codex invocation.

    One owner for both Codex builders (agent capability and the console classes), so the
    transport rule cannot drift between public doors.

    Codex must never carry prompt text in argv:

    * Linux rejects a single argument near ``MAX_ARG_STRLEN``. A legitimate 125,799-character
      curation prompt surfaced as ``[Errno 7] Argument list too long`` at process creation,
      before any provider call.
    * argv is world-readable through ``/proc/<pid>/cmdline``, so even a small prompt leaked.

    ``codex-cli 0.145.0`` documents the positional as: "If not provided as an argument (or if
    ``-`` is used), instructions are read from stdin." The marker replaces the prompt in the same
    position rather than joining it — supplying both makes Codex append stdin as a separate
    ``<stdin>`` block, which would duplicate the prompt. Keeping the position also preserves the
    proven argv order for the variadic ``--image`` that may follow.
    """

    return [CODEX_STDIN_MARKER], prompt


def fresh_codex_result_file(workspace: Path) -> Path:
    """Where Codex writes its last message, without the answer of an earlier run in this folder."""

    result_file = workspace / "codex-last-message.txt"
    result_file.unlink(missing_ok=True)
    return result_file


def codex_model_argv(
    model: "str | None", existing_argv: "list[str] | tuple[str, ...]"
) -> list[str]:
    if not model:
        return []
    _reject_raw_flag_conflict(existing_argv, "--model", typed_source="model")
    return ["--model", model]


def claude_builtin_tools(allowed_tools: "list[str] | tuple[str, ...]") -> list[str]:
    """The built-in tools an allow-list names, without permission scopes and MCP tools."""

    names = (tool.split("(", 1)[0] for tool in allowed_tools if not tool.startswith("mcp__"))
    return list(dict.fromkeys(names))


def _locked_tools_argv(allowed_tools: "list[str] | tuple[str, ...]") -> list[str]:
    """The tool list of a locked run, as a limit AND a permission.

    ``--tools`` decides which built-in tools exist in the run; ``--allowedTools`` only lets the
    named ones run without asking, and is all that an ordinary run sends.
    """

    argv = ["--tools", ",".join(claude_builtin_tools(allowed_tools))]
    return [*argv, "--allowedTools", *allowed_tools] if allowed_tools else argv


def _claude_question_line(request: CliAgentRequest) -> str:
    """The question as one ``--input-format stream-json`` line: the photos, then the text."""

    content: list[dict[str, object]] = [
        {"type": "image", "source": {"type": "base64", "media_type": image.media_type, "data": image.data}}
        for image in request.images
    ]
    content.append({"type": "text", "text": request.prompt})
    return json.dumps({"type": "user", "message": {"role": "user", "content": content}}) + "\n"


def _build_locked_claude_invocation(flavor: CliFlavor, request: CliAgentRequest) -> CliAgentInvocation:
    """The command only. ``CliAgentCapability`` checks the sign-in, the environment and the stream."""

    argv = [
        *flavor.base_argv,
        *claude_control_argv(request.model, request.cli_max_budget_usd, request.extra_argv),
        *_locked_tools_argv(request.allowed_tools or ()),
        *CLAUDE_ISOLATED_ARGV,
    ]
    if request.json_schema is not None:
        argv.extend(["--json-schema", json.dumps(request.json_schema)])
    if request.images:
        argv.extend(["--input-format", "stream-json"])
    return CliAgentInvocation(
        argv=[*argv, *request.extra_argv],
        stdin_data=_claude_question_line(request) if request.images else request.prompt,
    )


def _build_claude_p_invocation(flavor: CliFlavor, request: CliAgentRequest) -> CliAgentInvocation:
    if request.locked_subscription_run:
        return _build_locked_claude_invocation(flavor, request)
    workspace = _ensure_workspace(request.workspace_dir)
    # mkstemp: readable by this user only from the start, and its own file per episode, so
    # deleting it never touches another episode in the same workspace.
    descriptor, config_path = tempfile.mkstemp(prefix="mcp_config_", suffix=".json", dir=workspace)
    with os.fdopen(descriptor, "w", encoding="utf-8") as config_file:
        json.dump(
            {"mcpServers": _mcp_servers_for_claude(request.mcp_servers)}, config_file, sort_keys=True
        )

    argv = [
        *flavor.base_argv,
        "--mcp-config",
        config_path,
        "--strict-mcp-config",
    ]
    if request.allowed_tools is None:
        argv.extend(["--allowedTools", *DEFAULT_AGENT_TOOLS])
    elif not request.allowed_tools:
        # Explicit no-tools: `--tools ""` is the CLI's documented disable-all switch
        # (verified on 2.1.199 container + 2.1.201 local). An omitted flag would
        # silently inherit CLI defaults — the exact ambiguity the tri-state removes.
        argv.extend(["--tools", ""])
    else:
        argv.extend(["--allowedTools", *request.allowed_tools])
    # Q0.1: typed model + CLI budget are REAL argv controls, not post-hoc labels.
    argv.extend(claude_control_argv(request.model, request.cli_max_budget_usd, request.extra_argv))
    argv.extend(["--output-format", "json", *request.extra_argv])
    return CliAgentInvocation(argv=argv, stdin_data=request.prompt, mcp_config_path=config_path)


def _build_codex_exec_invocation(flavor: CliFlavor, request: CliAgentRequest) -> CliAgentInvocation:
    resolve_effective_tools(flavor, request)  # loud rejection of non-None allowed_tools
    if request.cli_max_budget_usd is not None:
        # Q0.1: no codex budget flag exists — a silent drop would fake a cost cap.
        raise ValueError("codex_exec does not support cli_max_budget_usd (no CLI budget flag)")
    workspace = _ensure_workspace(request.workspace_dir)
    result_file = fresh_codex_result_file(workspace)

    argv = [*flavor.base_argv]
    for server in request.mcp_servers:
        argv.extend(_codex_mcp_config_args(server))
    argv.extend(
        [
            "--sandbox",
            "workspace-write",
            "--cd",
            str(workspace),
            "--output-last-message",
            str(result_file),
        ]
    )
    if request.model:
        argv.extend(["--model", request.model])
    if request.reasoning_effort:
        argv.extend(["--config", f"model_reasoning_effort={json.dumps(request.reasoning_effort)}"])
    prompt_argv, stdin_data = codex_prompt_transport(request.prompt)
    argv.extend(
        [
            *codex_structured_output_argv(request.extra_argv),
            *request.extra_argv,
            *prompt_argv,
        ]
    )
    return CliAgentInvocation(
        argv=argv,
        stdin_data=stdin_data,
        result_file=str(result_file),
        env=_codex_mcp_env(request.mcp_servers),
    )


def _ensure_workspace(workspace_dir: str) -> Path:
    workspace = Path(workspace_dir)
    workspace.mkdir(parents=True, exist_ok=True)
    return workspace


def _mcp_servers_for_claude(servers: list[McpServerConfig]) -> dict[str, dict[str, object]]:
    configured: dict[str, dict[str, object]] = {}
    for server in servers:
        payload: dict[str, object] = {"command": server.command, "args": list(server.args)}
        if server.env:
            payload["env"] = dict(server.env)
        configured[server.name] = payload
    return configured


def _codex_mcp_config_args(server: McpServerConfig) -> list[str]:
    args = [
        "--config",
        f"mcp_servers.{server.name}.command={json.dumps(server.command)}",
        "--config",
        f"mcp_servers.{server.name}.args={json.dumps(server.args)}",
    ]
    if server.env:
        # Names only: Codex forwards the values from its own environment (argv is readable by
        # any process on the machine).
        args.extend(["--config", f"mcp_servers.{server.name}.env_vars={json.dumps(list(server.env))}"])
    return args


def _codex_mcp_env(servers: list[McpServerConfig]) -> dict[str, str]:
    """The MCP servers' values for the Codex child environment.

    Codex forwards a variable under its own name, so a value here is also visible to Codex. A
    name Codex itself reads (its login, home or PATH) must not change for the sake of a server.
    """

    merged: dict[str, str] = {}
    for server in servers:
        for key, value in server.env.items():
            current = merged.get(key, os.environ.get(key))
            if current != value and (current is not None or key.startswith(("CODEX_", "OPENAI_"))):
                raise ValueError(
                    f"MCP server '{server.name}' sets {key}, which Codex or another server already "
                    "uses with a different value; codex_exec can pass one value per name"
                )
            merged[key] = value
    return merged


__all__ = [
    "build_cli_agent_invocation",
    "codex_model_argv",
    "codex_structured_output_argv",
    "resolve_effective_tools",
]
