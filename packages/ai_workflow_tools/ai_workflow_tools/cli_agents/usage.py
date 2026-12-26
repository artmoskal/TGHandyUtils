"""Provider-protocol output extraction for CLI-backed calls."""

from __future__ import annotations

from dataclasses import dataclass, field
import json
import time
from typing import Any, Protocol

from pydantic import ValidationError

from ai_workflow_engine.usage_contract import NormalizedTokenUsage, UsageError

from .models import CliFlavor, CliModelUsage


_CODEX_FAILURE_MESSAGE_MAX_BYTES = 500
_CODEX_DIAGNOSTIC_MESSAGES = {
    "none": "",
    "authentication": "Codex authentication failed",
    "model_access": "Codex model access denied",
    "quota_capacity_rate_limit": "Codex quota, rate, or capacity limit reached",
    "connectivity": "Codex connection failed",
    "policy": "Codex policy rejected the request",
    "unknown": "Codex provider failure was not classified",
    "malformed": "Codex provider failure had a malformed diagnostic",
    "oversized": "Codex provider failure diagnostic exceeded the safe bound",
}
_CODEX_CATEGORY_EVIDENCE = {
    "authentication": ("authentication failed", "unauthorized", "invalid api key"),
    "model_access": ("model access denied", "model not found", "unsupported model"),
    "quota_capacity_rate_limit": (
        "quota exceeded",
        "rate limit",
        "usage limit",
        "too many requests",
        "capacity unavailable",
        "at capacity",
        "server overloaded",
    ),
    "connectivity": (
        "reconnecting",
        "connection failed",
        "connection reset",
        "network error",
        "network unavailable",
        "stream disconnected",
    ),
    "policy": ("policy violation", "content policy", "content filter"),
}
# Fixed values of ``error.code``, ``error.type`` and ``status``, from OpenAI's error page and Codex 0.180.0
# (codex-api/src/api_bridge.rs). Left out on purpose: ``invalid_prompt`` can mean a policy block or a bad input.
_CODEX_ERROR_CODES = {
    "invalid_api_key": "authentication",
    "model_not_found": "model_access",
    **dict.fromkeys(
        (
            "rate_limit_exceeded", "rate_limit_error", "slow_down", "server_is_overloaded",
            "usage_limit_reached", "insufficient_quota", "credit_balance_exhausted", "spend_limit_reached",
            "organization_usage_limit_exceeded", "organization_spend_limit_exceeded",
            "project_spend_limit_exceeded", "api_key_spend_limit_exceeded",
        ),
        "quota_capacity_rate_limit",
    ),
    **dict.fromkeys(("cyber_policy", "bio_policy", "misalignment_policy_violation"), "policy"),
}
_CODEX_ERROR_STATUSES = {401: "authentication", 429: "quota_capacity_rate_limit"}


_CLAUDE_QUOTA_MESSAGES = {
    "session_limit": "Claude session limit reached",
    "quota_capacity_rate_limit": "Claude quota, rate, or capacity limit reached",
    # Locked runs only; each is its own category.
    "authentication": "Claude sign-in refused",
    "budget": "Claude stopped at the dollar limit of the run",
}


@dataclass(frozen=True)
class ClaudeQuotaDiagnostic:
    """Closed failure reason; result prose cannot establish a reset timestamp."""

    reason: str

    def __post_init__(self) -> None:
        if self.reason not in _CLAUDE_QUOTA_MESSAGES:
            raise ValueError(f"unrecognized Claude quota reason: {self.reason!r}")

    @property
    def category(self) -> str:
        return self.reason if self.reason in ("authentication", "budget") else "quota_capacity_rate_limit"

    @property
    def message(self) -> str:
        return _CLAUDE_QUOTA_MESSAGES[self.reason]

    def render(self) -> str:
        return f"claude result [{self.category}]: {self.message}"

    def metadata(self) -> dict[str, Any]:
        return {
            "provider": "claude", "subtype": "result", "category": self.category,
            "message": self.message, "reset_at": None,
        }


