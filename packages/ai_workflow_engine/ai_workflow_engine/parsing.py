"""Composable output cleaners for weak/quirky LLMs.

Small pure functions that sanitize raw model text before structured parsing. Weak local models
(e.g. qwen-family on Ollama) routinely wrap JSON in reasoning tags, Markdown fences, or chatter;
these cleaners recover the parseable payload without spending a repair LLM call.

Use via ``StructuredLLMNode(..., pre_parse=WEAK_MODEL_CLEANER)`` or compose your own with
:func:`compose_cleaners`. Every cleaner is conservative: when its pattern is absent it returns the
input unchanged, and when extraction fails it falls back to the original text so the normal
parse/repair path still applies.
"""

from __future__ import annotations

import json
import re
from typing import Any, Callable, Optional

TextCleaner = Callable[[str], str]

_THINK_TAG_RE = re.compile(r"<think(?:ing)?>.*?</think(?:ing)?>", re.DOTALL | re.IGNORECASE)
# Unclosed think-tag (weak models sometimes never close it): drop from the opening tag onward
# only if a JSON-ish payload still remains before it — otherwise keep the text intact.
_OPEN_THINK_RE = re.compile(r"<think(?:ing)?>", re.IGNORECASE)
_JSON_START_RE = re.compile(r"[{\[]")
_FENCE_RE = re.compile(r"```(?:json|JSON)?\s*\n?(.*?)```", re.DOTALL)


def _is_json(text: str) -> bool:
    try:
        json.loads(text)
    except (ValueError, RecursionError):
        return False
    return True


def strip_think_tags(text: str) -> str:
    """Remove ``<think>…</think>`` / ``<thinking>…</thinking>`` reasoning blocks.

    A tag inside a JSON value is part of the answer and stays, also when the JSON has a fence or
    other text around it.
    """

    if _is_json(text):
        return text
    cleaned, position = "", 0
    while (tag := _OPEN_THINK_RE.search(text, position)) is not None:
        json_end = _end_of_json_around(text, position, tag.start())
        block = _THINK_TAG_RE.match(text, tag.start())
        if json_end is not None:
            cleaned, position = cleaned + text[position:json_end], json_end
        elif block is not None:
            cleaned, position = cleaned + text[position : tag.start()], block.end()
        else:
            # A dangling, never-closed think tag: keep whatever precedes it.
            before = cleaned + text[position : tag.start()]
            if before.strip() and "</think" not in text[tag.end():].lower():
                cleaned, position = before, len(text)
            break
    cleaned += text[position:]
    return cleaned.strip() if cleaned.strip() else text


def _end_of_json_around(text: str, start: int, inside: int) -> Optional[int]:
    """End of the JSON object or array, begun at or after ``start``, that contains ``inside``."""

    decoder = json.JSONDecoder()
    opening = _JSON_START_RE.search(text, start, inside)
    while opening is not None:
        try:
            _, end = decoder.raw_decode(text, opening.start())
        except (ValueError, RecursionError):
            end = opening.end()
        if end > inside:
            return end
        opening = _JSON_START_RE.search(text, end, inside)
    return None


def extract_fenced_json(text: str) -> str:
    """Return the body of the first \\```json …\\``` (or plain \\```) fence, if any.

    Only a fence AROUND the answer counts. A fence inside a JSON string is part of the answer:
    it neither starts the body nor ends it.
    """

    match = _FENCE_RE.search(text)
    if not match or _is_json(text):
        return text
    payload = extract_first_json_object(text)
    start = text.find(payload)
    if payload != text and start < match.start() < start + len(payload) and _is_json(payload):
        return text  # the fence is inside the JSON
    # The first closing fence that leaves valid JSON is the real one.
    end = text.find("```", match.start(1))
    while end != -1:
        body = text[match.start(1) : end].strip()
        if body and _is_json(body):
            return body
        end = text.find("```", end + 3)
    body = match.group(1).strip()
    return body if body else text


