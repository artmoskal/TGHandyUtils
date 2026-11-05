"""Exact committed-record binding of compact run results (S1, plan amendment 2).

A compact :class:`~ai_workflow_engine.executor.WorkflowRunResult` names references, so a
result that crosses a process boundary must reconnect to the EXACT trusted record that
committed it, never to caller-supplied metadata. Each binding names one existing record:

* ``delivery_commit`` — the coordinator's committed delivery outcome (wait_id, event_id);
  its stored result IS the compact result (portable when the run has no value store);
* ``wait_registration`` — a durable pause's registration (wait_id, registration_id); its
  committed snapshot gives the visits/refs/status/handle association;
* ``manifest`` — a terminal (or local-pause) native manifest revision written once at the
  return boundary through the existing fenced save, identified by step_index and
  content_sha256 inside the existing previous_content_sha256 chain;
* ``memory`` — the memory-only owner's retained association, bindable in process only.

The binding digest is derived OUTSIDE the content it hashes: it covers the whole compact
result except its own ``values`` binding. Membership after binding is exactly the
references the bound association names.
"""

from __future__ import annotations

import hashlib
import json
from typing import Any, Dict, List, Optional

from ai_workflow_engine.run_values import (
    CommittedRecordRef,
    RunValues,
    RunValuesBinding,
    ValueRef,
    ValueReferenceError,
)

PORTABLE_RESULT_FORMAT = "portable-run-result-v0.15"

__all__ = [
    "PORTABLE_RESULT_FORMAT",
    "association_digest",
    "association_refs",
    "input_slot_refs",
    "attach_record",
    "committed_compact",
    "committed_result_form",
    "registration_association",
    "restore_result",
    "result_association",
]


