"""Evaluate-node handler: evaluator gates with retry/retrace/replan/fallback policies.

Mechanical split of the executor god-file (spec §2c#5). Handlers receive a narrow
``NodeExecutionServices`` boundary object (``services``) — never the executor itself.
"""
from __future__ import annotations

from pydantic import BaseModel
from typing import Any, Dict, Optional
from ai_workflow_engine.models import CapabilityContext, CapabilityResult, CriticismEnvelope, EvaluationDecision, WorkflowTraceEvent
from ai_workflow_engine.planning import PlanArtifact
from ai_workflow_engine.workflow import END, Fallback, Replan, Retrace, Retry, WorkflowDefinition, WorkflowNode
from ai_workflow_engine._runtime_state import CONTEXT


def build_evaluate_node(services, definition: WorkflowDefinition, node: WorkflowNode):
    evaluator = node.evaluator or node.id

    async def evaluate_fn(state: Dict[str, Any]) -> Dict[str, Any]:
        context: CapabilityContext = state[CONTEXT]
        selected = services.select_input(state, node, definition=definition)
        evaluated_payload = selected.value
        attempt = state.get("attempts", {}).get(node.id, 0) + 1
        eval_result = await services.invoke_bound(node, evaluator, evaluated_payload, context, state, attempt=attempt, definition=definition)
        decision = _eval_decision(node, eval_result)
        counters = dict(
            state.get("eval_counters", {}).get(
                node.id, {"retry": 0, "retrace": 0, "replan": 0}
            )
        )
        counters.setdefault("retry", 0)
        counters.setdefault("retrace", 0)
        counters.setdefault("replan", 0)
        effect = await _apply_eval(services, node, decision, counters, context, definition, state, selected)

        cap_status = (
            "accepted"
            if effect["status"] == "accepted"
            else ("failed" if effect["status"] == "failed" else "rejected")
        )
        combined = CapabilityResult(
            status=cap_status,
            output=effect.get("output"),
            artifacts=effect.get("artifacts", []),
            error=effect.get("error"),
        )
        # Pass-through routes forward the evaluated input's ACCEPTED reference; corrective
        # routes publish their new payload. record() sets the running payload to it.
        update = services.record(
            state,
            node,
            combined,
            attempts=attempt,
            input_ref=selected.ref,
            output_ref=effect.get("output_ref"),
            definition=definition,
            force_status=effect["status"],
            error=effect.get("error"),
            fallback_reason=effect.get("fallback_reason"),
        )
        update["routes"] = {**state.get("routes", {}), node.id: effect["route"]}
        update["eval_counters"] = {**state.get("eval_counters", {}), node.id: counters}
        # v0.10: carry the retrace provenance stamp (set only by the retrace route) into
        # state so the target node consumes it on its next invocation.
        if "pending_retrace_provenance" in effect:
            update["pending_retrace_provenance"] = effect["pending_retrace_provenance"]
        if effect["route"] in ("retrace", "replan") and state.get("fanout_progress"):
            # The correction ends the unfinished rounds; it is not a continuation of them.
            update["fanout_progress"] = {
                key: entry if entry.get("phase") == "completed" else {**entry, "phase": "corrected"}
                for key, entry in state["fanout_progress"].items()
            }
        if effect["status"] == "requires_user_input":
            update["status"] = "requires_user_input"
        eval_metadata = {
            "action": decision.action,
            "retry": counters["retry"],
            "retrace": counters["retrace"],
            "replan": counters["replan"],
            "fallback_reason": effect.get("fallback_reason"),
        }
        # v0.10: record the retrace ROUTE's target/source so the viewer projects "retrace
        # round N -> target" from persisted engine truth (not inference). The criticism text
        # is deliberately NOT recorded here — it rides the payload, keeping the trace byte-free.
        retrace_stamp = effect.get("pending_retrace_provenance")
        if retrace_stamp is not None:
            provenance = retrace_stamp["provenance"]
            eval_metadata["retrace_target"] = provenance.target_node
            eval_metadata["retrace_source"] = provenance.source_node
            eval_metadata["retrace_evaluator"] = provenance.evaluator_node
        services.runtime.trace_sink.record(
            WorkflowTraceEvent(
                node=node.id,
                attempt=attempt,
                decision=effect["route"],
                error=effect.get("error"),
                metadata=eval_metadata,
            )
        )
        return update

    return evaluate_fn