def extract_first_json_object(text: str) -> str:
    """Return the first balanced top-level JSON object/array found in the text.

    Brace counting is string-aware (braces inside JSON strings don't count). Returns the input
    unchanged when no balanced payload exists.
    """

    closers = {"{": "}", "[": "]"}
    start = min(
        (pos for pos in (text.find("{"), text.find("[")) if pos != -1),
        default=-1,
    )
    while start != -1:
        opener = text[start]
        closer = closers[opener]
        depth = 0
        in_string = False
        escaped = False
        for index in range(start, len(text)):
            char = text[index]
            if in_string:
                if escaped:
                    escaped = False
                elif char == "\\":
                    escaped = True
                elif char == '"':
                    in_string = False
                continue
            if char == '"':
                in_string = True
            elif char == opener:
                depth += 1
            elif char == closer:
                depth -= 1
                if depth == 0:
                    return text[start : index + 1]
        nexts = [pos for pos in (text.find("{", start + 1), text.find("[", start + 1)) if pos != -1]
        start = min(nexts) if nexts else -1
    return text


def compose_cleaners(*cleaners: TextCleaner) -> TextCleaner:
    """Chain cleaners left-to-right into a single callable."""

    def cleaned(text: str) -> str:
        for cleaner in cleaners:
            text = cleaner(text)
        return text

    return cleaned


# The recommended default for weak local models: strip reasoning, unwrap fences, isolate JSON.
WEAK_MODEL_CLEANER: TextCleaner = compose_cleaners(
    strip_think_tags, extract_fenced_json, extract_first_json_object
)


# The one canonical repair prompt for structured-output retries (shared by StructuredLLMNode
# and LLMAgentPlanner; one voice for the same contract).
STRUCTURED_REPAIR_PROMPT = """The previous structured-output response was invalid.

Validation/parsing error:
{error}

Return a corrected JSON object only. Do not include prose or Markdown fences.

Original request:
{original_prompt}"""


_LENGTH_STOP_REASONS = {"length", "max_tokens", "max_output_tokens", "model_length"}


def reject_cut_answer(response: Any) -> None:
    """Raise ``ValueError`` when the provider says it stopped at its output length limit.

    A cut answer can still parse (a cleaner may find a complete inner object), so the stop
    reason is checked before parsing. Reads ``LLMResponse.stop_reason`` or a LangChain message's
    ``response_metadata``; a client that reports no reason is not judged.
    """

    reason: Any = getattr(response, "stop_reason", None)
    if not isinstance(reason, str):
        metadata = getattr(response, "response_metadata", None)
        metadata = metadata if isinstance(metadata, dict) else {}
        reason = next(
            (
                metadata[key]
                for key in ("finish_reason", "stop_reason", "done_reason")
                if isinstance(metadata.get(key), str)
            ),
            None,
        )
    if reason is not None and reason.strip().lower() in _LENGTH_STOP_REASONS:
        raise ValueError(
            f"the answer was cut off at the model's output length limit (stop reason: {reason}); "
            "return a complete, shorter answer"
        )


def answer_error_text(exc: Exception, output_model: Optional[type] = None) -> str:
    """Describe a parse or schema failure without quoting the model's answer.

    LangChain and Pydantic put the answer into ``str(exc)``. That text belongs in the repair
    request, where the model corrects it, and not in logs or in an error a consumer may show.
    """

    from pydantic import ValidationError

    quotes_answer = hasattr(exc, "llm_output")  # LangChain's OutputParserException
    if not quotes_answer and not isinstance(exc, (ValidationError, json.JSONDecodeError)):
        return str(exc)  # a validator's own message, or the length-limit message above
    cause: Optional[BaseException] = exc
    while cause is not None:
        if isinstance(cause, ValidationError):
            names = _declared_names(output_model)
            return "; ".join(
                f"{_error_path(error['loc'], names)}: {error['type']}"
                for error in cause.errors(include_input=False, include_url=False, include_context=False)
            )
        if isinstance(cause, json.JSONDecodeError):
            return f"invalid JSON: {cause}"
        cause = cause.__cause__ or cause.__context__
    return "the answer could not be parsed"


def _declared_names(output_model: Optional[type]) -> set[str]:
    """Every field name the output schema declares, at any depth."""

    names: set[str] = set()

    def walk(value: Any) -> None:
        if isinstance(value, dict):
            properties = value.get("properties")
            if isinstance(properties, dict):
                names.update(properties)
            for item in value.values():
                walk(item)
        elif isinstance(value, list):
            for item in value:
                walk(item)

    if output_model is not None:
        walk(output_model.model_json_schema())
    return names


def _error_path(loc: tuple[Any, ...], names: set[str]) -> str:
    # A path part that is neither an index nor a declared field is a key the model wrote.
    parts = [str(part) if isinstance(part, int) or part in names else "*" for part in loc]
    return ".".join(parts) or "answer"