def association_digest(association: Dict[str, Any]) -> str:
    encoded = json.dumps(association, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def result_association(result: Any) -> Dict[str, Any]:
    """The whole compact result except its own binding (all metadata, statuses, wait doors)."""

    if isinstance(result, dict):
        return {key: value for key, value in result.items() if key != "values"}
    return result.model_dump(mode="json", exclude={"values"})


def _ref(value: Any) -> Optional[ValueRef]:
    return None if value is None else ValueRef.model_validate(value)


def input_slot_refs(*, node_outputs: Any, node_inputs: Any, node_events: Any,
                    plan_artifact: Any) -> Dict[str, Any]:
    """The ACCEPTED INPUT slots one return references (amendment 2 point 2), as JSON refs.

    The ONE builder for every return, from final state or a registered snapshot: the run
    input (``__input__``), the plan artifact where present, each node's latest selected
    input (``node_inputs.<node>``) and each resumed node's latest admitted event
    (``node_events.<node>``). Nothing is decoded; only references are named.
    """

    slots: Dict[str, Any] = {}
    original = (node_outputs or {}).get("__input__")
    if original is not None:
        slots["__input__"] = _ref(original).model_dump(mode="json")
    if plan_artifact is not None:
        slots["plan_artifact"] = _ref(plan_artifact).model_dump(mode="json")
    for prefix, mapping in (("node_inputs", node_inputs), ("node_events", node_events)):
        for node_id, value in (mapping or {}).items():
            if value is not None:
                slots[f"{prefix}.{node_id}"] = _ref(value).model_dump(mode="json")
    return slots


def association_refs(association: Dict[str, Any]) -> List[ValueRef]:
    """Every reference the association names: current output, all visits and their
    planner/fanout elements, every accepted input slot and (for a local wait door) every
    referenced slot of its snapshot."""

    refs: List[ValueRef] = []
    rows = association.get("node_results") or []
    for candidate in [association.get("output_ref")] + [
        row.get("output_ref") for row in rows
    ] + list((association.get("input_refs") or {}).values()):
        if candidate is not None:
            refs.append(_ref(candidate))
    for row in rows:  # S2: each committed visit's own aggregate elements (no body decode)
        for element in (row.get("aggregate") or {}).get("elements") or []:
            refs.append(_ref(element["ref"]))
    snapshot = association.get("snapshot")
    if snapshot:
        from ai_workflow_engine.snapshot import MachineSnapshot

        refs.extend(MachineSnapshot.model_validate(snapshot).value_refs())
    return refs


def registration_association(
    *, status: str, output_ref: Any, node_results: list, input_refs: Any, wait_id: str,
    registration_id: str,
) -> Dict[str, Any]:
    """What a durable registration can vouch for: visits/refs, current output, accepted
    input slots, status and the exact registered handle."""

    return {
        "status": status,
        "output_ref": None if output_ref is None else _ref(output_ref).model_dump(mode="json"),
        "node_results": [
            {**row, "output_ref": None if row.get("output_ref") is None else _ref(row["output_ref"]).model_dump(mode="json")}
            for row in node_results
        ],
        "input_refs": {key: _ref(value).model_dump(mode="json") for key, value in (input_refs or {}).items()},
        "wait_handle": {"wait_id": wait_id, "registration_id": registration_id},
    }


def attach_record(result: Any, record: CommittedRecordRef) -> Any:
    """The same compact result, now naming the exact record that committed it."""

    binding = result.values
    if binding is None:
        raise ValueReferenceError("a compact result without a run binding cannot name a committed record")
    return result.model_copy(update={"values": binding.model_copy(update={"record": record})})


def committed_result_form(result: Any) -> Dict[str, Any]:
    """What a delivery commit stores: the compact result where a durable value store holds
    its bodies, else the PORTABLE form (bodies inline, digest-checked on import)."""

    compact = result.model_dump(mode="json")
    owner = getattr(result, "_values", None)
    if owner is None or owner.durable:
        return compact
    refs = association_refs(result_association(compact))
    return {"format": PORTABLE_RESULT_FORMAT, "result": compact, "values": owner.export_values(refs)}


def committed_compact(stored: Dict[str, Any]) -> Dict[str, Any]:
    """The compact result inside a committed delivery outcome, whichever form it was stored
    in (compact where a durable store holds the bodies, else the PORTABLE envelope)."""

    if isinstance(stored, dict) and stored.get("format") == PORTABLE_RESULT_FORMAT:
        return stored["result"]
    return stored


def restore_result(data: Dict[str, Any], *, store: Any, record: CommittedRecordRef,
                   expected_incarnation: Optional[str] = None) -> Any:
    """Rebuild a compact result from its COMMITTED record data with exact membership."""

    from ai_workflow_engine.executor import WorkflowRunResult

    portable = isinstance(data, dict) and data.get("format") == PORTABLE_RESULT_FORMAT
    compact = committed_compact(data)
    association = result_association(compact)
    refs = association_refs(association)
    if compact.get("values") is None:
        # A value-free result (e.g. a preflight failure assembled before any run owner
        # existed) is self-contained JSON; one naming references without a binding is not.
        if portable or refs:
            raise ValueReferenceError("committed result names values but carries no run binding")
        return WorkflowRunResult.model_validate(compact)
    binding = RunValuesBinding.model_validate(compact["values"])
    if portable:
        if set(data) != {"format", "result", "values"} or not isinstance(data["values"], dict):
            raise ValueReferenceError("malformed portable run result")
        owner = RunValues.memory(binding.namespace, incarnation=binding.incarnation)
        owner.import_values(data["values"], refs)
    else:
        if store is None:
            raise ValueReferenceError("a compact committed result needs its run's durable value store")
        if expected_incarnation is not None and expected_incarnation != binding.incarnation:
            raise ValueReferenceError("committed result belongs to another run value incarnation")
        owner = RunValues(store, binding.namespace, durable=True, incarnation=binding.incarnation)
        owner.adopt(refs)
    result = WorkflowRunResult.model_validate({**compact, "values": binding.model_copy(update={"record": record}).model_dump(mode="json")})
    if result.snapshot is not None:
        result.snapshot.bind_values(owner)
    result._values = owner
    return result
