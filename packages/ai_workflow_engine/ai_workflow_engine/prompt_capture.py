"""Opt-in runtime LLM observability for external/BYO clients.

Engine-owned workers such as ``StructuredLLMNode`` and ``LLMAgentPlanner`` emit prompt/response
observations themselves. Use :class:`PromptCapturingLLMClient` only for LLM calls that happen outside
those workers, for example inside a custom capability that owns its own client. It records each call's
rendered prompt and response into the same trace sink as the rest of the workflow, **byte-free**:
images are reduced to fingerprints, so raw media never enters the trace.

This is the runtime counterpart to :func:`ai_workflow_engine.viz.render_prompt_manifest` (the static
"what prompts will this workflow use" view). Because the engine's LLM seam is the ``LLMCallable``
protocol, decorating external clients is the idiomatic, additive way to add this. Do not wrap a client
that is passed into an engine-owned LLM worker; calls made from those workers run under an internal
observation scope, and the wrapper skips them to avoid duplicate prompt/response events.
"""

from __future__ import annotations

import asyncio
from typing import Any

from ai_workflow_engine.engine.capabilities import DetailSink, TraceSink
from ai_workflow_engine.llm_protocol import (
    LLMRequest,
    LLMResponse,
    record_callable_failure_usage,
    record_callable_usage,
)
from ai_workflow_engine.observability_capture import (
    is_engine_worker_observation_active,
    llm_request_payload,
    llm_response_payload,
    record_observation,
)
from ai_workflow_engine.usage_contract import new_provider_invocation_id


class PromptCapturingLLMClient:
    """Wrap external ``LLMCallable`` calls to record prompt/response into a trace sink.

    Drop-in: it *is* an ``LLMCallable`` (``async __call__(request) -> LLMResponse``); it records
    request and response ``WorkflowTraceEvent`` records plus linked ``ObservationDetail`` records, then
    returns the inner response unchanged. Each call has one invocation id (the request's own, or a new
    one that the inner client receives in a copy of the request) on its events and on the one usage event the wrapper records; a capability that also calls
    ``record_callable_usage(response)`` is not metered twice. With detail capture enabled, trace events carry digests/counts
    and the detail sink carries optional prompt/response bodies with image **fingerprints only** —
    never raw image data. When detail capture is disabled, compact trace events are still emitted
    without payload hashing.
    The node label and workflow ids are read from ``request.metadata``. Use this for custom/BYO LLM
    calls, not clients passed into engine-owned LLM workers such as ``StructuredLLMNode`` or
    ``LLMAgentPlanner``::

        engine = WorkflowEngineBuilder().with_detail_sink(InMemoryDetailSink()).build()
        client = PromptCapturingLLMClient(
            real_client,
            engine.runtime.trace_sink,
            detail_sink=engine.detail_sink,
        )

    The trace event and detail record must land in shared run sinks so graph drill-down can resolve
    ``detail_refs``. A private detail sink is intentionally not created. If an engine-owned worker has
    already observed the current call, this wrapper delegates without recording.
    """

    def __init__(
        self,
        inner: Any,
        trace_sink: TraceSink,
        *,
        detail_sink: DetailSink,
        decision: str = "llm:prompt",
        capture_text: bool = False,
    ) -> None:
        self._inner = inner
        self._trace_sink = trace_sink
        self.detail_sink = detail_sink
        self._decision = decision
        self._capture_text = capture_text

    async def __call__(self, request: LLMRequest) -> LLMResponse:
        if is_engine_worker_observation_active():
            return await self._inner(request)
        if request.invocation_id is None:
            # The client must use this id too: it may name its response or record usage under it.
            request = request.model_copy(update={"invocation_id": new_provider_invocation_id()})
        invocation_id = str(request.invocation_id)
        self._record_request(request, invocation_id)
        meta = dict(request.metadata or {})
        subscription = bool(getattr(self._inner, "subscription_mode", False))
        usage = {
            "node": _node(meta),
            "attempt": _attempt(meta),
            "provider": str(getattr(self._inner, "provider_label", None) or "custom"),
            "metadata": {"prompt_capture": True},
            "invocation_id": invocation_id,
        }
        try:
            response = await self._inner(request)
        except (Exception, asyncio.CancelledError) as exc:
            self._record_response_error(request, exc, invocation_id)
            record_callable_failure_usage(
                exc,
                model=str(getattr(exc, "model", None) or getattr(self._inner, "model", None) or ""),
                cost_class="subscription_notional" if subscription else "metered",
                **usage,
            )
            raise
        self._record_response(request, response, invocation_id)
        subscription = subscription or response.cost_class == "subscription_notional"
        notional = response.notional_usd
        if notional is None and subscription:
            notional = response.estimated_usd
        record_callable_usage(
            response.model_copy(update={"invocation_id": None}),
            cost_class="subscription_notional" if subscription else "metered",
            notional_usd=notional,
            **usage,
        )
        response._metered_as = invocation_id
        return response

    def _record_request(self, request: LLMRequest, invocation_id: str) -> None:
        meta = dict(request.metadata or {})
        record_observation(
            self._trace_sink,
            self.detail_sink,
            node=_node(meta),
            attempt=_attempt(meta),
            decision=self._decision,
            phase="llm:request",
            kind="rendered_prompt",
            payload=llm_request_payload(request),
            metadata={
                "workflow_id": meta.get("workflow_id"),
                "workflow_type": meta.get("workflow_type"),
                "message_count": len(request.messages),
                "request_image_count": len(request.images),
            },
            invocation_id=invocation_id,
            capture_text=self._capture_text,
            digest_metadata_key="prompt_digest",
        )

    def _record_response(self, request: LLMRequest, response: LLMResponse, invocation_id: str) -> None:
        meta = dict(request.metadata or {})
        record_observation(
            self._trace_sink,
            self.detail_sink,
            node=_node(meta),
            attempt=_attempt(meta),
            decision="llm:response",
            phase="llm:response",
            kind="llm_response",
            payload=llm_response_payload(response),
            metadata={
                "workflow_id": meta.get("workflow_id"),
                "workflow_type": meta.get("workflow_type"),
                "model": response.model,
                "stop_reason": response.stop_reason,
                "tool_call_count": len(response.tool_calls),
                "input_tokens": response.input_tokens,
                "output_tokens": response.output_tokens,
                "total_tokens": response.total_tokens,
                "cost_class": response.cost_class,
            },
            invocation_id=invocation_id,
            capture_text=self._capture_text,
            digest_metadata_key="response_digest",
        )

    def _record_response_error(self, request: LLMRequest, exc: BaseException, invocation_id: str) -> None:
        meta = dict(request.metadata or {})
        error = str(exc) or exc.__class__.__name__
        record_observation(
            self._trace_sink,
            self.detail_sink,
            node=_node(meta),
            attempt=_attempt(meta),
            decision="llm:response",
            phase="llm:response",
            kind="llm_response",
            payload={"error_type": exc.__class__.__name__, "error": error},
            severity="error",
            error=error,
            metadata={
                "workflow_id": meta.get("workflow_id"),
                "workflow_type": meta.get("workflow_type"),
                "error_type": exc.__class__.__name__,
            },
            invocation_id=invocation_id,
            capture_text=self._capture_text,
            digest_metadata_key="response_digest",
        )

def _node(meta: dict[str, Any]) -> str:
    return str(meta.get("agent_node") or meta.get("node") or "llm")


def _attempt(meta: dict[str, Any]) -> int:
    return int(meta.get("repair_round", 0) or 0) + 1
