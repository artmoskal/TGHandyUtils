"""The ONE canonical builder of the reference-backed LangGraph run state (S1).

Fresh start, re-exposure of a committed suspension and continuation all build the same
state shape here. Accepted bodies are :class:`~ai_workflow_engine.run_values.ValueRef` s
owned by the run's :class:`~ai_workflow_engine.run_values.RunValues`; nothing in the state
is a decoded historical body. Control/accounting fields keep their existing meaning.
"""

from __future__ import annotations

from typing import Any, Dict, Optional

from ai_workflow_engine._runtime_state import CONTEXT, RUNNING_PAYLOAD
from ai_workflow_engine.models import CapabilityContext, RetraceProvenance, WorkflowArtifact, WorkflowUsageSummary

__all__ = ["fresh_state", "waiting_state", "continuation_state", "progress_refs"]


def progress_refs(fanout_progress: Optional[Dict[str, Any]]) -> list:
    """Accepted fanout item references committed in native progress (run members too)."""

    from ai_workflow_engine.run_values import ValueRef

    refs = []
    for entry in (fanout_progress or {}).values():
        for value in (entry.get("accepted") or {}).values():
            if value.get("output_ref") is not None:
                refs.append(ValueRef.model_validate(value["output_ref"]))
    return refs


def fresh_state(payload: Any, context: CapabilityContext, values: Any) -> Dict[str, Any]:
    """A new run (or child run): the workflow input is published once as ``__input__``."""

    input_ref = values.publish(payload, node="__input__", slot="input")
    return {
        RUNNING_PAYLOAD: input_ref,
        CONTEXT: context,
        # "__input__" lets any node read the original workflow input via input_key.
        "node_outputs": {"__input__": input_ref},
        "node_inputs": {},
        "node_events": {},
        "node_results": [],
        "node_status": {},
        "branch_decisions": {},
        "routes": {},
        "transition_counts": {},
        "eval_counters": {},
        "attempts": {},
        "artifacts": [],
        "status": "running",
        "error": None,
        "fallback_reason": None,
        "plan_artifact": None,
    }


def _restored_results(snapshot: Any) -> list:
    from ai_workflow_engine.executor import NodeResult

    return [NodeResult.model_validate(row) for row in snapshot.node_results]


def _restored_artifacts(snapshot: Any) -> list:
    return [
        WorkflowArtifact.model_validate(artifact) if isinstance(artifact, dict) else artifact
        for artifact in snapshot.artifacts
    ]


def waiting_state(snapshot: Any, context: CapabilityContext, values: Any) -> Dict[str, Any]:
    """Re-expose an already committed suspension without executing any node."""

    values.adopt(snapshot.value_refs())
    return {
        RUNNING_PAYLOAD: snapshot.payload,
        CONTEXT: context,
        "node_outputs": dict(snapshot.node_outputs),
        "node_inputs": dict(snapshot.node_inputs),
        "node_events": dict(snapshot.node_events),
        "node_status": dict(snapshot.node_status),
        "routes": dict(snapshot.routes),
        "branch_decisions": dict(snapshot.branch_decisions),
        "transition_counts": dict(snapshot.transition_counts),
        "eval_counters": {key: dict(value) for key, value in snapshot.eval_counters.items()},
        "attempts": dict(snapshot.attempts),
        "plan_artifact": snapshot.plan_artifact,
        "fallback_reason": snapshot.fallback_reason,
        "workflow_context": snapshot.run_context,
        "workflow_goal": snapshot.goal,
        "node_results": _restored_results(snapshot),
        "artifacts": _restored_artifacts(snapshot),
        "usage_summary": WorkflowUsageSummary.model_validate(snapshot.usage),
        "status": "requires_user_input",
        "error": None,
    }


def continuation_state(
    snapshot: Any,
    context: CapabilityContext,
    values: Any,
    *,
    event_payload: Any,
    fanout_progress: Optional[Dict[str, Any]] = None,
    pending_invocations: Optional[Dict[str, Any]] = None,
    pending_retrace: Optional[Dict[str, Any]] = None,
    cursor_position: Optional[str] = None,
) -> Dict[str, Any]:
    """Continue a suspended position: fast-forward replay to the suspended node, which runs
    live with the resume event unless the committed cursor is already ``after`` it."""

    values.adopt(snapshot.value_refs())
    values.adopt(progress_refs(fanout_progress))
    node_status = dict(snapshot.node_status)
    routes = dict(snapshot.routes)
    if cursor_position != "after":
        # The suspended node re-executes live (with the event); clear its halt verdict.
        node_status.pop(snapshot.suspended_node, None)
        routes.pop(snapshot.suspended_node, None)
    outputs = dict(snapshot.node_outputs)
    if "__input__" not in outputs and snapshot.payload is not None:
        outputs["__input__"] = snapshot.payload
    state: Dict[str, Any] = {
        RUNNING_PAYLOAD: snapshot.payload,
        CONTEXT: context,
        "node_outputs": outputs,
        "node_inputs": dict(snapshot.node_inputs),
        "node_events": dict(snapshot.node_events),
        "node_status": node_status,
        "routes": routes,
        "branch_decisions": dict(snapshot.branch_decisions),
        "eval_counters": {key: dict(value) for key, value in snapshot.eval_counters.items()},
        "transition_counts": dict(snapshot.transition_counts),
        "attempts": dict(snapshot.attempts),
        "node_results": _restored_results(snapshot),
        "artifacts": _restored_artifacts(snapshot),
        "plan_artifact": snapshot.plan_artifact,
        "fallback_reason": snapshot.fallback_reason,
        "status": "running",
        "error": None,
        "resume_suspended_node": snapshot.suspended_node,
        # R2: an event from outside the run is admitted and published through the run's value
        # owner before the resumed node runs; a refused value never reaches any handler.
        "resume_event": (None if event_payload is None else
                         values.publish(event_payload, node=snapshot.suspended_node, slot="resume_event")),
        "machine_replay_done": False,
    }
    if fanout_progress is not None:
        state["fanout_progress"] = fanout_progress
    if pending_invocations is not None:
        state["pending_invocations"] = pending_invocations
    if pending_retrace is not None:
        state["pending_retrace_provenance"] = {
            "target": pending_retrace["target"],
            "provenance": RetraceProvenance.model_validate(pending_retrace["provenance"]),
        }
    if cursor_position is not None:
        state["resume_cursor_position"] = cursor_position
    return state
