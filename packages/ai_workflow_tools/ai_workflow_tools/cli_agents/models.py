"""Data contracts for CLI-backed agent capabilities."""

from __future__ import annotations

import base64
import binascii
from dataclasses import dataclass
from typing import Any, Dict, List, Literal, Optional, Tuple

from ai_workflow_engine.models import EvidenceRef
from ai_workflow_engine.transport_models import ImageInput
from ai_workflow_engine.usage_contract import (
    NormalizedTokenUsage,
    ProviderInvocationId,
    UsageError,
)
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_serializer, model_validator


class CliFlavor(BaseModel):
    """How to talk to one CLI agent runtime."""

    name: str
    # v0.11.16: stdin is the ONLY prompt transport. Prompt text in argv broke real work
    # (a 125,799-char prompt hit Linux MAX_ARG_STRLEN as [Errno 7] before the provider was
    # reached) and exposed prompt content through /proc/<pid>/cmdline. Latest-only line: no
    # threshold, no fallback, and an old ``argv_last`` flavor now fails validation loudly.
    prompt_delivery: Literal["stdin"]
    result_source: Literal["stdout_json_envelope", "result_file", "stdout_text"]
    base_argv: List[str]


class McpServerConfig(BaseModel):
    """Implementation-agnostic MCP server description."""

    name: str
    command: str
    args: List[str] = Field(default_factory=list)
    env: Dict[str, str] = Field(default_factory=dict)


# What a locked run may still take as raw arguments, each followed by its value.
LOCKED_RUN_EXTRA_FLAGS = ("--system-prompt", "--append-system-prompt", "--effort")

# Photos in the question of a locked run. Anthropic's limits (platform.claude.com/docs/en/build-with-claude/vision,
# "Request limits", read 27 Dec 2026): these four types, 10 MB per image as base64, 128 MB per request. More than
# 20 images in one request may have no side over 3,000 pixels, so 20 is our limit. Our limit for all of them
# together leaves room for the text. Ours for one is above 10 MB, because Claude Code makes larger photos smaller
# itself (seen on 2.1.358 up to 22.2 MB and 9,856 pixels, not documented).
IMAGE_SIGNATURES = {
    "image/jpeg": lambda raw: raw.startswith(b"\xff\xd8\xff"),
    "image/png": lambda raw: raw.startswith(b"\x89PNG\r\n\x1a\n"),
    "image/webp": lambda raw: raw.startswith(b"RIFF") and raw[8:12] == b"WEBP",
    "image/gif": lambda raw: raw.startswith((b"GIF87a", b"GIF89a")),
}
MAX_IMAGES = 20
MAX_IMAGE_BASE64 = 23_000_000
MAX_IMAGES_BASE64 = 100_000_000


