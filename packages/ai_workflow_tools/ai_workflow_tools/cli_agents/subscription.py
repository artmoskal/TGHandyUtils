"""The locked-down subscription run of ``claude -p`` (``CliAgentRequest.locked_subscription_run``).

The child gets a fixed list of environment values, so a machine can hold a token and an API key.
It fails closed: a sign-in that was not chosen, other tools than asked for, or a run that does not clearly say it is not on paid overage gives an error and no answer.

Overage is DETECTED, not prevented. Its report has no fixed place: once it came after the answer,
twice after the first tool call. A run gives one report, so a run that went on after "false" is not
checked again, and ``isUsingOverage: true`` itself was never seen. Prevention is overage switched
off in the account.

With ``paid_api_key`` the same run is paid with ANTHROPIC_API_KEY on purpose. Then that key must be
the one in use, and the rules about overage and allowance do not apply.
"""

from __future__ import annotations

import asyncio
from contextlib import suppress
from dataclasses import replace
import json
import os
from typing import Any, Awaitable, Callable

from ai_workflow_engine.models import CapabilityResult

from .allowance import AllowanceError, claude_windows, keep_claude_event, refuse_if_used_up
from .assembly import claude_builtin_tools
from .models import AllowanceWindow, CliAgentRequest, CliToolUse
from .usage import (
    ClaudeQuotaDiagnostic,
    ParsedCliOutput,
    _BoundedJsonLineAccumulator,
    _parse_claude_envelope_value,
    _strict_optional_float,
    _stringify_text,
)

CHILD_ENVIRONMENT = ("HOME", "USER", "LOGNAME", "PATH", "LANG", "TMPDIR")
# Set for every locked run: Claude neither updates itself nor sends anything but the model calls.
CHILD_SETTINGS = {"DISABLE_UPDATES": "1", "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1"}
TOKEN_NAME = "CLAUDE_CODE_OAUTH_TOKEN"  # from `claude setup-token`: a subscription sign-in for containers
API_KEY_NAME = "ANTHROPIC_API_KEY"
# After an overage report the result, with its usage, normally follows at once. A run that goes
# on working instead is stopped.
OVERAGE_GRACE_S = 5.0
MAX_EVENT_BYTES = 4 * 1024 * 1024


class SubscriptionRunRefused(RuntimeError):
    """The run did not start: the way to pay that the caller chose is missing."""


def locked_child_environment(*, paid_api_key: bool = False) -> dict[str, str]:
    """The child's whole environment: the token or the key, whichever this run chose."""

    if paid_api_key and not os.environ.get(API_KEY_NAME):
        raise SubscriptionRunRefused(f"locked paid run refused: {API_KEY_NAME} is not set")
    names = (*CHILD_ENVIRONMENT, API_KEY_NAME if paid_api_key else TOKEN_NAME)
    return {**{name: os.environ[name] for name in names if os.environ.get(name)}, **CHILD_SETTINGS}


