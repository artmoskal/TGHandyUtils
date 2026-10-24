"""Compact wall intervals shared by the node door and its progress writer.

This owner observes existing work. It never schedules, persists machine state,
chooses terminal node status, or interprets a trace as recovery authority.
"""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Any
import uuid

from ai_workflow_engine.models import WorkflowTraceEvent


logger = logging.getLogger(__name__)


class TraceTiming:
    """Pair one inclusive wall interval, excluding its own start/end emission.

    A failed secondary terminal emission cannot replace an already propagating
    error or cancellation. Without a primary error, normal sink failures remain
    loud. A process death can leave an unmatched start, which is incomplete.
    """

    def __init__(
        self, runtime: Any, node: Any, *, phase: str,
        span_id: str | None = None, metadata: dict[str, Any] | None = None,
    ) -> None:
        self._runtime = runtime
        self._node = node
        self._phase = phase
        self._span_id = span_id or str(uuid.uuid4())
        self._metadata = dict(metadata or {})
        self.outcome = "completed"

    def __enter__(self) -> TraceTiming:
        self._runtime.trace_sink.record(WorkflowTraceEvent(
            node=self._node.id,
            phase=f"node:{self._phase}:start",
            event_id=self._span_id,
            metadata={"span_id": self._span_id, "node_kind": self._node.kind, **self._metadata},
        ))
        self._started_ns = time.monotonic_ns()
        return self

    def _finish(self) -> None:
        elapsed_ns = time.monotonic_ns() - self._started_ns
        self._runtime.trace_sink.record(WorkflowTraceEvent(
            node=self._node.id,
            phase=f"node:{self._phase}:end",
            elapsed_ms=elapsed_ns // 1_000_000,
            metadata={
                "span_id": self._span_id,
                "node_kind": self._node.kind,
                **self._metadata,
                "elapsed_ns": elapsed_ns,
                "outcome": self.outcome,
            },
        ))

    def __exit__(self, exc_type: Any, exc: Any, traceback: Any) -> bool:
        if exc_type is None:
            self._finish()
        else:
            self.outcome = "cancelled" if isinstance(exc, asyncio.CancelledError) else "failed"
            try:
                self._finish()
            except BaseException as secondary:
                # Do not copy either error's potentially private message to metadata/logs.
                logger.warning("secondary timing trace emission failed (%s)", type(secondary).__name__)
        return False