class _QuestionPhoto(ImageInput):
    """A checked photo. The run's record keeps its media type and size, not the usual hash and role."""

    def fingerprint(self) -> Dict[str, Any]:
        return {"media_type": self.media_type, "bytes": len(self.data) * 3 // 4 - self.data.count("=", -2)}


def _checked_photos(images: "Tuple[ImageInput, ...]") -> "Tuple[ImageInput, ...]":
    """Refuse what Claude would refuse, and say which photo it is. Nothing of its data is in the message."""

    if len(images) > MAX_IMAGES:
        raise ValueError(f"{len(images)} photos, at most {MAX_IMAGES} in one question")
    together = 0
    for number, image in enumerate(images, start=1):
        if image.source != "base64":
            raise ValueError(f"photo {number}: it must be given as base64, not as {image.source}")
        if image.media_type not in IMAGE_SIGNATURES:
            raise ValueError(f"photo {number}: its media type is not one of {', '.join(IMAGE_SIGNATURES)}")
        if len(image.data) > MAX_IMAGE_BASE64:
            raise ValueError(f"photo {number}: {len(image.data):,} bytes as base64, at most {MAX_IMAGE_BASE64:,}")
        together += len(image.data)
        if together > MAX_IMAGES_BASE64:
            raise ValueError(f"photo {number}: with it the photos have {together:,} bytes as base64, "
                             f"at most {MAX_IMAGES_BASE64:,} together")
        try:
            raw = base64.b64decode(image.data, validate=True)
        except (binascii.Error, ValueError):
            raise ValueError(f"photo {number}: its data is not base64") from None
        if not IMAGE_SIGNATURES[image.media_type](raw):
            real = next((name for name, fits in IMAGE_SIGNATURES.items() if fits(raw)), "none of the known types")
            raise ValueError(f"photo {number}: it is given as {image.media_type}, but its bytes are {real}")
    return tuple(_QuestionPhoto(source="base64", data=image.data, media_type=image.media_type) for image in images)


class CliAgentRequest(BaseModel):
    """Request for one bounded CLI-agent run."""

    model_config = ConfigDict(hide_input_in_errors=True)  # see also _errors_without_input

    prompt: str
    # v0.10 (defect 5): NO hidden default. The subprocess bound is the engine's execution
    # window (soft work deadline); an explicit ``timeout_s`` may only NARROW it, never enlarge
    # it. When the engine supplies no window, an explicit positive timeout is REQUIRED — a
    # missing window must never silently become the old 600s ten-minute default nobody declared.
    timeout_s: Optional[float] = Field(default=None, gt=0, allow_inf_nan=False)
    # Optional: when omitted the capability mints a private temp workspace for this episode
    # (artifacts still salvage from it). Callers that need a known location pass one.
    workspace_dir: Optional[str] = None
    mcp_servers: List[McpServerConfig] = Field(default_factory=list)
    # Tri-state (claude_p): None -> DEFAULT_AGENT_TOOLS; [] -> explicit no-tools
    # (`--tools ""`); non-empty -> replaces the defaults, never merged with them.
    # An ordinary run sends the list as a permission only (`--allowedTools`): other built-in tools
    # still exist, and those that need no permission still work. A locked subscription run also
    # sends it as the limit (`--tools`): no other built-in tool exists.
    # codex_exec governs tools via --sandbox and rejects non-None values loudly.
    allowed_tools: Optional[List[str]] = None
    input_assets: List[EvidenceRef] = Field(default_factory=list)
    salvage_globs: List[str] = Field(
        default_factory=lambda: ["*.png", "*.jpg", "*.jpeg", "session*.md", "page-*.yml"]
    )
    model: Optional[str] = None
    reasoning_effort: Optional[str] = None
    # Q0.1: typed pre-call CLI budget cap (claude --max-budget-usd). Positive-only at the
    # schema; None = no CLI cap. codex_exec has no such flag and rejects a set value loudly.
    cli_max_budget_usd: Optional[float] = Field(default=None, gt=0, allow_inf_nan=False)
    extra_argv: List[str] = Field(default_factory=list)
    subscription_mode: bool = True
    # Refuse the run when this share (0.02 = 2%) or less of the subscription is left, or when that
    # cannot be read. None = no check. See ``check_subscription_allowance``.
    allowance_floor: Optional[float] = Field(default=None, ge=0, lt=1, allow_inf_nan=False)
    # claude_p only. The run starts only on a Claude subscription sign-in, without this machine's
    # settings, plugins, MCP servers and environment, with exactly ``allowed_tools`` (required).
    # It gives an error and no answer when it had other tools or did not clearly say that it is
    # not on paid overage. That is known only after the model worked: it detects, not prevents.
    locked_subscription_run: bool = False
    # The same locked run, paid with ANTHROPIC_API_KEY instead of the subscription. Needs
    # ``cli_max_budget_usd``, and is booked as metered spend (``subscription_mode`` becomes False).
    # Only the caller chooses it: no refused or failed subscription run ever turns into a paid one.
    paid_api_key: bool = False
    # JSON Schema for the answer (claude --json-schema); locked runs only. ``parsed`` holds it.
    json_schema: Optional[Dict[str, Any]] = None
    # Photos inside the question, before the prompt text; locked runs only. Claude sees them without
    # any tool. Each is an ``ImageInput(source="base64", ...)``; the limits are above. A tuple, so that no
    # unchecked photo can be added later.
    images: Tuple[ImageInput, ...] = ()
    expect_json_result: bool = True
    metadata: Dict[str, Any] = Field(default_factory=dict)
    invocation_id: Optional[ProviderInvocationId] = None

    @model_validator(mode="after")
    def _keep_the_lock_closed(self) -> "CliAgentRequest":
        if not self.locked_subscription_run:
            if self.json_schema is not None:
                raise ValueError("json_schema works only with locked_subscription_run=True")
            if self.paid_api_key:
                raise ValueError("paid_api_key works only with locked_subscription_run=True")
            if self.images:
                raise ValueError("images works only with locked_subscription_run=True")
            return self
        self.images = _checked_photos(self.images)
        if self.allowed_tools is None:
            raise ValueError("a locked subscription run needs allowed_tools; [] means no tools")
        if self.mcp_servers or any(tool.startswith("mcp__") for tool in self.allowed_tools):
            raise ValueError("a locked subscription run has no MCP servers")
        if self.paid_api_key:
            if self.cli_max_budget_usd is None:
                raise ValueError("paid_api_key needs cli_max_budget_usd")
            if self.allowance_floor is not None:
                raise ValueError("allowance_floor measures a subscription; it does not work with paid_api_key")
            self.subscription_mode = False
        elif not self.subscription_mode:
            raise ValueError("a locked subscription run cannot be booked with subscription_mode=False")
        flags, values = self.extra_argv[::2], self.extra_argv[1::2]
        if (
            len(flags) != len(values)
            or any(flag not in LOCKED_RUN_EXTRA_FLAGS for flag in flags)
            or any(value.startswith("-") for value in values)
        ):
            raise ValueError(
                "extra_argv of a locked subscription run takes only "
                f"{', '.join(LOCKED_RUN_EXTRA_FLAGS)}, each with its value as the next item"
            )
        return self

    @property
    def fingerprint(self) -> Any:
        """What a run's record keeps of a request with photos; None without photos, then it keeps the fields.

        The engine writes that record before the run checks the request again, and ``model_copy`` or an
        assignment can have put in anything. So a photo that is not a checked one is left out here.
        """

        if not self.images:
            return None
        kept = [image.fingerprint() if isinstance(image, _QuestionPhoto) else "unchecked photo, left out"
                for image in self.images]
        return lambda: {name: kept if name == "images" else getattr(self, name) for name in type(self).model_fields}

    @field_serializer("images")
    def _images_as_a_list(self, images: Tuple[ImageInput, ...]) -> List[ImageInput]:
        return list(images)  # a dumped request can be the input of a run, which takes JSON types only

    @model_validator(mode="wrap")
    @classmethod
    def _errors_without_input(cls, data: Any, handler: Any) -> "CliAgentRequest":
        """``errors()`` and ``json()`` of a refusal would hold the whole input: the prompt and the photos."""

        try:
            return handler(data)
        except ValidationError as refused:
            problems = [
                {key: error[key] for key in ("type", "loc", "ctx") if key in error} | {"input": None}
                for error in refused.errors(include_url=False)
            ]
        raise ValidationError.from_exception_data(cls.__name__, problems, hide_input=True)


class CliToolUse(BaseModel):
    """One tool call of a run and what the tool returned (None: no result was seen)."""

    name: str
    input: Dict[str, Any] = Field(default_factory=dict)
    output: Optional[str] = None


@dataclass(frozen=True)
class AllowanceWindow:
    name: str  # "weekly", "5-hour" or "<n>-minute"; a Claude window we do not know keeps its own name
    used: float  # 0-1
    resets_at: float | None  # Unix seconds

    @property
    def left(self) -> float:
        return round(max(0.0, 1.0 - self.used), 6)


class CliModelUsage(BaseModel):
    """What one model used in a run. ``output_tokens`` include the reasoning ones."""

    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    cache_creation_tokens: int = 0
    reasoning_output_tokens: int = 0
    cost_usd: Optional[float] = None


class CliAgentResult(BaseModel):
    """Structured result returned by a CLI-agent capability."""

    status: Literal["completed", "truncated", "error"]
    invocation_id: ProviderInvocationId
    text: str = ""
    parsed: Optional[Dict[str, Any]] = None
    artifacts: List[EvidenceRef] = Field(default_factory=list)
    new_artifact_count: int = 0
    # Provenance of staged inputs (sha12/length/role/media_type/relative path - never bytes).
    # Part of the episode RECORD so freeze-to-replay covers what went in, not just what came out.
    input_fingerprints: List[Dict[str, Any]] = Field(default_factory=list)
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    cache_creation_tokens: int = 0
    reasoning_output_tokens: int = 0
    normalized_usage: Optional[NormalizedTokenUsage] = None
    usage_error: Optional[UsageError] = None
    usage_diagnostic: Optional[str] = Field(default=None, max_length=500)
    provider_reported_notional_usd: Optional[float] = None
    num_turns: Optional[int] = None
    duration_ms: Optional[int] = None
    elapsed_ms: Optional[int] = Field(default=None, ge=0)
    notional_cost_usd: Optional[float] = None
    returncode: Optional[int] = None
    stderr_tail: str = ""
    # The exact id of the model that answered, and what each model used (a side call may use another
    # one). Claude only: Codex does not report a model. None also when Claude's report leaves it open.
    answered_by: Optional[str] = None
    usage_by_model: Dict[str, CliModelUsage] = Field(default_factory=dict)
    # Locked subscription runs only: the tool calls, and how much of the weekly limit is used
    # (0.7 = 70%), as the provider reported it. ``allowance_windows`` has every reported window
    # with its reset time, as in ``AllowanceReading.windows``.
    tool_uses: List[CliToolUse] = Field(default_factory=list)
    weekly_utilization: Optional[float] = None
    allowance_windows: List[AllowanceWindow] = Field(default_factory=list)


class CliAgentInvocation(BaseModel):
    """Concrete subprocess invocation assembled from a flavor and request."""

    argv: List[str]
    stdin_data: Optional[str] = Field(default=None, repr=False)
    result_file: Optional[str] = None
    # Holds MCP secrets: private to this user, and the caller deletes it after the run.
    mcp_config_path: Optional[str] = None
    # Added to the child's environment (MCP secrets for codex). Never part of argv.
    env: Dict[str, str] = Field(default_factory=dict, repr=False)
