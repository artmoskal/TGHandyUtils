"""How much of a Claude or Codex subscription is left, asked before a run.

Codex answers without a model call. Claude says it only during a call, so its check IS one tiny
call. A check at the start cannot stop a run that crosses the limit on its way.
"""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass, field
from datetime import datetime, timezone
import json
import math
import os
import signal
import tempfile
import time
from typing import Any, AsyncIterator
from weakref import WeakKeyDictionary

from .flavors import claude_p, codex_exec
from .assembly import CLAUDE_ISOLATED_ARGV, inherited_environment
from .models import AllowanceWindow, CliFlavor

DEFAULT_FLOOR = 0.02
DEFAULT_MAX_AGE_S = 1800.0
CODEX_READ_TIMEOUT_S = 10.0
CLAUDE_READ_TIMEOUT_S = 60.0
EXIT_GRACE_S = 2.0
MAX_LINE_BYTES = 4 * 1024 * 1024


class AllowanceError(RuntimeError):
    """The run must not start. Catch this one for both reasons."""

    def __init__(self, route: str, message: str) -> None:
        super().__init__(f"{route}: {message}")
        self.route = route

    def metadata(self) -> dict[str, Any]:
        """What a capability result carries in ``metadata["allowance_error"]``."""

        return {"kind": type(self).__name__, "route": self.route}


class AllowanceUnknown(AllowanceError):
    """The allowance could not be read, so nobody can say that some is left."""


class AllowanceExhausted(AllowanceError):
    """The allowance is at or under the floor, or the provider says it is used up.

    ``window`` (its name), ``left`` and ``resets_at`` (Unix seconds) tell which limit stopped the
    run. All three are None when the provider refused without naming a window.
    """

    def __init__(self, reading: "AllowanceReading", message: str, window: "AllowanceWindow | None" = None) -> None:
        super().__init__(reading.route, message)
        self.reading = reading
        self.window = window.name if window else None
        self.left = window.left if window else None
        self.resets_at = window.resets_at if window else None

    def metadata(self) -> dict[str, Any]:
        return {**super().metadata(), "window": self.window, "left": self.left, "resets_at": self.resets_at}


@dataclass(frozen=True)
class AllowanceReading:
    route: str
    windows: tuple[AllowanceWindow, ...]
    read_at: float  # Unix seconds
    # The provider refuses by its own word, whatever the figures say.
    refused_because: str | None = None
    extras: dict[str, Any] = field(default_factory=dict)


_KEPT: dict[str, AllowanceReading] = {}
# A lock belongs to one event loop, and a process may run several.
_LOCKS: "WeakKeyDictionary[asyncio.AbstractEventLoop, dict[str, asyncio.Lock]]" = WeakKeyDictionary()


async def check_subscription_allowance(
    flavor: CliFlavor,
    *,
    floor: float = DEFAULT_FLOOR,
    max_age_s: float = DEFAULT_MAX_AGE_S,
    model: str | None = None,
) -> AllowanceReading:
    """Return the reading when more than ``floor`` (0.02 = 2%) is left in every window.

    Raises ``AllowanceExhausted`` or ``AllowanceUnknown``. A reading is kept for this process and
    route for ``max_age_s``, or until one of its windows resets; 0 always asks again. A failed
    read is not kept, nor one that names a limit of the asked model's own. ``model`` is the model of
    Claude's tiny call (haiku if not given); a kept reading answers whatever the model.

    The command it starts has ended and is reaped before this returns or raises, so a caller that
    allows one Codex at a time per ``CODEX_HOME`` can start its run right after.
    """

    if not 0 <= floor < 1:
        raise ValueError(f"floor must be a share from 0 up to 1, got {floor}")
    if flavor.name not in (claude_p.name, codex_exec.name):
        raise ValueError(f"no allowance check for the CLI flavor {flavor.name}")
    lock = _LOCKS.setdefault(asyncio.get_running_loop(), {}).setdefault(flavor.name, asyncio.Lock())
    async with lock:
        reading = _KEPT.get(flavor.name)
        if reading is None or not _is_current(reading, max_age_s):
            _KEPT.pop(flavor.name, None)
            reading = _keep(await _read(flavor, model))
    refuse_if_used_up(reading, floor)
    return reading


def check_kept_allowance(flavor: CliFlavor, floor: float) -> None:
    """The check of a run that will read the allowance itself: asks nobody, passes without a reading."""

    reading = _KEPT.get(flavor.name)
    if reading is not None and _is_current(reading, DEFAULT_MAX_AGE_S):
        refuse_if_used_up(reading, floor)