@dataclass(frozen=True)
class CodexProtocolState:
    """Coherent Codex terminal state plus a closed, non-prose diagnostic."""

    subtype: str = "none"
    category: str = "none"

    def __post_init__(self) -> None:
        if self.subtype not in ("none", "error", "turn.completed", "turn.failed", "process"):
            raise ValueError(f"unrecognized Codex protocol event: {self.subtype!r}")
        diagnostic_event = self.subtype in ("error", "turn.failed", "process")
        if diagnostic_event != (self.category != "none"):
            raise ValueError(f"Codex {self.subtype} diagnostic shape is inconsistent")
        if self.category not in _CODEX_DIAGNOSTIC_MESSAGES:
            raise ValueError(f"unrecognized Codex diagnostic category: {self.category!r}")
        if self.subtype == "process" and self.category != "unknown":
            raise ValueError("process diagnostics cannot invent a provider category")

    @property
    def message(self) -> str:
        return _CODEX_DIAGNOSTIC_MESSAGES[self.category]

    def render(self) -> str:
        return f"codex {self.subtype} [{self.category}]: {self.message}"

    def metadata(self) -> dict[str, str]:
        return {
            "provider": "codex", "subtype": self.subtype, "category": self.category,
            "message": self.message,
        }

    def failure_diagnostic(self, *, process_failed: bool) -> CodexProtocolState | None:
        if self.subtype == "turn.failed":
            return self
        if not process_failed:
            return None
        return self if self.subtype == "error" else CodexProtocolState("process", "unknown")


@dataclass(frozen=True)
class ParsedCliOutput:
    text: str
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    cache_creation_tokens: int = 0
    reasoning_output_tokens: int = 0
    num_turns: int | None = None
    duration_ms: int | None = None
    provider_reported_notional_usd: float | None = None
    normalized_usage: NormalizedTokenUsage | None = None
    usage_error: UsageError | None = None
    usage_diagnostic: str | None = None
    # Claude's established result-envelope contract remains unchanged.
    provider_error: bool = False
    provider_error_subtype: str | None = None
    codex_protocol: CodexProtocolState | None = None
    claude_quota_diagnostic: ClaudeQuotaDiagnostic | None = None
    cli_progress: dict[str, Any] | None = None
    answered_by: str | None = None
    usage_by_model: dict[str, CliModelUsage] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not self.provider_error and self.provider_error_subtype is not None:
            raise ValueError("provider_error_subtype requires provider_error")
        if self.codex_protocol is not None and (
            self.provider_error or self.provider_error_subtype is not None
            or self.claude_quota_diagnostic is not None
        ):
            raise ValueError("Codex state cannot carry Claude provider-error fields")

    @property
    def provider_failed(self) -> bool:
        return self.provider_error if self.codex_protocol is None else (
            self.codex_protocol.subtype == "turn.failed"
        )

    def failure_diagnostic(
        self, *, process_failed: bool,
    ) -> CodexProtocolState | ClaudeQuotaDiagnostic | None:
        if self.claude_quota_diagnostic is not None and (process_failed or self.provider_error):
            return self.claude_quota_diagnostic
        if self.codex_protocol is None:
            return None
        return self.codex_protocol.failure_diagnostic(process_failed=process_failed)


class CliUsageAccumulator(Protocol):
    """Provider-owned bounded stdout observer used by every CLI process door."""

    def feed(self, chunk: bytes) -> None: ...

    def finish(self) -> ParsedCliOutput: ...


class _BoundedJsonLineAccumulator:
    """Incremental line framing with a hard partial-line memory bound."""

    def __init__(self, *, max_partial_line_bytes: int) -> None:
        if type(max_partial_line_bytes) is not int or max_partial_line_bytes < 1:
            raise ValueError("max_partial_line_bytes must be a positive int")
        self.max_partial_line_bytes = max_partial_line_bytes
        self._buffer = bytearray()
        self._discarding_oversized_line = False
        self.observed_bytes = 0

    def feed(self, chunk: bytes) -> None:
        if not isinstance(chunk, bytes):
            raise TypeError(f"{type(self).__name__}.feed expects bytes")
        self.observed_bytes += len(chunk)
        remaining = chunk
        while remaining:
            if self._discarding_oversized_line:
                newline = remaining.find(b"\n")
                if newline < 0:
                    return
                self._discarding_oversized_line = False
                remaining = remaining[newline + 1 :]
                continue

            newline = remaining.find(b"\n")
            if newline < 0:
                self._buffer.extend(remaining)
                if len(self._buffer) > self.max_partial_line_bytes:
                    self._buffer.clear()
                    self._discarding_oversized_line = True
                    self._record_oversized_line()
                return

            self._buffer.extend(remaining[:newline])
            if len(self._buffer) > self.max_partial_line_bytes:
                self._record_oversized_line()
            else:
                self._consume_line(bytes(self._buffer))
            self._buffer.clear()
            remaining = remaining[newline + 1 :]

    def _finish_line(self) -> None:
        if self._discarding_oversized_line:
            self._discarding_oversized_line = False
            return
        if self._buffer:
            self._consume_line(bytes(self._buffer))
            self._buffer.clear()

    def _consume_line(self, raw: bytes) -> None:
        raise NotImplementedError

    def _record_oversized_line(self) -> None:
        raise NotImplementedError