def _eval_decision(node: WorkflowNode, eval_result: CapabilityResult) -> EvaluationDecision:
    from ai_workflow_engine.workflow import Fallback, Replan, Retrace, Retry

    output = eval_result.output
    if isinstance(output, EvaluationDecision):
        return output
    if eval_result.status == "accepted":
        return EvaluationDecision(action="accept")
    if eval_result.status == "failed":
        return EvaluationDecision(action="fail", rationale=eval_result.error or "evaluator failed")
    # rejected / partial -> derive the corrective action from the declared on_reject policy.
    criticism = _criticism_from(eval_result)
    on = node.on_reject
    if isinstance(on, Retry):
        return EvaluationDecision(action="retry_capability", criticism=criticism, rationale=eval_result.error or "")
    if isinstance(on, Retrace):
        return EvaluationDecision(action="retrace_to", retrace_to=on.target, criticism=criticism, rationale=eval_result.error or "")
    if isinstance(on, Replan):
        return EvaluationDecision(action="replan", retrace_to=on.target, criticism=criticism, rationale=eval_result.error or "")
    if isinstance(on, Fallback):
        return EvaluationDecision(action="fallback", target_capability=on.capability, criticism=criticism)
    if node.fallback_capability:
        return EvaluationDecision(action="fallback", target_capability=node.fallback_capability, criticism=criticism)
    return EvaluationDecision(action="fail", rationale=eval_result.error or "evaluation rejected")

def _criticism_from(eval_result: CapabilityResult) -> Optional[CriticismEnvelope]:
    meta = eval_result.metadata or {}
    crit = meta.get("criticism")
    if isinstance(crit, CriticismEnvelope):
        return crit
    if isinstance(crit, dict):
        return CriticismEnvelope(**crit)
    if isinstance(crit, str):
        return CriticismEnvelope(observed=crit, expected="valid output per rubric")
    if eval_result.error:
        return CriticismEnvelope(observed=eval_result.error, expected="valid output per rubric")
    return None

