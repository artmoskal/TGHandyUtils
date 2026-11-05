"""Internal workflow runtime-state keys shared by executor and node handlers."""

from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any, Iterator, Optional
import uuid

# Reserved by the executor; kept out of product state space.
RUNNING_PAYLOAD = "payload"
CONTEXT = "engine_context"

# A5 guard surface: every state-channel key the engine owns. The contract-guard test asserts
# this set matches WorkflowState EXACTLY (adding a state key without updating this set fails
# the build) and that node handlers write only these keys into their state updates.
RESERVED_STATE_KEYS = frozenset(
    {
        RUNNING_PAYLOAD,
        CONTEXT,
        "node_outputs",
        "node_inputs",
        "node_events",
        "node_results",
        "node_status",
        "branch_decisions",
        "routes",
        "transition_counts",
        "eval_counters",
        "attempts",
        "artifacts",
        "status",
        "error",
        "fallback_reason",
        "workflow_context",
        "workflow_goal",
        "usage_summary",
        "plan_artifact",
        "resume_suspended_node",
        "resume_event",
        "machine_replay_done",
        "pending_retrace_provenance",
        "fanout_progress",
        "pending_invocations",
        "resume_cursor_position",
    }
)

_ACTIVE_WORKFLOW_CONTEXT: ContextVar[Optional[Any]] = ContextVar(
    "workflow_run_context",
    default=None,
)
_ACTIVE_OBSERVATION_CAPTURE: ContextVar[Optional[Any]] = ContextVar(
    "workflow_observation_capture",
    default=None,
)

# v0.10: the retrace provenance for the CURRENTLY-executing target node invocation, set by
# the generic node wrapper and read at the generic capability-invocation boundary — so any
# retrace target (step/planner/fanout/...) receives typed provenance exactly once, cleared
# on every return path.
_ACTIVE_RETRACE_PROVENANCE: ContextVar[Optional[Any]] = ContextVar(
    "workflow_active_retrace_provenance",
    default=None,
)


@contextmanager
def retrace_provenance_scope(provenance: Optional[Any]) -> Iterator[None]:
    """ONE owner for publishing/clearing the ambient retrace provenance (C1, FENCE-4).

    The node replay wrapper enters it with the target's provenance; the universal child
    boundary (``WorkflowExecutor._run_inner``) enters it with ``None`` so a retraced parent
    can never smear its provenance into child-workflow node invocations. Token-based reset
    restores the PREVIOUS value on every exit path — success, exception, timeout,
    cancellation — and nesting composes (a child may run its own retrace inside the shield).
    Never set/reset the ContextVar directly outside this owner.
    """

    token = _ACTIVE_RETRACE_PROVENANCE.set(provenance)
    try:
        yield
    finally:
        _ACTIVE_RETRACE_PROVENANCE.reset(token)


@contextmanager
def workflow_run_context_scope(context: Any) -> Iterator[Any]:
    token = _ACTIVE_WORKFLOW_CONTEXT.set(context)
    try:
        yield context
    finally:
        _ACTIVE_WORKFLOW_CONTEXT.reset(token)


def current_workflow_run_context() -> Optional[Any]:
    return _ACTIVE_WORKFLOW_CONTEXT.get()


_ACTIVE_RUN_SESSION: ContextVar[Optional[Any]] = ContextVar(
    "workflow_run_session",
    default=None,
)


@contextmanager
def run_session_scope(session: Any) -> Iterator[Any]:
    token = _ACTIVE_RUN_SESSION.set(session)
    try:
        yield session
    finally:
        _ACTIVE_RUN_SESSION.reset(token)


def current_run_session() -> Optional[Any]:
    return _ACTIVE_RUN_SESSION.get()


_ACTIVE_RUN_VALUES: ContextVar[Optional[Any]] = ContextVar(
    "workflow_run_values",
    default=None,
)


@contextmanager
def run_values_scope(values: Any) -> Iterator[Any]:
    """The accepted-value owner of one child invocation that runs WITHOUT a session owner
    (a workflow capability invoked directly, outside any engine run)."""

    token = _ACTIVE_RUN_VALUES.set(values)
    try:
        yield values
    finally:
        _ACTIVE_RUN_VALUES.reset(token)


def current_run_values() -> Optional[Any]:
    """The active run session's owner — child runs share it — else a scoped child owner."""

    session = _ACTIVE_RUN_SESSION.get()
    owner = getattr(session, "values", None) if session is not None else None
    return owner if owner is not None else _ACTIVE_RUN_VALUES.get()


@contextmanager
def observation_capture_scope(capture: Any) -> Iterator[Any]:
    token = _ACTIVE_OBSERVATION_CAPTURE.set(capture)
    try:
        yield capture
    finally:
        _ACTIVE_OBSERVATION_CAPTURE.reset(token)


def current_observation_capture() -> Optional[Any]:
    return _ACTIVE_OBSERVATION_CAPTURE.get()


# These private dictionaries are created once and never exposed or mutated. Task
# context copies therefore isolate parallel siblings without retaining any payload.
_ACTIVE_NODE_EXECUTION: ContextVar[Optional[dict[str, str]]] = ContextVar(
    "workflow_node_execution_trace", default=None,
)
_ACTIVE_CAPABILITY_CALL: ContextVar[Optional[dict[str, str]]] = ContextVar(
    "workflow_capability_call_trace", default=None,
)


@contextmanager
def node_execution_trace_scope(workflow_id: Optional[str], node_id: str) -> Iterator[str]:
    identity = {
        "node_execution_id": str(uuid.uuid4()),
        "workflow_node_id": node_id,
    }
    if workflow_id is not None:
        identity["declared_workflow_id"] = workflow_id
    parent = _ACTIVE_NODE_EXECUTION.get()
    if parent is not None:
        identity["parent_node_execution_id"] = parent["node_execution_id"]
    token = _ACTIVE_NODE_EXECUTION.set(identity)
    try:
        yield identity["node_execution_id"]
    finally:
        _ACTIVE_NODE_EXECUTION.reset(token)


@contextmanager
def capability_call_trace_scope() -> Iterator[None]:
    identity = {"capability_call_id": str(uuid.uuid4())}
    parent = _ACTIVE_CAPABILITY_CALL.get()
    if parent is not None:
        identity["parent_capability_call_id"] = parent["capability_call_id"]
    token = _ACTIVE_CAPABILITY_CALL.set(identity)
    try:
        yield
    finally:
        _ACTIVE_CAPABILITY_CALL.reset(token)


def current_execution_trace_metadata() -> dict[str, str]:
    """Return a detached scalar identity projection, never execution authority."""

    return {**(_ACTIVE_NODE_EXECUTION.get() or {}), **(_ACTIVE_CAPABILITY_CALL.get() or {})}