class CodexUsageAccumulator(_BoundedJsonLineAccumulator):
    """Bounded incremental parser for Codex JSONL stdout.

    ``turn.completed`` counters are cumulative snapshots, so the latest completed turn
    replaces the previous one. Non-protocol chatter is ignored and stderr is never parsed.
    """

    def __init__(self, *, max_partial_line_bytes: int = 64 * 1024) -> None:
        super().__init__(max_partial_line_bytes=max_partial_line_bytes)
        self._latest_usage: NormalizedTokenUsage | None = None
        self._latest_error: UsageError | None = "usage_event_missing"
        self._latest_diagnostic: str | None = None
        self._protocol = CodexProtocolState()
        self._started = time.monotonic()
        self._last_event: str | None = None
        self._last_event_elapsed_ms: int | None = None
        self._event_count = 0

    def finish(self) -> ParsedCliOutput:
        self._finish_line()
        usage = self._latest_usage
        return ParsedCliOutput(
            text="",
            input_tokens=usage.raw_input_tokens if usage else 0,
            output_tokens=usage.raw_output_tokens if usage else 0,
            cache_read_tokens=usage.cache_read_input_tokens if usage else 0,
            cache_creation_tokens=usage.cache_creation_input_tokens if usage else 0,
            reasoning_output_tokens=usage.reasoning_output_tokens if usage else 0,
            normalized_usage=usage,
            usage_error=self._latest_error,
            usage_diagnostic=self._latest_diagnostic,
            codex_protocol=self._protocol,
            cli_progress={
                "source": "cli_jsonl",  # CLI progress, NOT remote-provider acknowledgement
                "last_event": self._last_event,
                "last_event_elapsed_ms": self._last_event_elapsed_ms,
                "event_count": self._event_count,
            },
        )

    def _record_oversized_line(self) -> None:
        # A protocol event cannot be trusted once its line exceeds the bounded parser.
        self._latest_usage = None
        self._latest_error = "usage_event_malformed"
        self._latest_diagnostic = (
            f"codex turn.completed line exceeded {self.max_partial_line_bytes} bytes"
        )

    def _consume_line(self, raw: bytes) -> None:
        if not raw.strip():
            return
        try:
            event = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            return
        if not isinstance(event, dict):
            return
        event_type = event.get("type")
        if event_type in ("thread.started", "turn.started", "item.started", "item.updated", "item.completed", "turn.completed", "turn.failed", "error"):
            self._last_event = event_type
            self._last_event_elapsed_ms = int((time.monotonic() - self._started) * 1000)
            self._event_count += 1
        if event_type in ("error", "turn.failed"):
            self._record_failure_event(event_type, event)
            return
        if event_type != "turn.completed" or self._protocol.subtype == "turn.failed":
            return
        self._protocol = CodexProtocolState(subtype="turn.completed")
        usage = event.get("usage")
        if not isinstance(usage, dict):
            self._latest_usage = None
            self._latest_error = "usage_event_malformed"
            self._latest_diagnostic = _bounded_usage_diagnostic(
                "codex", {"received_type": type(usage).__name__}
            )
            return
        try:
            self._latest_usage = _normalize_codex_usage(usage)
        except (TypeError, ValueError, ValidationError):
            self._latest_usage = None
            self._latest_error = "invalid_token_counters"
            self._latest_diagnostic = _bounded_usage_diagnostic("codex", usage)
        else:
            self._latest_error = None
            self._latest_diagnostic = None

    def _record_failure_event(self, event_type: str, event: dict[str, Any]) -> None:
        diagnostic = _codex_failure_diagnostic(event)
        current = self._protocol
        if event_type == "error":
            if current.subtype == "none" or (
                current.subtype == "error"
                and current.category not in _CODEX_CATEGORY_EVIDENCE
                and diagnostic.category in _CODEX_CATEGORY_EVIDENCE
            ):
                self._protocol = diagnostic
            return
        if current.subtype == "turn.failed":
            return
        if (
            diagnostic.category not in _CODEX_CATEGORY_EVIDENCE
            and current.subtype == "error"
            and current.category in _CODEX_CATEGORY_EVIDENCE
        ):
            diagnostic = CodexProtocolState("turn.failed", current.category)
        self._protocol = diagnostic