def keep_claude_event(info: Any) -> AllowanceReading:
    """Read and keep the ``rate_limit_info`` that a Claude run reported about itself."""

    _KEPT.pop(claude_p.name, None)
    return _keep(_claude_reading(claude_p, info))


def _keep(reading: AllowanceReading) -> AllowanceReading:
    """Keep it for the next run of any model, so not when it speaks of one model's own limit."""

    if not _claimed_scope(reading.extras.get("usageScopes")):
        _KEPT[reading.route] = reading
    return reading


def _is_current(reading: AllowanceReading, max_age_s: float) -> bool:
    now = time.time()
    return now - reading.read_at < max_age_s and all(
        window.resets_at is None or window.resets_at > now for window in reading.windows
    )


def refuse_if_used_up(reading: AllowanceReading, floor: float) -> None:
    if reading.refused_because:
        raise AllowanceExhausted(reading, f"no subscription allowance: {reading.refused_because}")
    for window in reading.windows:
        if window.left <= floor:
            resets = "at an unknown time" if window.resets_at is None else datetime.fromtimestamp(
                window.resets_at, timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
            raise AllowanceExhausted(
                reading,
                f"the {window.name} subscription allowance has {window.left:.0%} left "
                f"(stops at {floor:.0%}), resets {resets}",
                window,
            )


async def _read(flavor: CliFlavor, model: str | None) -> AllowanceReading:
    codex = flavor.name == codex_exec.name
    limit = CODEX_READ_TIMEOUT_S if codex else CLAUDE_READ_TIMEOUT_S
    try:
        async with asyncio.timeout(limit):
            return await (_read_codex(flavor) if codex else _read_claude(flavor, model))
    except TimeoutError:
        raise AllowanceUnknown(flavor.name, f"no allowance answer within {limit:.0f} s") from None
    except (OSError, ValueError, TypeError, OverflowError) as exc:
        raise AllowanceUnknown(
            flavor.name, f"the allowance could not be read ({type(exc).__name__})"
        ) from exc


async def _read_codex(flavor: CliFlavor) -> AllowanceReading:
    program = [item for item in flavor.base_argv if item != "exec"]
    async with _child([*program, "app-server"]) as process:
        await _ask(process, {"id": 1, "method": "initialize", "params": {
            "clientInfo": {"name": "ai-workflow-tools", "version": "1"}}})
        await _answer(flavor, process, 1)
        await _ask(process, {"method": "initialized"})
        await _ask(process, {"id": 2, "method": "account/rateLimits/read"})
        said = await _answer(flavor, process, 2)
    limits = said.get("rateLimits")
    limits = limits if isinstance(limits, dict) else {}
    windows = []
    for window in (limits.get("primary"), limits.get("secondary")):
        if window is not None:
            minutes = window.get("windowDurationMins") if isinstance(window, dict) else None
            name = {10080: "weekly", 300: "5-hour"}.get(minutes, f"{minutes}-minute")
            windows.append(_window(flavor, name, window, "usedPercent", 100))
    refused = None
    if limits.get("rateLimitReachedType"):
        refused = f"Codex reports {limits['rateLimitReachedType']}"
    elif said.get("ordinaryUsageAllowed") is False:
        refused = "Codex does not allow ordinary usage now"
    credits = limits.get("credits")
    return _reading(flavor, windows, refused, {
        "planType": limits.get("planType"),
        "hasCredits": credits.get("hasCredits") if isinstance(credits, dict) else None,
    })


async def _ask(process: asyncio.subprocess.Process, message: dict[str, Any]) -> None:
    process.stdin.write(json.dumps(message).encode() + b"\n")
    await process.stdin.drain()


async def _answer(flavor: CliFlavor, process: asyncio.subprocess.Process, number: int) -> dict[str, Any]:
    async for message in _messages(process):
        if message.get("id") == number and "method" not in message:
            if isinstance(message.get("result"), dict):
                return message["result"]
            error = message.get("error")
            reason = error.get("message") if isinstance(error, dict) else "an answer of an unknown shape"
            raise AllowanceUnknown(flavor.name, f"Codex did not give the allowance: {str(reason)[:200]}")
    raise AllowanceUnknown(flavor.name, "Codex ended without giving the allowance")


async def _read_claude(flavor: CliFlavor, model: str | None) -> AllowanceReading:
    argv = [*flavor.base_argv, "--model", model or "haiku", "--tools", "", *CLAUDE_ISOLATED_ARGV]
    started = False
    with tempfile.TemporaryDirectory(prefix="ai-workflow-allowance-") as folder:
        async with _child(argv, cwd=folder, env=inherited_environment(flavor, subscription_mode=True)) as process:
            process.stdin.write(b"Reply ok")
            await process.stdin.drain()
            process.stdin.close()
            async for event in _messages(process):
                kind = event.get("type")
                if kind == "system" and event.get("subtype") == "init":
                    if event.get("apiKeySource") != "none":
                        raise AllowanceUnknown(flavor.name, "Claude uses an API key, or does not say")
                    started = True
                elif kind == "rate_limit_event" and started:
                    return _claude_reading(flavor, event.get("rate_limit_info"))
                elif kind == "result":
                    break
    raise AllowanceUnknown(flavor.name, "Claude's run did not report the allowance")


def claude_windows(info: dict[str, Any]) -> list[AllowanceWindow]:
    """The windows in a ``rate_limit_info``; raises ``AllowanceUnknown`` on a shape we do not know."""

    reported = info.get("unifiedWindows")
    names = {"seven_day": "weekly", "five_hour": "5-hour"}
    return [
        _window(claude_p, names.get(name, name), window, "utilization", 1)
        for name, window in (reported.items() if isinstance(reported, dict) else ())
        if window is not None
    ]


def _claude_reading(flavor: CliFlavor, info: Any) -> AllowanceReading:
    info = info if isinstance(info, dict) else {}
    windows = claude_windows(info)
    scopes = info.get("usageScopes")
    refused = None
    if info.get("isUsingOverage") is True:
        refused = "Claude reports paid overage"
    elif info.get("status") == "rejected":
        refused = "Claude rejects the calls"
    elif _claimed_scope(scopes).get("at_limit") is True:
        refused = "the Claude usage scope of this model is at its limit"
    # "claimed" is the scope this call's model uses. "others" are limits of other models: only reported.
    return _reading(flavor, windows, refused, {"usageScopes": scopes})


def _claimed_scope(scopes: Any) -> dict[str, Any]:
    claimed = scopes.get("claimed") if isinstance(scopes, dict) else None
    return claimed if isinstance(claimed, dict) else {}


def _window(flavor: CliFlavor, name: str, window: Any, figure: str, whole: float) -> AllowanceWindow:
    used = window.get(figure) if isinstance(window, dict) else None
    resets = window.get("resetsAt") if isinstance(window, dict) else None
    if not _is_number(used) or not (resets is None or _is_number(resets)):
        raise AllowanceUnknown(flavor.name, f"the {name} window has an unknown shape")
    return AllowanceWindow(name=name, used=used / whole, resets_at=resets)


def _is_number(value: Any) -> bool:
    return type(value) in (int, float) and math.isfinite(value) and value >= 0


def _reading(
    flavor: CliFlavor, windows: list[AllowanceWindow], refused: str | None, extras: dict[str, Any]
) -> AllowanceReading:
    if not windows and refused is None:
        raise AllowanceUnknown(flavor.name, "no allowance window was reported")
    return AllowanceReading(flavor.name, tuple(windows), time.time(), refused, extras)


async def _messages(process: asyncio.subprocess.Process) -> AsyncIterator[dict[str, Any]]:
    while line := await process.stdout.readline():
        with suppress(json.JSONDecodeError):
            message = json.loads(line)
            if isinstance(message, dict):
                yield message


@asynccontextmanager
async def _child(
    argv: list[str], cwd: str | None = None, env: dict[str, str] | None = None
) -> AsyncIterator[asyncio.subprocess.Process]:
    """The command, always reaped. Without ``env`` it inherits ours: its sign-in may be there."""

    process = await asyncio.create_subprocess_exec(
        *argv, cwd=cwd, env=env, limit=MAX_LINE_BYTES, start_new_session=True,
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
    )
    try:
        yield process
    finally:
        # Codex ends when its input closes. Killing it at once could cut a sign-in renewal in half.
        if process.stdin.is_closing():
            _signal(process, signal.SIGTERM)
        process.stdin.close()
        try:
            await asyncio.wait_for(process.wait(), EXIT_GRACE_S)
        except TimeoutError:
            pass
        finally:
            _signal(process, signal.SIGKILL)  # also what the command itself left running
            await process.wait()


def _signal(process: asyncio.subprocess.Process, number: signal.Signals) -> None:
    with suppress(ProcessLookupError):
        try:
            os.killpg(process.pid, number)
        except PermissionError:
            os.kill(process.pid, 0)  # macOS: raises again unless the process has ended, not reaped yet


__all__ = [
    "AllowanceError",
    "AllowanceExhausted",
    "AllowanceReading",
    "AllowanceUnknown",
    "AllowanceWindow",
    "check_subscription_allowance",
]
