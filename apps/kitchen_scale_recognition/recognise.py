"""One recognition: photo and earlier rows in, a list of parts or the reason of a failure out."""

from __future__ import annotations

import asyncio
import base64
import json
from pathlib import Path

from pydantic import BaseModel, Field

from ai_workflow_engine.engine.external import ExternalProcessCapability
from ai_workflow_engine.llm_protocol import LLMRequest
from ai_workflow_engine.parsing import WEAK_MODEL_CLEANER
from ai_workflow_engine.transport_models import ImageInput
from ai_workflow_engine.vision import StructuredVisionLLMNode
from ai_workflow_tools.cli_agents import AllowanceError, AllowanceUnknown, ConsoleCliError, ConsoleLLMClient, claude_p, codex_exec

ANSWER_LIMIT_S = 80.0  # from the request's arrival: waiting in line and the second model call included. The caller waits 90 s
ALLOWANCE_FLOOR = 0.02
MAX_PARTS = 6
MAX_NAME = 40

ROUTES = {
    "claude-p": (claude_p, (
        "--no-session-persistence",  # otherwise Claude keeps a session file, probably with the photo
        "--safe-mode", "--strict-mcp-config", "--setting-sources", "",  # nothing of the host's own Claude set-up
        "--tools", "Read", "--allowedTools", "Read(./inputs/**)",
    )),
    "codex-exec": (codex_exec, ("--skip-git-repo-check", "--ephemeral")),  # ephemeral: no session file
}


class Earlier(BaseModel):
    grams: float
    parts: list[tuple[str, float]] = Field(default_factory=list)


class Meta(BaseModel):
    row: str
    photo: str
    grams: float
    earlier: list[Earlier] = Field(default_factory=list)


class Part(BaseModel):
    name: str = Field(description="short food name; empty when seen but not recognised")
    share: float = Field(ge=0, le=100, description="percent of the newest addition's weight")
    sure: bool


class Answer(BaseModel):
    parts: list[Part] = Field(description="what the newest addition brought in; empty when nothing new can be seen")


class _Runner(ExternalProcessCapability):
    """Notes a refused Claude sign-in: the client reports it only as a failed run."""

    sign_in_refused = False

    async def __call__(self, context, request):
        self.sign_in_refused = False
        result = await super().__call__(context, request)
        try:
            said = json.loads((result.output or {}).get("stdout") or "")
        except (AttributeError, ValueError):
            return result
        if isinstance(said, dict) and said.get("is_error") is True:
            self.sign_in_refused = (
                said.get("api_error_status") == 401 or str(said.get("result")).startswith("Not logged in"))
        return result


class Recogniser:
    def __init__(self, route: str, model: str | None) -> None:
        flavor, extra_argv = ROUTES[route]
        self._one_at_a_time = asyncio.Lock()
        self._runner = _Runner()
        # Without the allowance check, only to learn why that check got no answer.
        self._bare = ConsoleLLMClient(
            flavor, model="haiku" if route == "claude-p" else model, timeout_s=ANSWER_LIMIT_S,
            extra_argv=extra_argv, external_runner=self._runner)
        self._node = StructuredVisionLLMNode(
            name="kitchen_scale_recognition",
            config=None,
            output_model=Answer,
            prompt_template=Path(__file__).with_name("prompt.md").read_text(encoding="utf-8"),
            input_variables=["grams", "earlier"],
            llm=ConsoleLLMClient(
                flavor, model=model, timeout_s=ANSWER_LIMIT_S, extra_argv=extra_argv,
                external_runner=self._runner, allowance_floor=ALLOWANCE_FLOOR),
            pre_parse=WEAK_MODEL_CLEANER,
            max_repair_rounds=1,
        )

    async def __call__(self, photo: bytes, meta: Meta, arrived: float) -> dict:
        """The answer's ``state`` and ``parts`` or ``reason``. ``arrived`` is the event loop's time of the request."""

        image = ImageInput(source="base64", data=base64.b64encode(photo).decode("ascii"), media_type="image/jpeg")
        values = {"grams": f"{meta.grams:g}", "earlier": _earlier_text(meta.earlier)}
        try:
            async with asyncio.timeout_at(arrived + ANSWER_LIMIT_S), self._one_at_a_time:
                try:
                    answer = await self._node.run(values, images=[image])
                except AllowanceUnknown:
                    # A refused sign-in shows here first, as "unknown". One tiny text call tells the two apart.
                    await self._bare(LLMRequest(user="Reply ok"))
                    raise
        except AllowanceError:
            return _failed("allowance")
        except TimeoutError:
            return _failed("timeout")
        except ConsoleCliError as error:
            category = getattr(error.provider_error_diagnostic, "category", "")
            if self._runner.sign_in_refused or category == "authentication":
                return _failed("signin")
            if error.failure_kind == "timeout":
                return _failed("timeout")
            return _failed("allowance" if category == "quota_capacity_rate_limit" else "model")
        except Exception:
            return _failed("model")
        parts = tidy(answer.parts)
        return {"state": "ok" if parts else "unknown", "parts": parts}


def _failed(reason: str) -> dict:
    return {"state": "failed", "reason": reason}


def _earlier_text(rows: list[Earlier]) -> str:
    return "\n".join(json.dumps({
        "grams": row.grams,
        "parts": [{"name": name or "not recognised", "share": share} for name, share in row.parts] or "not named",
    }, ensure_ascii=False) for row in rows) or "none"


def tidy(parts: list[Part]) -> list[list]:
    """At most six ``[name, share, sure]`` with whole shares that add up to 100; [] when nothing has a name."""

    rows = [(part.name.strip()[:MAX_NAME].rstrip(), part.share, part.sure) for part in parts if part.share > 0]
    if not any(name for name, _, _ in rows):  # before the grouping: "Other" is our name, not one that was seen
        return []
    if len(rows) > MAX_PARTS:
        largest = sorted(range(len(rows)), key=lambda i: -rows[i][1])[:MAX_PARTS - 1]
        rest = sum(row[1] for i, row in enumerate(rows) if i not in largest)
        rows = [rows[i] for i in sorted(largest)] + [("Other", rest, False)]
    total = sum(row[1] for row in rows)
    shares = [int(row[1] * 100 / total + 0.5) for row in rows]
    shares[max(range(len(rows)), key=lambda i: rows[i][1])] += 100 - sum(shares)  # the upper one if equal
    result = [[name, share, sure and bool(name)] for (name, _, sure), share in zip(rows, shares) if share > 0]
    return result if any(name for name, _, _ in result) else []
