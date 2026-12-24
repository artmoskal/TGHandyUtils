"""Human-node handler: clarification waits, suspension, resume-event injection.

Mechanical split of the executor god-file (spec §2c#5). Handlers receive a narrow
``NodeExecutionServices`` boundary object (``services``) — never the executor itself.
"""
from __future__ import annotations
from typing import Any, Dict
from ai_workflow_engine.models import (
    CapabilityContext, CapabilityResult, HumanClarificationRequest, WorkflowTraceEvent,
)
from ai_workflow_engine.workflow import WorkflowDefinition, WorkflowNode
from ai_workflow_engine._runtime_state import CONTEXT


def _takes_a_question(services, capability: str) -> bool:
    registry = services.runtime.registry
    if capability not in registry.names():
        return False
    model = registry.get(capability)[0].input_model
    return isinstance(model, type) and issubclass(model, HumanClarificationRequest)


def build_human_node(services, definition: WorkflowDefinition, node: WorkflowNode):
    capability = node.capability or node.id

    async def human_fn(state: Dict[str, Any]) -> Dict[str, Any]:
        context: CapabilityContext = state[CONTEXT]
        selected = services.select_input(state, node, definition=definition)
        payload, input_ref = selected.value, selected.ref
        resuming = (
            state.get("resume_event") is not None
            and state.get("resume_suspended_node") == node.id
            and not state.get("machine_replay_done")
        )
        if resuming and not node.input_key and _takes_a_question(services, capability):
            # The running payload is this node's own "pending" reply. A custom gate reads its
            # state from it; the built-in clarification needs its question again.
            asked = state.get("node_inputs", {}).get(node.id)
            if asked is not None:
                rows = state.get("node_results") or []
                visit = next((i for i in range(len(rows) - 1, -1, -1) if rows[i].node_id == node.id), None)
                payload = services.compose_selected(state, node, asked, definition=definition, before=visit)
                input_ref = asked
        # R2: the event was published at delivery (continuation_state). Only the resumed node
        # decodes it, privately: a handler mutation never reaches the caller's object or the
        # claimed delivery event.
        resume_event = services.resolve(state["resume_event"]) if resuming else None
        if (
            isinstance(resume_event, dict)
            and resume_event.get("__wait_timeout__")  # wait_runtime.WAIT_TIMEOUT_MARKER
        ):
            # W3.2: TIMEOUT resolution takes the DECLARED on_timeout transition — the wait
            # capability is NOT re-entered; the node resolves with resolution_kind=timeout.
            services.runtime.trace_sink.record(
                WorkflowTraceEvent(
                    node=node.id,
                    decision="wait:timeout_route",
                    metadata={"event_id": str(resume_event.get("event_id", ""))},
                )
            )
            timeout_result = CapabilityResult(
                status="accepted",
                output={"status": "timeout", "event_id": resume_event.get("event_id")},
                metadata={"resolution_kind": "timeout"},
            )
            update = services.record(
                state, node, timeout_result, attempts=1,
                # A timeout resolution consumed no input: record the published null, as before.
                input_ref=services.publish(node, None, slot="input"),
            )
            update["routes"] = {**state.get("routes", {}), node.id: "__timeout__"}
            update["machine_replay_done"] = True
            # The consumed (admitted) timeout event stays an accepted input of this return.
            update["node_events"] = {**state.get("node_events", {}), node.id: state["resume_event"]}
            return update
        if resuming:
            # Resuming THIS suspension: the clarification capability sees the event and
            # decides whether it answers the question (engine injects, product interprets).
            context = context.model_copy(
                update={"metadata": {**context.metadata, "resume_event": resume_event}}
            )
        # Human nodes are DECLARED nodes: invoke through the bound door so retrace
        # provenance, plan/machine injection, memory config, and model binding compose
        # with the resume-event metadata merged above (raw runtime.invoke bypassed all
        # four node decorations — FENCE-1/2).
        result = await services.invoke_bound(
            node, capability, payload, context, state, definition=definition
        )
        response = result.output
        clarification_status = getattr(response, "status", None)
        # answered -> continue with the value; provisional -> continue (partial); pending -> pause.
        if result.status in ("rejected", "failed"):
            # The capability's own refusal wins over a status inside its answer.
            node_status, route = "failed", "halt"
        elif clarification_status == "pending":
            node_status, route = "requires_user_input", "halt"
        elif clarification_status == "provisional":
            node_status, route = "partial", "continue"
        elif result.status != "accepted":
            # Only an accepted answer continues: a refused or partial one is not an answer.
            node_status, route = "failed", "halt"
        else:
            node_status, route = "accepted", "continue"
        error = result.error
        if node_status == "failed" and not error:
            error = f"human capability '{capability}' returned status '{result.status}'"
        cap = CapabilityResult(
            status="accepted" if node_status in ("accepted", "partial", "requires_user_input") else "failed",
            output=response,
            error=error,
        )
        update = services.record(
            state, node, cap, attempts=1, input_ref=input_ref, force_status=node_status, error=error
        )
        update["routes"] = {**state.get("routes", {}), node.id: route}
        if resuming:
            # Amendment 2 point 2: the admitted event is an accepted input of this visit even
            # when the capability's output does not echo the answer.
            update["node_events"] = {**state.get("node_events", {}), node.id: state["resume_event"]}
        if node_status == "requires_user_input":
            update["status"] = "requires_user_input"
        services.runtime.trace_sink.record(
            WorkflowTraceEvent(
                node=node.id,
                decision=clarification_status or "human",
                metadata={"clarification_status": clarification_status},
            )
        )
        return update

    return human_fn