class LockedClaudeStream(_BoundedJsonLineAccumulator):
    """Reads ``stream-json`` events and says what is wrong with the run (``problem``)."""

    def __init__(self, request: CliAgentRequest) -> None:
        super().__init__(max_partial_line_bytes=MAX_EVENT_BYTES)
        self._schema = request.json_schema is not None
        self._expected = set(claude_builtin_tools(request.allowed_tools or ())) | ({"StructuredOutput"} if self._schema else set())
        self._allowance_floor = request.allowance_floor
        self._paid = request.paid_api_key
        self._started = self._not_overage = self._sign_in_failed = False
        self._result: dict[str, Any] | None = None
        self._outputs: dict[str, str] = {}
        self._uses: list[tuple[str, str, dict[str, Any]]] = []
        self._stop: Callable[[float], None] | None = None
        self.problem: str | None = None
        self.weekly_utilization: float | None = None
        self.allowance_windows: list[AllowanceWindow] = []
        self.allowance_error: AllowanceError | None = None

    @property
    def answered(self) -> bool:
        return self._result is not None

    @property
    def structured_output(self) -> dict[str, Any] | None:
        value = None if self.problem or self._result is None else self._result.get("structured_output")
        return value if value is None or isinstance(value, dict) else {"value": value}

    @property
    def tool_uses(self) -> list[CliToolUse]:
        return [CliToolUse(name=name, input=value, output=self._outputs.get(call)) for call, name, value in self._uses]

    async def supervise(self, run: Awaitable[CapabilityResult]) -> CapabilityResult:
        """Await the process, and stop it when the stream shows that it must not go on."""

        task = asyncio.ensure_future(run)
        loop = asyncio.get_running_loop()
        timers: list[asyncio.TimerHandle] = []
        self._stop = lambda delay: timers.append(loop.call_later(delay, task.cancel))
        try:
            return await task
        except asyncio.CancelledError:
            current = asyncio.current_task()
            if self.problem is None or (current is not None and current.cancelling()):
                raise
            return CapabilityResult(status="failed", error=self.problem, output={})
        finally:
            self._stop = None
            for timer in timers:
                timer.cancel()

    def finish(self) -> ParsedCliOutput:
        self._finish_line()
        if self._result is None:
            return ParsedCliOutput(text="", usage_error="usage_event_missing")
        parsed = _parse_claude_envelope_value(self._result)
        if self.problem is None and self._sign_in_failed:
            # Such a run says nothing about overage, so this goes first.
            self._refuse("Claude refused the sign-in")
            return replace(parsed, text="", claude_quota_diagnostic=ClaudeQuotaDiagnostic("authentication"))
        if self.problem is None and self._result.get("subtype") == "error_max_budget_usd":
            self._refuse("the run reached its dollar limit")
            return replace(parsed, text="", claude_quota_diagnostic=ClaudeQuotaDiagnostic("budget"))
        if not self._started:
            self._refuse("the run did not report its tools and key source")
        elif not self._not_overage and not self._paid:
            self._refuse("the run did not say whether it was paid overage")
        elif self._schema and not parsed.provider_failed and self._result.get("structured_output") is None:
            self._refuse("the run gave no answer in the asked schema")
        if self.problem:
            return replace(parsed, text="")
        if self._schema:
            return replace(parsed, text=json.dumps(self._result.get("structured_output"), ensure_ascii=False))
        return parsed

    def _refuse(self, problem: str, *, stop_after_s: float | None = None) -> None:
        if self.problem is None:
            self.problem = f"locked subscription run: {problem}"
        if stop_after_s is not None and self._stop is not None:
            self._stop(stop_after_s)

    def _record_oversized_line(self) -> None:
        self._refuse(f"an event was longer than {self.max_partial_line_bytes} bytes")

    def _consume_line(self, raw: bytes) -> None:
        if not raw.strip():
            return
        try:
            event = json.loads(raw)
        except ValueError:
            event = None
        if not isinstance(event, dict):
            self._refuse("an event could not be read")
            return
        kind = event.get("type")
        if kind == "system" and event.get("subtype") == "init":
            self._check_start(event)
        elif kind == "rate_limit_event" and not self._paid:
            self._check_overage(event.get("rate_limit_info"))
        elif kind == "assistant" and event.get("error") == "authentication_failed":
            self._sign_in_failed = True  # no sign-in, or one that Claude refuses
        elif kind in ("assistant", "user"):
            self._keep_tool_use(event.get("message"))
        elif kind == "result":
            self._result = event

    def _check_start(self, event: dict[str, Any]) -> None:
        self._started = True
        reported = event.get("tools")
        tools = {str(tool) for tool in reported} if isinstance(reported, list) else None
        if tools != self._expected:
            self._refuse(
                f"the run has the tools {sorted(tools) if tools is not None else 'unknown'}, "
                f"not {sorted(self._expected)}", stop_after_s=0,
            )
        elif event.get("mcp_servers") != []:
            self._refuse("the run has MCP servers, or does not say", stop_after_s=0)
        elif self._paid:
            if event.get("apiKeySource") != API_KEY_NAME:
                self._refuse(f"the run does not use {API_KEY_NAME}, or does not say", stop_after_s=0)
        elif event.get("apiKeySource") != "none":  # the subscription and the token; a paid login names its key
            self._refuse("the run uses an API key, or does not say", stop_after_s=0)

    def _check_overage(self, info: Any) -> None:
        info = info if isinstance(info, dict) else {}
        used_up = self._read_allowance(info) if self._allowance_floor is not None else None
        if info.get("isUsingOverage") is not False:
            self._refuse("the run reports paid overage, or does not say", stop_after_s=OVERAGE_GRACE_S)
            return
        self._not_overage = True
        windows = info.get("unifiedWindows")
        week = windows.get("seven_day") if isinstance(windows, dict) else None
        figure = _strict_optional_float(week.get("utilization")) if isinstance(week, dict) else None
        if figure is not None:
            self.weekly_utilization = figure
        with suppress(AllowanceError):  # only a report here; with a floor the shape was checked above
            self.allowance_windows = claude_windows(info)
        if used_up is not None and self.problem is None:
            self.allowance_error = used_up
            self._refuse(str(used_up), stop_after_s=OVERAGE_GRACE_S)

    def _read_allowance(self, info: dict[str, Any]) -> AllowanceError | None:
        """Keep the figure for the next run's start, and say whether this run may go on."""

        try:
            refuse_if_used_up(keep_claude_event(info), self._allowance_floor)
        except AllowanceError as refusal:
            return refusal
        return None

    def _keep_tool_use(self, message: Any) -> None:
        parts = message.get("content") if isinstance(message, dict) else None
        for part in parts if isinstance(parts, list) else []:
            if not isinstance(part, dict):
                continue
            if part.get("type") == "tool_use" and not self._started:
                self._refuse("a tool was called before the run reported its tools", stop_after_s=0)
            elif part.get("type") == "tool_use" and part.get("name") not in self._expected:
                self._refuse(f"the run called the tool {part.get('name')!r}, which was not asked for", stop_after_s=0)
            elif part.get("type") == "tool_use" and part.get("name") != "StructuredOutput":
                value = part.get("input")
                value = value if isinstance(value, dict) else {"value": value}
                self._uses.append((str(part.get("id")), str(part.get("name")), value))
            elif part.get("type") == "tool_result":
                self._outputs[str(part.get("tool_use_id"))] = _stringify_text(part.get("content"))


__all__ = [
    "CHILD_ENVIRONMENT",
    "CHILD_SETTINGS",
    "LockedClaudeStream",
    "SubscriptionRunRefused",
    "locked_child_environment",
]