async def _apply_eval(
    services,
    node: WorkflowNode,
    decision: EvaluationDecision,
    counters: Dict[str, int],
    context: CapabilityContext,
    definition: WorkflowDefinition,
    state: Dict[str, Any],
    selected: Any,
) -> Dict[str, Any]:
    from ai_workflow_engine.workflow import Replan, Retrace, evaluator_round_bounds

    limits = context.limits
    passthrough = selected.ref  # the evaluated input, exactly as accepted

    def recorded_input(node_id: Optional[str]) -> Any:
        """A fresh private decode of a node's recorded ORIGINAL input (R2), else the
        evaluated input's accepted value. An aggregate input is composed from the visit that
        produced it: the target's own input rule, just before the target's latest visit (S2)."""
        ref = state.get("node_inputs", {}).get(node_id) if node_id is not None else None
        if ref is None:
            return services.compose_selected(state, node, passthrough, definition=definition)
        rows = state.get("node_results") or []
        visit = next((index for index in range(len(rows) - 1, -1, -1) if rows[index].node_id == node_id), None)
        target_node = next((other for other in definition.nodes if other.id == node_id), None)
        slot = (target_node.input_key or None) if target_node is not None else None
        return services.compose_slot(state, slot, ref, definition=definition, before=visit)
    action = decision.action

    undeclared = _undeclared_route(definition, node, decision)
    if undeclared:
        return {"route": "halt", "status": "failed", "output_ref": passthrough, "error": undeclared}

    # Bound retry/retrace/replan by the ONE declared rule the graph step guard also budgets
    # (workflow.evaluator_round_bounds); exhaustion downgrades to fallback (if any) else fail.
    max_retry, max_retrace, max_replans = evaluator_round_bounds(node.on_reject, limits)
    if action in ("retry_capability", "repair"):
        if counters["retry"] + 1 > max_retry:
            action = "exhausted"
    elif action == "retrace_to":
        if counters["retrace"] + 1 > max_retrace:
            action = "exhausted"
    elif action == "replan":
        if counters["replan"] + 1 > max_replans:
            action = "exhausted"

    if action == "exhausted":
        if node.fallback_capability:
            action = "fallback"
            decision = EvaluationDecision(
                action="fallback",
                target_capability=node.fallback_capability,
                criticism=decision.criticism,
                rationale="evaluation policy exhausted",
            )
        else:
            return {"route": "halt", "status": "failed", "output_ref": passthrough, "error": "evaluation policy exhausted; no fallback"}

    if action == "accept":
        return {"route": "accept", "status": "accepted", "output_ref": passthrough}
    if action in ("retry_capability", "repair"):
        counters["retry"] += 1
        pred = services.sequential_predecessor(definition, node.id)
        base = recorded_input(pred)
        return {"route": "retry", "status": "rejected", "output": _with_criticism(base, decision.criticism), "error": decision.rationale}
    if action == "retrace_to":
        counters["retrace"] += 1
        target = decision.retrace_to or (node.on_reject.target if isinstance(node.on_reject, Retrace) else None)
        base = recorded_input(target)
        # v0.10: typed retrace provenance for the target's next invocation (consumed once
        # when that node re-runs). ONLY the retrace route stamps it — retry/replan do not.
        from ai_workflow_engine.models import RetraceProvenance

        provenance = RetraceProvenance(
            round=counters["retrace"],
            evaluator_node=node.id,
            source_node=node.target_capability or node.id,
            target_node=target or node.id,
            criticism=decision.criticism,
        )
        return {
            "route": "retrace",
            "status": "rejected",
            "output": _with_criticism(base, decision.criticism),
            "error": decision.rationale,
            "pending_retrace_provenance": {"target": target, "provenance": provenance},
        }
    if action == "replan":
        counters["replan"] += 1
        target = decision.retrace_to or (node.on_reject.target if isinstance(node.on_reject, Replan) else None)
        base = recorded_input(target)
        payload = {
            "input": base,
            # D3 (agreed): the replan payload is an explicit WHOLE selected use of the plan.
            "plan_artifact": _dump_plan_for_payload(services.compose_plan_artifact(state)),
        }
        return {
            "route": "replan",
            "status": "rejected",
            "output": _with_criticism(payload, decision.criticism),
            "error": decision.rationale,
        }
    if action == "fallback":
        target = decision.target_capability or node.fallback_capability
        # FENCE-3 (settled): the dynamic fallback is a DIFFERENT capability selected at run
        # time, not the declared evaluator node — it deliberately runs on the base run
        # context (universal door), never inheriting the evaluator's model profile, memory,
        # or injection flags. Explicit fallback binding requires an extension-lifecycle
        # schema change driven by a concrete consumer. See architecture doc
        # "Node-Context Binding Tiers".
        from ai_workflow_engine.node_services import raw_media_denial

        fb = raw_media_denial(services.runtime, node, target, context) or await services.runtime.invoke(
            target,
            _with_criticism(
                services.compose_selected(state, node, passthrough, definition=definition), decision.criticism
            ),
            context,
        )
        if fb.status != "accepted":
            return {
                "route": "halt", "status": "failed", "output_ref": passthrough,
                "error": fb.error or f"fallback '{target}' returned status '{fb.status}'",
            }
        return {
            "route": "accept",
            "status": "accepted",
            "output": fb.output,
            "fallback_reason": decision.rationale or f"fallback:{target}",
            "artifacts": fb.artifacts,
        }
    if action == "ask_user":
        return {"route": "halt", "status": "requires_user_input", "output_ref": passthrough, "error": decision.rationale}
    return {"route": "halt", "status": "failed", "output_ref": passthrough, "error": decision.rationale or "evaluation failed"}

def _undeclared_route(
    definition: WorkflowDefinition, node: WorkflowNode, decision: EvaluationDecision
) -> Optional[str]:
    """Why this decision has no declared way back in the graph (None == it has one).

    An evaluator may return its own EvaluationDecision. The graph can only follow the corrective
    edge that ``on_reject`` declared; any other one would end the run without the correction.
    """

    label = {
        "retry_capability": "retry", "repair": "retry", "retrace_to": "retrace", "replan": "replan",
    }.get(decision.action)
    if label is None:
        return None
    edge = next(
        (t for t in definition.outgoing(node.id) if t.policy == "on_reject" and t.label == label), None
    )
    if edge is None or edge.target == END:
        return f"evaluator chose '{label}', but node '{node.id}' declares no {label} route (on_reject)"
    if label != "retry" and decision.retrace_to and decision.retrace_to != edge.target:
        return (
            f"evaluator chose {label} to '{decision.retrace_to}', but node '{node.id}' declares "
            f"{label} to '{edge.target}'"
        )
    return None

def _with_criticism(payload: Any, criticism: Optional[CriticismEnvelope]) -> Any:
    if not criticism:
        return payload
    crit = criticism.model_dump() if isinstance(criticism, CriticismEnvelope) else criticism
    if isinstance(payload, BaseModel):
        data = payload.model_dump()
        data["_criticism"] = crit
        return data
    if isinstance(payload, dict):
        return {**payload, "_criticism": crit}
    return {"value": payload, "_criticism": crit}

def _dump_plan_for_payload(plan: Any) -> Any:
    if isinstance(plan, PlanArtifact):
        return plan.model_dump()
    if isinstance(plan, dict):
        return plan
    return None