class ClaudeEnvelopeAccumulator(_BoundedJsonLineAccumulator):
    """Bounded observer for Claude's one-line JSON result envelope."""

    def __init__(self, *, max_partial_line_bytes: int = 64 * 1024) -> None:
        super().__init__(max_partial_line_bytes=max_partial_line_bytes)
        self._latest = ParsedCliOutput(text="", usage_error="usage_event_missing")

    def finish(self) -> ParsedCliOutput:
        self._finish_line()
        return self._latest

    def _record_oversized_line(self) -> None:
        self._latest = ParsedCliOutput(
            text="",
            usage_error="usage_event_malformed",
            usage_diagnostic=(
                f"claude result line exceeded {self.max_partial_line_bytes} bytes"
            ),
        )

    def _consume_line(self, raw: bytes) -> None:
        if not raw.strip():
            return
        try:
            envelope = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            return
        if not isinstance(envelope, dict):
            return
        self._latest = _parse_claude_envelope_value(envelope)


def usage_accumulator_for(flavor: CliFlavor) -> CliUsageAccumulator | None:
    if flavor.result_source == "result_file":
        return CodexUsageAccumulator()
    if flavor.result_source == "stdout_json_envelope":
        return ClaudeEnvelopeAccumulator()
    return None


def parse_cli_process_output(flavor: CliFlavor, output: dict[str, Any]) -> ParsedCliOutput:
    """Parse result text and provider usage without mixing their authorities."""

    stdout = str(output.get("stdout") or "")
    if flavor.result_source == "stdout_json_envelope":
        return _parse_claude_envelope(stdout)
    if flavor.result_source == "result_file":
        accumulator = CodexUsageAccumulator()
        accumulator.feed(stdout.encode("utf-8"))
        return parsed_cli_output_from_accumulator(output, accumulator)
    return ParsedCliOutput(text=stdout, usage_error="usage_event_missing")


def parsed_cli_output_from_accumulator(
    output: dict[str, Any],
    accumulator: CliUsageAccumulator,
) -> ParsedCliOutput:
    stdout = str(output.get("stdout") or "")
    if getattr(accumulator, "observed_bytes", 0) == 0 and stdout:
        # Custom/test process runners may return captured stdout without driving the
        # streaming observer. The returned capture is still the same bounded process truth.
        accumulator.feed(stdout.encode("utf-8"))
    parsed = accumulator.finish()
    if (
        isinstance(accumulator, ClaudeEnvelopeAccumulator)
        and not parsed.text
        and parsed.normalized_usage is None
        and parsed.provider_reported_notional_usd is None
        and stdout
    ):
        # Preserve Claude's historical raw-text fallback when stdout is not an envelope.
        return _parse_claude_envelope(stdout)
    if not isinstance(accumulator, CodexUsageAccumulator) or "result" not in output:
        return parsed
    return ParsedCliOutput(
        **{
            **parsed.__dict__,
            "text": _stringify_text(output.get("result") or ""),
        }
    )


def _parse_claude_envelope(stdout: str) -> ParsedCliOutput:
    try:
        envelope = json.loads(stdout)
    except json.JSONDecodeError:
        return ParsedCliOutput(text=stdout, usage_error="usage_event_malformed")
    if not isinstance(envelope, dict):
        return ParsedCliOutput(text=stdout, usage_error="usage_event_malformed")
    return _parse_claude_envelope_value(envelope)


