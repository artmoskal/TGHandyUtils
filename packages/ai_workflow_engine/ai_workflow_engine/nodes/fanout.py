"""Fanout-node handler: bounded parallel per-item execution with partial-failure isolation.

Mechanical split of the executor god-file (spec §2c#5). Handlers receive a narrow
``NodeExecutionServices`` boundary object (``services``) — never the executor itself.
"""
from __future__ import annotations
from typing import Any, Dict
from ai_workflow_engine.engine.capabilities import CapabilityCall
from ai_workflow_engine.models import CapabilityContext, CapabilityResult, RuntimeLimits, WorkflowTraceEvent

_DEFAULT_LIMITS = RuntimeLimits()
from ai_workflow_engine.workflow import WorkflowDefinition, WorkflowNode
from ai_workflow_engine._runtime_state import CONTEXT, RUNNING_PAYLOAD


def build_fanout_node(services, definition: WorkflowDefinition, node: WorkflowNode):
    item_capability = node.item_capability or node.capability or node.id

    async def fanout_fn(state: Dict[str, Any]) -> Dict[str, Any]:
        context: CapabilityContext = state[CONTEXT]
        items, items_ref = _resolve_items(services, state, node, definition)
        if not isinstance(items, list):
            failed = CapabilityResult(
                status="failed",
                error=f"fanout '{node.id}' items source '{node.fan_items_key}' is not a list",
            )
            return services.record(
                state, node, failed, attempts=1,
                input_ref=items_ref if items_ref is not None else services.publish(node, items, slot="input"),
            )

        if node.max_items is not None and len(items) > node.max_items:
            # Declared structural bound (required on AI-authored fanout): refuse loudly,
            # NEVER truncate — silently processing a prefix would misreport coverage.
            failed = CapabilityResult(
                status="failed",
                error=(
                    f"fanout '{node.id}' received {len(items)} items, exceeding its declared "
                    f"max_items={node.max_items} — refusing to truncate"
                ),
            )
            return services.record(
                state, node, failed, attempts=1, input_ref=services.publish(node, len(items), slot="input"),
            )

        # R2: distinguish None (not set → profile bound) from a configured value — no falsy
        # `or` fallback may rewrite an explicit setting; the default comes from the MODEL.
        if node.max_parallel is not None:
            limit = node.max_parallel
        elif context.limits is not None:
            limit = context.limits.max_parallel_children
        else:
            limit = _DEFAULT_LIMITS.max_parallel_children
        # R2: the accepted input is published BEFORE any item handler can mutate its item.
        if items_ref is None:
            items_ref = services.publish(node, items, slot="input")
        calls = [CapabilityCall(item_capability, item) for item in items]

        pairs = await services.gather_bound(
            node,
            calls,
            context,
            state,
            max_parallel=limit,
            definition=definition,
        )
        results = [result for _, result in pairs]
        # S2: gathering returned compact rows (S2-B2): each kept item is ONE published element
        # (gated items reuse their acceptance publication); no completed body is retained here.
        # The visit output is the ordered reference index and the committed row names the
        # elements by input index. Selection composes today's list.
        from ai_workflow_engine.run_values import AggregateElement, NodeAggregate

        elements = [
            AggregateElement(key=str(index), ref=result.output_ref)
            for index, result in pairs
            if result.status in ("accepted", "partial") and result.output_ref is not None
        ]
        accepted = [r for r in results if r.status == "accepted"]
        partials = [r for r in results if r.status == "partial"]
        failures = [r for r in results if r.status not in ("accepted", "partial")]
        # Partial-failure isolation: parent keeps successes; a wholesale failure halts. v0.10:
        # a timed-out child is PARTIAL (bounded work stopped), so a partial child keeps the
        # parent partial even without a hard failure — the incomplete work is never hidden.
        if failures and not (accepted or partials):
            status = "failed"
        elif failures or partials or len(results) != len(items):
            status = "partial"
        else:
            status = "accepted"
        combined = CapabilityResult(
            status=status,
            output=[element.ref.model_dump(mode="json") for element in elements],
            artifacts=[artifact for r in results for artifact in r.artifacts],
            error=(
                "; ".join(r.error for r in (failures + partials) if r.error) or None
                if (failures or partials)
                else None
            ),
            metadata={
                "total": len(items),
                "succeeded": len(accepted),
                "partial": len(partials),
                "failed": len(failures),
            },
        )
        update = services.record(state, node, combined, attempts=1, input_ref=items_ref,
                                 aggregate=NodeAggregate(kind="fanout", elements=elements))
        if node.item_gate:
            update["fanout_progress"] = state["fanout_progress"]
        services.runtime.trace_sink.record(
            WorkflowTraceEvent(
                node=node.id,
                decision="fanout",
                metadata={
                    "total": len(items),
                    "succeeded": len(accepted),
                    "partial": len(partials),
                    "failed": len(failures),
                    "max_parallel": limit,
                },
            )
        )
        return update

    return fanout_fn

def _resolve_items(services, state: Dict[str, Any], node: WorkflowNode, definition: WorkflowDefinition) -> tuple[Any, Any]:
    """Resolve the declared item source privately (an aggregate source is composed from its
    own visit). Returns the items and, when they ARE a whole accepted value, its reference
    (a derived sub-path has none until published)."""

    key = node.fan_items_key
    if not key:
        ref = state.get(RUNNING_PAYLOAD)
        return services.compose_slot(state, None, ref, definition=definition), ref
    parts = key.split(".")
    head = parts[0]
    slot = None if head == "payload" else head
    ref = state.get(RUNNING_PAYLOAD) if slot is None else state.get("node_outputs", {}).get(head)
    value = services.compose_slot(state, slot, ref, definition=definition)
    for attr in parts[1:]:
        if value is None:
            break
        value = value.get(attr) if isinstance(value, dict) else getattr(value, attr, None)
    return value, (ref if len(parts) == 1 else None)