def _parse_claude_envelope_value(envelope: dict[str, Any]) -> ParsedCliOutput:
    raw_usage = envelope.get("usage")
    usage: NormalizedTokenUsage | None = None
    usage_error: UsageError | None = "usage_event_missing"
    usage_diagnostic: str | None = None
    if isinstance(raw_usage, dict):
        try:
            usage = _normalize_claude_usage(raw_usage)
        except (TypeError, ValueError, ValidationError):
            usage_error = "invalid_token_counters"
            usage_diagnostic = _bounded_usage_diagnostic("claude", raw_usage)
        else:
            usage_error = None
    elif raw_usage is not None:
        usage_error = "usage_event_malformed"
        usage_diagnostic = _bounded_usage_diagnostic(
            "claude", {"received_type": type(raw_usage).__name__}
        )
    by_model = _claude_usage_by_model(envelope.get("modelUsage"))
    answered_by = _answering_model(by_model, usage)
    if by_model:
        # ``usage`` leaves out side calls (the one behind WebSearch) and is zero after a budget stop.
        usage, usage_error, usage_diagnostic = _sum_model_usage(by_model), None, None
    provider_cost = _strict_optional_float(envelope.get("total_cost_usd"))
    raw_subtype = envelope.get("subtype")
    subtype = (
        raw_subtype.strip()[:128]
        if isinstance(raw_subtype, str) and raw_subtype.strip()
        else None
    )
    provider_error = envelope.get("is_error") is True or (
        subtype is not None
        and (
            subtype.startswith("error")
            or subtype in {"failed", "failure", "provider_error"}
        )
    )
    return ParsedCliOutput(
        text=_stringify_text(envelope.get("result")),
        input_tokens=usage.raw_input_tokens if usage else 0,
        output_tokens=usage.raw_output_tokens if usage else 0,
        cache_read_tokens=usage.cache_read_input_tokens if usage else 0,
        cache_creation_tokens=usage.cache_creation_input_tokens if usage else 0,
        reasoning_output_tokens=usage.reasoning_output_tokens if usage else 0,
        num_turns=_strict_optional_int(envelope.get("num_turns")),
        duration_ms=_strict_optional_int(envelope.get("duration_ms")),
        provider_reported_notional_usd=provider_cost,
        normalized_usage=usage,
        usage_error=usage_error,
        usage_diagnostic=usage_diagnostic,
        provider_error=provider_error,
        provider_error_subtype=subtype if provider_error else None,
        claude_quota_diagnostic=_claude_quota_diagnostic(envelope),
        answered_by=answered_by,
        usage_by_model=by_model,
    )


def _claude_quota_diagnostic(envelope: dict[str, Any]) -> ClaudeQuotaDiagnostic | None:
    """Classify bounded result text without retaining prose, dates, URLs or secrets.

    Parsing does not change success/failure authority: the process status or the
    established error-envelope fields must fail before this diagnostic is exposed.
    """
    message = envelope.get("result")
    if envelope.get("type") != "result" or not isinstance(message, str) or len(message) > 500:
        return None
    try:
        if len(message.encode("utf-8")) > 500:
            return None
    except UnicodeEncodeError:
        return None
    normalized = " ".join(message.casefold().split()).split("{", 1)[0]
    if normalized.startswith("you've hit your session limit"):
        return ClaudeQuotaDiagnostic("session_limit")
    if normalized.startswith((
        "you've hit your weekly limit", "you've hit your usage limit",
        "quota exceeded", "rate limit exceeded", "too many requests",
        "capacity unavailable", "server overloaded",
    )):
        return ClaudeQuotaDiagnostic("quota_capacity_rate_limit")
    return None


def _normalize_codex_usage(usage: dict[str, Any]) -> NormalizedTokenUsage:
    raw_input = _strict_counter(usage, "input_tokens")
    cached = _strict_counter(usage, "cached_input_tokens", default=0)
    raw_output = _strict_counter(usage, "output_tokens")
    reasoning = _strict_counter(usage, "reasoning_output_tokens", default=0)
    total = _strict_counter(usage, "total_tokens", default=None)
    if cached > raw_input or reasoning > raw_output:
        raise ValueError("Codex cached/reasoning counters must be subsets")
    return NormalizedTokenUsage(
        counter_schema="codex_inclusive",
        uncached_input_tokens=raw_input - cached,
        cache_read_input_tokens=cached,
        cache_creation_input_tokens=0,
        non_reasoning_output_tokens=raw_output - reasoning,
        reasoning_output_tokens=reasoning,
        raw_input_tokens=raw_input,
        raw_output_tokens=raw_output,
        raw_total_tokens=total,
    )


def _normalize_claude_usage(usage: dict[str, Any]) -> NormalizedTokenUsage:
    raw_input = _strict_counter(usage, "input_tokens", default=0)
    cache_read = _strict_counter(usage, "cache_read_input_tokens", default=0)
    cache_creation = _strict_counter(usage, "cache_creation_input_tokens", default=0)
    raw_output = _strict_counter(usage, "output_tokens", default=0)
    # Thinking is a part of output_tokens. It is a detail: a count that makes no sense is left out.
    details = usage.get("output_tokens_details")
    thinking = _strict_optional_int(details.get("thinking_tokens")) if isinstance(details, dict) else None
    if thinking is None or thinking > raw_output:
        thinking = 0
    return _claude_token_usage(raw_input, raw_output, cache_read, cache_creation, thinking)


def _claude_token_usage(
    raw_input: int, raw_output: int, cache_read: int, cache_creation: int, thinking: int
) -> NormalizedTokenUsage:
    return NormalizedTokenUsage(
        counter_schema="claude_disjoint_cache",
        uncached_input_tokens=raw_input,
        cache_read_input_tokens=cache_read,
        cache_creation_input_tokens=cache_creation,
        non_reasoning_output_tokens=raw_output - thinking,
        reasoning_output_tokens=thinking,
        raw_input_tokens=raw_input,
        raw_output_tokens=raw_output,
    )


def _claude_usage_by_model(reported: Any) -> dict[str, CliModelUsage]:
    """Claude's ``modelUsage``. Empty when it is absent or a count is unusable: then ``usage`` counts."""

    if not isinstance(reported, dict):
        return {}
    found: dict[str, CliModelUsage] = {}
    for name, row in reported.items():
        try:
            output = _strict_counter(row, "outputTokens")
            thinking = _strict_optional_int(row.get("thinkingTokens")) or 0
            found[name] = CliModelUsage(
                input_tokens=_strict_counter(row, "inputTokens"),
                output_tokens=output,
                cache_read_tokens=_strict_counter(row, "cacheReadInputTokens", default=0),
                cache_creation_tokens=_strict_counter(row, "cacheCreationInputTokens", default=0),
                reasoning_output_tokens=thinking if thinking <= output else 0,
                cost_usd=_strict_optional_float(row.get("costUSD")),
            )
        except (AttributeError, TypeError, ValueError):
            return {}
    return found


def _sum_model_usage(by_model: dict[str, CliModelUsage]) -> NormalizedTokenUsage:
    rows = by_model.values()
    return _claude_token_usage(
        sum(row.input_tokens for row in rows),
        sum(row.output_tokens for row in rows),
        sum(row.cache_read_tokens for row in rows),
        sum(row.cache_creation_tokens for row in rows),
        sum(row.reasoning_output_tokens for row in rows),
    )


def _answering_model(
    by_model: dict[str, CliModelUsage], usage: NormalizedTokenUsage | None
) -> str | None:
    """The model whose counts are those of ``usage``, which covers only the conversation itself.

    When the answering model also made side calls, its counts are higher. None when that leaves
    more than one model: this is a report, so it does not guess.
    """

    if len(by_model) == 1:
        return next(iter(by_model))
    if usage is None:
        return None
    asked = (usage.raw_input_tokens, usage.raw_output_tokens,
             usage.cache_read_input_tokens, usage.cache_creation_input_tokens)
    counts = {
        name: (row.input_tokens, row.output_tokens, row.cache_read_tokens, row.cache_creation_tokens)
        for name, row in by_model.items()
    }
    same = [name for name, row in counts.items() if row == asked]
    covering = [name for name, row in counts.items() if all(a >= b for a, b in zip(row, asked))]
    return next((names[0] for names in (same, covering) if len(names) == 1), None)


def _strict_counter(
    data: dict[str, Any],
    key: str,
    *,
    default: int | None | object = ...,
) -> int | None:
    if key not in data:
        if default is ...:
            raise ValueError(f"missing token counter {key}")
        return default  # type: ignore[return-value]
    value = data[key]
    if type(value) is not int or value < 0:
        raise ValueError(f"{key} must be a non-negative integer")
    return value


def _strict_optional_int(value: Any) -> int | None:
    return value if type(value) is int and value >= 0 else None


def _strict_optional_float(value: Any) -> float | None:
    if type(value) not in (int, float):
        return None
    number = float(value)
    return number if number >= 0 and number < float("inf") else None


def _stringify_text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    if isinstance(value, (dict, list)):
        return json.dumps(value, sort_keys=True)
    return str(value)


def _bounded_usage_diagnostic(provider: str, raw_usage: Any) -> str:
    """Retain only bounded token-counter data, never the provider's full envelope."""

    counter_keys = (
        "input_tokens",
        "cached_input_tokens",
        "cache_read_input_tokens",
        "cache_creation_input_tokens",
        "output_tokens",
        "reasoning_output_tokens",
        "total_tokens",
        "received_type",
    )
    if isinstance(raw_usage, dict):
        sanitized: dict[str, Any] = {}
        for key in counter_keys:
            if key not in raw_usage:
                continue
            value = raw_usage[key]
            if type(value) in (int, float, bool) or value is None:
                sanitized[key] = value
            elif key == "received_type" and isinstance(value, str):
                sanitized[key] = value[:64]
            else:
                sanitized[key] = f"<{type(value).__name__}>"
        rendered = json.dumps(sanitized, sort_keys=True, separators=(",", ":"))
    else:
        rendered = f"<{type(raw_usage).__name__}>"
    return f"{provider} usage counters: {rendered}"[:500]


def _codex_json_error_category(message: str) -> str | None:
    """The category when the whole message is the provider's JSON error, else None. Never reads its prose."""

    try:
        body = json.loads(message)
    except (ValueError, RecursionError):
        return None
    error = body.get("error") if isinstance(body, dict) and body.get("type", "error") == "error" else None
    if not isinstance(error, dict):
        return None
    for value in (error.get("code"), error.get("type")):
        if isinstance(value, str) and value in _CODEX_ERROR_CODES:
            return _CODEX_ERROR_CODES[value]
    status = body.get("status")
    return _CODEX_ERROR_STATUSES.get(status, "unknown") if type(status) is int else "unknown"


def _codex_failure_diagnostic(event: dict[str, Any]) -> CodexProtocolState:
    raw_subtype = event.get("type")
    subtype = "error" if raw_subtype == "error" else "turn.failed"
    owner = event if raw_subtype == "error" else event.get("error")
    raw_message = owner.get("message") if isinstance(owner, dict) else None
    if not isinstance(raw_message, str) or not raw_message.strip():
        return CodexProtocolState(subtype=subtype, category="malformed")
    try:
        raw_size = len(raw_message.encode("utf-8"))
    except UnicodeEncodeError:
        return CodexProtocolState(subtype=subtype, category="malformed")
    if raw_size > _CODEX_FAILURE_MESSAGE_MAX_BYTES:
        return CodexProtocolState(subtype=subtype, category="oversized")
    category = _codex_json_error_category(raw_message)
    if category is not None:
        return CodexProtocolState(subtype=subtype, category=category)
    # Refuse to classify any JSON-shaped tail: it may be a quoted request body.
    normalized = " ".join(raw_message.casefold().split()).split("{", 1)[0]
    category = "unknown"
    for candidate, phrases in _CODEX_CATEGORY_EVIDENCE.items():
        if any(phrase in normalized for phrase in phrases):
            category = candidate
            break
    return CodexProtocolState(subtype=subtype, category=category)


__all__ = [
    "ClaudeEnvelopeAccumulator",
    "ClaudeQuotaDiagnostic",
    "CliUsageAccumulator",
    "CodexProtocolState",
    "CodexUsageAccumulator",
    "ParsedCliOutput",
    "parse_cli_process_output",
    "parsed_cli_output_from_accumulator",
    "usage_accumulator_for",
]
