"""G1: explicit public adoption of ONE saved engine-v0.12.x time-recovery run.

Agreed P2 9a1b84c1 + A2 3e76cc30. The saved run is a ``compiled-progress-v2`` journal (one
stored value per slot, a v0.11 machine) plus an UNCHANGED ``file-waits-v3`` coordinator whose
time-recovery child was never exposed to its caller. Adoption is a public, idempotent producer
operation; the ordinary runtime stays current-only and never adopts implicitly.

* The source is resolved from the caller's saved ``workflow_id`` + exact
  ``TimeExhaustionAmendment`` through the existing recovery owners; the old request/goal and
  definition bindings are re-verified with their (unchanged) algorithms.
* The registered entry is authenticated by its exact outer-string wire: the v0.11 snapshot is
  re-assembled one slot at a time from the journal revision that registered it and hashed
  through the same escaper the wait store used — never materialized whole.
* Values are converted one at a time into the run's current reference-backed representation
  (S2 elements, G2 summaries, S2-R1 branch producers); accepted payloads are never rewritten.
* One coordinator transaction appends the first v3 journal row (the adoption commit, carrying
  the closed command/target preimage) and registers an ordinary successor wait that accepts
  only the same command, retiring the old child with the existing cancel semantics.

Closed scope: exactly this legacy pair of formats; everything else refuses before any commit.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
from copy import deepcopy
from datetime import datetime
from typing import Any, Callable, Dict, Iterable, Iterator, List, Literal, Optional

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, TypeAdapter

from ai_workflow_engine.models import WorkflowGoal, WorkflowRunContext
from ai_workflow_engine.wait_contract import TimeExhaustionAmendment, WaitHandle

LEGACY_PROGRESS_SCHEMA = "compiled-progress-v2"
LEGACY_SNAPSHOT_SCHEMA = "v0.11"
_CHUNK = 64 * 1024

__all__ = [
    "AdoptionCommand",
    "AdoptionCommandSource",
    "AdoptionEntry",
    "AdoptionReceipt",
    "AdoptionRevision",
    "AdoptionSource",
    "adoption_wait_id",
]


class _Closed(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class AdoptionRevision(_Closed):
    """One exact journal revision: its step and its integrity digest."""

    step_index: int = Field(ge=0)
    content_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")


class AdoptionSource(_Closed):
    """Read-only observation of an adoptable saved run (A2a): NOT a lease. ``adopt_saved_run``
    rechecks this exact pair under the fence and refuses a changed head; a lost-save retry
    reuses the ORIGINAL pair."""

    workflow_id: str
    run_id: str
    source_revision: int = Field(ge=0)
    source_digest: str = Field(pattern=r"^[0-9a-f]{64}$")


class AdoptionEntry(_Closed):
    """The registered entry: the old wait, its registration and its outer-string wire digest,
    bound to the journal revision whose slots re-assemble exactly that wire."""

    wait_id: str
    registration_id: str
    digest: str = Field(pattern=r"^[0-9a-f]{64}$")
    registration_revision: AdoptionRevision


class AdoptionCommandSource(_Closed):
    workflow_id: str
    run_id: str
    amendment: TimeExhaustionAmendment
    wait_id: str
    registration_id: str
    wait_version: int = Field(ge=1)
    status: str
    resume_attempts: int = Field(ge=0)
    lease_until: Optional[AwareDatetime] = None
    journal_head: AdoptionRevision
    entry: AdoptionEntry
    definition_digest: str
    input_digest: str
    goal_digest: str


class AdoptionCommand(_Closed):
    """The closed command preimage persisted in the adoption row (never self-referential)."""

    source: AdoptionCommandSource


class AdoptionReceipt(_Closed):
    """Engine-issued, durable and reproducible: ``command``/``target``/``conversion_digest``
    are read back from the adoption row; ``commit`` is that row's EXTERNAL checkpoint
    metadata. The target handle is the first exposure of the successor's full handle."""

    command: AdoptionCommand
    target: WaitHandle
    conversion_digest: str = Field(pattern=r"^[0-9a-f]{64}$")
    commit: AdoptionRevision


def adoption_wait_id(source_wait_id: str, registration_id: str, version: int) -> str:
    """Deterministic successor id of ONE adopted source incarnation (cf. time_recovery_wait_id)."""

    key = json.dumps([source_wait_id, registration_id, version], separators=(",", ":"))
    return "wait-adopted-" + hashlib.sha256(key.encode()).hexdigest()[:32]


# ---------------------------------------------------------------------------------------------
# The closed legacy v0.11 shape: field ORDER and TYPES exactly fbfab1e's MachineSnapshot, so a
# slot projection serializes to the same JSON fragment the old wire was assembled from.
# ---------------------------------------------------------------------------------------------


class LegacySnapshotV011(BaseModel):
    model_config = ConfigDict(arbitrary_types_allowed=True, extra="forbid")

    schema_version: Literal["v0.11"]
    workflow_id: str
    suspended_node: str
    reason: str = "requires_user_input"
    payload: Any = None
    node_outputs: Dict[str, Any] = Field(default_factory=dict)
    node_inputs: Dict[str, Any] = Field(default_factory=dict)
    node_status: Dict[str, str] = Field(default_factory=dict)
    routes: Dict[str, str] = Field(default_factory=dict)
    branch_decisions: Dict[str, str] = Field(default_factory=dict)
    eval_counters: Dict[str, Dict[str, int]] = Field(default_factory=dict)
    transition_counts: Dict[str, int] = Field(default_factory=dict)
    attempts: Dict[str, int] = Field(default_factory=dict)
    node_results: List[Dict[str, Any]] = Field(default_factory=list)
    artifacts: List[Any] = Field(default_factory=list)
    plan_artifact: Optional[Any] = None
    usage: Dict[str, Any] = Field(default_factory=dict)
    fallback_reason: Optional[str] = None
    goal: WorkflowGoal
    run_context: WorkflowRunContext
    segment_index: Optional[int] = Field(default=None, ge=0)
    durable_wait_id: Optional[str] = None
    active_elapsed_s: float = Field(default=0.0, ge=0, allow_inf_nan=False, strict=True)
    run_timeout_s: Optional[float] = Field(default=None, gt=0, allow_inf_nan=False, strict=True)


_BODY_FIELDS = ("payload", "goal", "run_context", "plan_artifact")
_COLLECTIONS = ("node_inputs", "node_outputs", "node_results", "artifacts")


def _legacy_header(packed: dict, get: Callable[[str], Any]) -> LegacySnapshotV011:
    """The v2 manifest's compact envelope, validated once with every body slot empty
    (fbfab1e ``_visit_committed_slots``): only goal/run_context bodies are decoded."""

    header = deepcopy(packed)
    for field in _BODY_FIELDS:
        reference = header.pop(field + "_ref")
        header[field] = get(reference) if field in {"goal", "run_context"} else None
    for field in ("node_inputs", "node_outputs"):
        header[field] = {}
    for field in ("node_results", "artifacts"):
        header[field] = []
    header["usage"] = dict(packed["usage"])
    header["usage"].pop("event_refs")
    header["usage"]["events"] = []
    return LegacySnapshotV011.model_validate(header)


def _unpack_result(packed_row: dict, get: Callable[[str], Any]) -> dict:
    """fbfab1e ``_unpack_result``: the stored row with its output decoded (output moves last)."""

    return {**{key: value for key, value in packed_row.items() if key != "output_ref"},
            "output": get(packed_row["output_ref"])}


def legacy_wire_pieces(packed: dict, get: Callable[[str], Any]) -> Iterator[str]:
    """The exact v0.11 registration wire, ONE slot fragment at a time (port of fbfab1e
    ``_visit_committed_slots(wire=True)``). Each fragment is released before the next value is
    decoded; nothing accumulates the whole snapshot."""

    header = _legacy_header(packed, get)
    base = header.model_dump()

    def slot(field: str, value: Any) -> str:
        text = LegacySnapshotV011.model_validate({**base, field: value}).model_dump_json(include={field})
        return text[len(field) + 4:-1]  # {"<field>":<value>}

    yield "{"
    for position, field in enumerate(LegacySnapshotV011.model_fields):
        if position:
            yield ","
        yield '"' + field + '":'
        if field in {"payload", "plan_artifact"}:
            yield slot(field, get(packed[field + "_ref"]))
        elif field in _COLLECTIONS:
            mapping = field in {"node_inputs", "node_outputs"}
            yield "{" if mapping else "["
            entries = packed[field].items() if mapping else enumerate(packed[field])
            for index, (name, reference) in enumerate(entries):
                value = _unpack_result(reference, get) if field == "node_results" else get(reference)
                text = slot(field, {name: value} if mapping else [value])
                del value
                if index:
                    yield ","
                yield text[1:-1]
                del text
            yield "}" if mapping else "]"
        elif field == "usage":
            yield "{"
            for index, (key, metadata) in enumerate(header.usage.items()):
                if index:
                    yield ","
                if key != "events":
                    yield slot(field, {key: metadata})[1:-1]
                    continue
                yield '"events":['
                for event_index, reference in enumerate(packed["usage"]["event_refs"]):
                    text = slot(field, {"events": [get(reference)]})
                    if event_index:
                        yield ","
                    yield text[len('{"events":['):-2]
                    del text
                yield "]"
            yield "}"
        else:
            text = header.model_dump_json(include={field})
            yield text[len(field) + 4:-1]
    yield "}"


def outer_string_digest(pieces: Iterable[str]) -> str:
    """sha256 of the wait store's encoding of the JOINED string (``_value_chunks``: a quote,
    ASCII-escaped content, a quote) computed piecewise. The escaper works per code point, so
    any piece/chunk boundary yields the same bytes."""

    digest = hashlib.sha256(b'"')
    for piece in pieces:
        for offset in range(0, len(piece), _CHUNK):
            digest.update(json.encoder.encode_basestring_ascii(piece[offset:offset + _CHUNK])[1:-1].encode("ascii"))
    digest.update(b'"')
    return digest.hexdigest()


def legacy_row_integrity(row: Any) -> None:
    """A v2 row is integral when its own content_sha256 binds its data (unchanged algorithm)."""

    from ai_workflow_engine.engine.checkpoints import CompiledProgressJournal

    if (row.data.get("schema_version") != LEGACY_PROGRESS_SCHEMA
            or row.metadata.get("content_sha256") != CompiledProgressJournal._digest(row.data)):
        raise ValueError("legacy native progress row is not an integral compiled-progress-v2 revision")


def legacy_bindings(definition: Any, payload: Any, goal: WorkflowGoal) -> Dict[str, str]:
    """The OLD v2 identity bindings recomputed from the presented request (fbfab1e algorithms,
    unchanged in the current engine): no stored value is decoded."""

    from ai_workflow_engine.engine.checkpoints import CompiledProgressJournal

    digest = CompiledProgressJournal._digest
    return {
        "definition_digest": definition.definition_digest(),
        "input_digest": digest(json.loads(TypeAdapter(Any).dump_json(payload))),
        "goal_id": goal.goal_id,
        "goal_digest": digest(goal.model_dump(mode="json")),
    }


def _bound_request(source: Any, definition: Any, payload: Any, goal: WorkflowGoal) -> None:
    """B5: a COMMITTED adoption still binds the PRESENTED request. The same digest algorithms the
    first adoption checked (``legacy_bindings``) must reproduce the command's recorded definition,
    input and goal digests; no stored body is decoded. Runs before any committed read-only return
    and before a half-commit completion, so a changed request can never publish or bind."""

    presented = legacy_bindings(definition, payload, goal)
    if any(presented[key] != getattr(source, key) for key in ("definition_digest", "input_digest", "goal_digest")):
        raise _refuse("the presented run/input/goal/definition differs from the adopted command", "ineligible_recovery")


# ---------------------------------------------------------------------------------------------
# Conversion: the v2 head's packed machine -> the current reference-backed machine, ONE value at
# a time. Provenance follows the agreed rules (node identity / source_visit), never a digest scan.
# ---------------------------------------------------------------------------------------------


class _Converted(BaseModel):
    model_config = ConfigDict(arbitrary_types_allowed=True)

    snapshot: Any
    fanout_progress: Dict[str, Any]
    conversion_digest: str


def _coerce_plan(value: Any) -> Any:
    from ai_workflow_engine.planning import PlanArtifact

    try:
        return PlanArtifact.model_validate(value)
    except ValueError:
        return None


async def convert_head(head: Any, *, definition: Any, values: Any, get: Callable[[str], Any],
                       durable_wait_id: str) -> _Converted:
    """Convert the latest accepted progress (the v2 head) into the current machine.

    Every stored value is decoded ONCE, published through the run's value owner (an unchanged
    projection keeps its digest; the store deduplicates) and released before the next one. A
    legacy planner/fanout output is itself one stored value — the largest decoded value may be
    such a whole aggregate (P2/A2 accepted limit). P2 B4: after each released value the
    conversion yields once, so a cancellation is observed at that VALUE BOUNDARY, before any
    commit; one synchronous decode/encode stays non-preemptible."""

    from ai_workflow_engine.executor import NodeResult
    from ai_workflow_engine.node_services import source_visit
    from ai_workflow_engine.planning import PlanProgressSummary
    from ai_workflow_engine.run_values import AggregateElement, NodeAggregate
    from ai_workflow_engine.snapshot import SNAPSHOT_SCHEMA_VERSION, MachineSnapshot

    packed = head.data["machine"]
    run_id = head.workflow_id
    conversion: List[list] = []
    natives = head.data.get("fanout_progress") or {}

    def publish(value: Any, *, node: str, slot: str, old: Optional[str] = None) -> Any:
        ref = values.publish(value, node=node, slot=slot)
        conversion.append([slot, old, ref.digest, ref.size])
        return ref

    async def ordinary(old: str, *, node: str, slot: str) -> Any:
        value = get(old)
        try:
            ref = publish(value, node=node, slot=slot, old=old)
        finally:
            del value  # the decoded temporary is released BEFORE the value-boundary yield
        await asyncio.sleep(0)
        return ref

    rows: List[Any] = []
    old_outputs: List[str] = []  # each converted row's ORIGINAL stored output digest
    for index, packed_row in enumerate(packed["node_results"]):
        node_id, kind = packed_row["node_id"], packed_row["kind"]
        old = packed_row["output_ref"]
        output = get(old)
        aggregate, extra = None, {}
        accepted = (natives.get(node_id) or {}).get("accepted") or {}
        if (kind == "fanout" and packed_row.get("status") == "accepted" and isinstance(output, list)
                and (not accepted or sorted(accepted, key=int) == [str(i) for i in range(len(output))])):
            elements = [AggregateElement(key=str(i), ref=publish(item, node=node_id, slot=f"fanout[{i}].output"))
                        for i, item in enumerate(output)]
            output_ref = publish([e.ref.model_dump(mode="json") for e in elements], node=node_id, slot="output", old=old)
            aggregate = NodeAggregate(kind="fanout", elements=elements)
        elif kind == "planner":
            plan = _coerce_plan(output)
            task_outputs = plan.metadata.get("task_outputs") if plan is not None else None
            if isinstance(task_outputs, dict):
                refs = {key: publish(body, node=node_id, slot=f"task_outputs.{key}") for key, body in task_outputs.items()}
                compact = plan.model_copy(update={"metadata": {
                    **plan.metadata, "task_outputs": {key: ref.model_dump(mode="json") for key, ref in refs.items()}}})
                output_ref = publish(compact, node=node_id, slot="output", old=old)
                aggregate = NodeAggregate(kind="plan", elements=[AggregateElement(key=k, ref=r) for k, r in refs.items()])
                del compact
            else:
                output_ref = publish(output, node=node_id, slot="output", old=old)
            extra["plan_summary"] = PlanProgressSummary.of(plan) if plan is not None else None
            del plan, task_outputs  # no decoded plan body survives the value-boundary checkpoint
        else:
            output_ref = publish(output, node=node_id, slot="output", old=old)
        del output
        await asyncio.sleep(0)  # value boundary: the decoded output is already released
        if kind == "branch":
            selected = definition.node(node_id).input_key or None
            extra["payload_source"] = source_visit(rows, definition, selected)
        row = {key: value for key, value in packed_row.items() if key != "output_ref"}
        rows.append(NodeResult(**row, output_ref=output_ref, aggregate=aggregate, **extra))
        old_outputs.append(old)

    def latest_owner(slot: str) -> Optional[int]:
        return source_visit(rows, definition, slot)

    node_outputs: Dict[str, Any] = {}
    for name, old in packed["node_outputs"].items():
        owner = latest_owner(name) if name != "__input__" else None
        element = None
        for row in reversed(rows):  # a planner task slot "<planner>.<task>" is that visit's element
            if row.aggregate is not None and row.aggregate.kind == "plan":
                element = next((e.ref for e in row.aggregate.elements if e.key == name), None)
                if element is not None:
                    break
        if owner is not None and old_outputs[owner] == old:
            node_outputs[name] = rows[owner].output_ref
        elif element is not None and element.digest == old:  # the same stored body, by its slot key
            node_outputs[name] = element
        else:
            node_outputs[name] = await ordinary(old, node=name, slot="node_outputs")

    last_visit = {row.node_id: index for index, row in enumerate(rows)}
    node_inputs: Dict[str, Any] = {}
    for name, old in packed["node_inputs"].items():
        node = next((n for n in definition.nodes if n.id == name), None)
        end = last_visit.get(name)
        source = (source_visit(rows, definition, (node.input_key or None) if node is not None else None, end=end)
                  if end is not None else None)
        node_inputs[name] = (rows[source].output_ref if source is not None and old_outputs[source] == old
                             else await ordinary(old, node=name, slot="node_inputs"))

    producer = source_visit(rows, definition, None)
    payload = (rows[producer].output_ref if producer is not None and old_outputs[producer] == packed["payload_ref"]
               else await ordinary(packed["payload_ref"], node="__payload__", slot="payload"))
    plan_artifact = None
    if packed.get("plan_artifact_ref") is not None:
        planner = next((i for i in range(len(rows) - 1, -1, -1) if rows[i].kind == "planner"), None)
        plan_artifact = (rows[planner].output_ref if planner is not None and old_outputs[planner] == packed["plan_artifact_ref"]
                         else await ordinary(packed["plan_artifact_ref"], node="__plan__", slot="plan_artifact"))

    progress: Dict[str, Any] = {}
    for node_id, entry in natives.items():
        if entry.get("kind") == "plan" and entry.get("phase") != "completed":
            raise ValueError("an unfinished native plan round is outside this closed adoption scope")
        accepted = {}
        for key, result in (entry.get("accepted") or {}).items():
            old = result["output_ref"]
            ref = await ordinary(old, node=node_id, slot=f"fanout[{key}].output") if isinstance(old, str) else old
            accepted[key] = {**result, "output_ref": ref.model_dump(mode="json") if not isinstance(ref, dict) else ref}
        progress[node_id] = {**entry, "accepted": accepted}

    usage = {key: value for key, value in packed["usage"].items() if key != "event_refs"}
    usage["events"] = []
    for reference in packed["usage"]["event_refs"]:
        usage["events"].append(get(reference))
        await asyncio.sleep(0)  # stored-value boundary (retained metadata, not a temporary)
    artifacts = []
    for reference in packed["artifacts"]:
        artifacts.append(get(reference))
        await asyncio.sleep(0)
    goal = get(packed["goal_ref"])
    await asyncio.sleep(0)
    run_context = get(packed["run_context_ref"])
    await asyncio.sleep(0)
    header = {key: value for key, value in packed.items()
              if key not in {"payload_ref", "goal_ref", "run_context_ref", "plan_artifact_ref", "node_inputs",
                             "node_outputs", "node_results", "artifacts", "usage", "schema_version", "durable_wait_id"}}
    snapshot = MachineSnapshot(
        **header,
        schema_version=SNAPSHOT_SCHEMA_VERSION,
        payload=payload,
        node_outputs=node_outputs,
        node_inputs=node_inputs,
        node_events={},
        node_results=[row.model_dump(mode="json") for row in rows],
        artifacts=artifacts,
        plan_artifact=plan_artifact,
        usage=usage,
        goal=goal,
        run_context=run_context,
        durable_wait_id=durable_wait_id,
    )
    digest = hashlib.sha256(json.dumps(conversion, separators=(",", ":")).encode()).hexdigest()
    del run_id
    await asyncio.sleep(0)  # the last checkpoint before leaving the conversion (the commit has none)
    return _Converted(snapshot=snapshot, fanout_progress=progress, conversion_digest=digest)


# ---------------------------------------------------------------------------------------------
# Public doors: the read-only source observation (A2a) and the idempotent adoption (§0/B1/B2).
# ---------------------------------------------------------------------------------------------


def _refuse(message: str, reason: str) -> Exception:
    from ai_workflow_engine.engine.checkpoints import NativeProgressError

    return NativeProgressError(message, reason=reason)


async def _resolve(engine: Any, workflow_id: str, goal: Any, amendment: Any) -> Dict[str, Any]:
    """The unexposed recovery child, resolved through the existing recovery owners (§0)."""

    from ai_workflow_engine.time_recovery import _existing_recovery_target
    from ai_workflow_engine.waits import WaitReceipt, WaitRecord, _stored_model_data

    coordinator = engine.wait_coordinator
    if coordinator is None or engine.checkpoint_store is None:
        raise _refuse("adoption requires the run's wait coordinator and checkpoint store", "progress_unavailable")
    command = TimeExhaustionAmendment.model_validate(_stored_model_data(amendment))
    goal = WorkflowGoal.model_validate(_stored_model_data(goal))
    found = await coordinator.get(command.source_wait_id)
    if found is None:
        raise _refuse("unknown saved source wait", "ineligible_recovery")
    source = WaitRecord.model_validate(_stored_model_data(found))
    if source.workflow_id != workflow_id:
        raise _refuse("saved source belongs to another workflow", "ineligible_recovery")
    definition = engine._resolve(workflow_id)
    _parent_receipt, _target_id, child = await _existing_recovery_target(coordinator, source, command)
    if child is None:
        raise _refuse("the saved recovery child does not exist", "ineligible_recovery")
    child = WaitRecord.model_validate(_stored_model_data(child))
    if child.time_recovery is None or child.time_recovery.amendment != command:
        raise _refuse("the saved recovery child names another command", "ineligible_recovery")
    child_receipt = WaitReceipt.model_validate(_stored_model_data(await coordinator.load_receipt(child.wait_id)))
    return {"coordinator": coordinator, "command": command, "goal": goal, "source": source,
            "child": child, "child_receipt": child_receipt, "definition": definition,
            "store": engine.checkpoint_store, "run_id": source.run_id}


def committed_adoption(store: Any, run_id: str, *, head: Any = None) -> Any:
    """The immutable adoption row of an adopted run (the head itself, or the row named by the
    head's carried ``adoption_ref``), or None for an unadopted run. Corruption refuses.
    ``head`` is the caller's ALREADY-VALIDATED latest row (the same claimed resume's native
    proof); without it the latest row is read."""

    head = store.latest(run_id) if head is None else head
    if head is None:
        return None
    if "adoption" in head.data:
        return head
    ref = head.data.get("adoption_ref")
    if ref is None:
        return None
    row = store.find_reverse(run_id, lambda checkpoint: checkpoint.step_index == ref["step_index"])
    if (row is None or "adoption" not in row.data
            or row.metadata.get("content_sha256") != ref["content_sha256"]):
        raise _refuse("adopted run lost its committed adoption row", "progress_unavailable")
    return row


def _receipt_from(row: Any) -> AdoptionReceipt:
    adoption = row.data["adoption"]
    return AdoptionReceipt(
        command=AdoptionCommand.model_validate(adoption["command"]),
        target=WaitHandle.model_validate(adoption["target"]),
        conversion_digest=adoption["conversion_digest"],
        commit=AdoptionRevision(step_index=row.step_index, content_sha256=row.metadata["content_sha256"]),
    )


async def adoption_source(engine: Any, workflow_id: str, payload: Any, *, goal: Any,
                          amendment: Any) -> AdoptionSource:
    """A2a: one fresh compact head, authenticated against the exact saved workflow, request,
    goal, amendment and lineage. No value/outcome/entry body is loaded; nothing is claimed or
    written. After adoption it reports the ORIGINAL observed pair (the receipt's command)."""

    resolved = await _resolve(engine, workflow_id, goal, amendment)
    store, run_id = resolved["store"], resolved["run_id"]
    row = committed_adoption(store, run_id)
    if row is not None:
        command = AdoptionCommand.model_validate(row.data["adoption"]["command"])
        if command.source.amendment != resolved["command"] or command.source.workflow_id != workflow_id:
            raise _refuse("the run was adopted under another command", "ineligible_recovery")
        _bound_request(command.source, resolved["definition"], payload, resolved["goal"])
        head = command.source.journal_head
        return AdoptionSource(workflow_id=workflow_id, run_id=run_id, source_revision=head.step_index,
                              source_digest=head.content_sha256)
    head = store.latest(run_id)
    if head is None:
        raise _refuse("saved native progress record missing", "progress_unavailable")
    try:
        legacy_row_integrity(head)
    except ValueError as error:
        raise _refuse(str(error), "progress_unavailable") from error
    expected = legacy_bindings(resolved["definition"], payload, resolved["goal"])
    if any(head.data.get(key) != value for key, value in expected.items()):
        raise _refuse("original run/input/goal/definition binding differs", "ineligible_recovery")
    return AdoptionSource(workflow_id=workflow_id, run_id=run_id, source_revision=head.step_index,
                          source_digest=head.metadata["content_sha256"])


async def adopt_saved_run(engine: Any, workflow_id: str, payload: Any, *, goal: Any, amendment: Any,
                          source_revision: int, source_digest: str) -> AdoptionReceipt:
    """§0/B1/B2: idempotent adoption. The same command after a lost reply, a lost SQL save or a
    crash between the two writes returns the SAME receipt; a changed command refuses.

    Precondition (B1, caller-owned): no old-engine process serves this run's coordinator or
    journal from before the first call until the receipt is durably saved and read back."""

    from ai_workflow_engine.engine.checkpoints import CompiledProgressJournal
    from ai_workflow_engine.run_values import RunValues
    from ai_workflow_engine.snapshot import load_machine_snapshot
    from ai_workflow_engine.waits import WaitEvent, WaitRecord, _stored_model_data, wait_event_digest

    resolved = await _resolve(engine, workflow_id, goal, amendment)
    store, run_id = resolved["store"], resolved["run_id"]
    coordinator, command, child = resolved["coordinator"], resolved["command"], resolved["child"]
    definition = resolved["definition"]
    pair = {"step_index": source_revision, "content_sha256": source_digest}
    event = WaitEvent(kind="signal", event_id=command.event_id, payload=command.model_dump(mode="json"))
    binding = {"event_id": command.event_id, "event_kind": "signal",
               "event_digest": wait_event_digest(event), "outcome_digest": None}
    journal = CompiledProgressJournal(store)

    row = committed_adoption(store, run_id)
    if row is not None:  # a retry: the committed command must be exactly this one
        receipt = _receipt_from(row)
        if (receipt.command.source.amendment != command or receipt.command.source.workflow_id != workflow_id
                or receipt.command.source.journal_head.model_dump() != pair):
            raise _refuse("the run was already adopted under another command/source", "ineligible_recovery")
        _bound_request(receipt.command.source, definition, payload, resolved["goal"])
        if await coordinator.get(receipt.target.wait_id) is None:  # crash between the two writes
            saved, snapshot = journal.load_snapshot(run_id)
            await coordinator.register_adoption(
                _successor(child, receipt.target.wait_id, engine), source_wait_id=child.wait_id,
                expected_registration_id=receipt.command.source.registration_id,
                expected_version=receipt.command.source.wait_version,
                snapshot_json=snapshot.to_compact_json(), definition_json=definition.model_dump_json(),
                event_binding=binding, checkpoint_store=store, legacy_head=pair, committed=row,
                row_factory=None)
        return receipt

    head = store.latest(run_id)
    if head is None or head.step_index != source_revision or head.metadata.get("content_sha256") != source_digest:
        raise _refuse("saved native progress head changed since its observation", "stale_claim")
    try:
        legacy_row_integrity(head)
    except ValueError as error:
        raise _refuse(str(error), "progress_unavailable") from error
    old = legacy_bindings(definition, payload, resolved["goal"])
    if any(head.data.get(key) != value for key, value in old.items()):
        raise _refuse("original run/input/goal/definition binding differs", "ineligible_recovery")

    def get(digest: str) -> Any:
        return store.load_value(run_id, digest)

    # B3: the registered entry, authenticated by its exact outer-string wire from the journal
    # revision that registered it (bounded newest-first scan; one row and one slot at a time).
    # C1: the command's source may itself be a recovery child; the entry belongs to the chain's
    # immutable body OWNER, located by that owner's id and suspended node (never the source's).
    entry_reference = await coordinator.registered_entry(resolved["source"].wait_id)
    found = await coordinator.get(entry_reference["wait_id"])
    if found is None:
        raise _refuse("the registered entry owner is unavailable", "ineligible_recovery")
    owner = WaitRecord.model_validate(_stored_model_data(found))

    def registered_it(checkpoint: Any) -> bool:
        data = checkpoint.data
        if (data.get("schema_version") != LEGACY_PROGRESS_SCHEMA
                or data.get("cursor") != {"node_id": owner.suspended_node, "position": "after"}
                or (data.get("machine") or {}).get("durable_wait_id") != owner.wait_id):
            return False
        legacy_row_integrity(checkpoint)
        return outer_string_digest(legacy_wire_pieces(data["machine"], get)) == entry_reference["digest"]

    entry_row = store.find_reverse(run_id, registered_it)
    if entry_row is None:
        raise _refuse("the registered entry wire is not reproducible from its journal", "ineligible_recovery")
    successor_id = adoption_wait_id(child.wait_id, resolved["child_receipt"].registration_id, child.version)
    values = RunValues(store, run_id, durable=True)
    converted = await convert_head(head, definition=definition, values=values, get=get, durable_wait_id=successor_id)
    snapshot, progress, position, fresh_link = reentry(journal, head, child.time_recovery, converted)
    # The successor's delivery is another attempt of the segment the lost child was writing.
    snapshot = snapshot.model_copy(update={"segment_index": child.origin_segment_index})
    adoption_command = AdoptionCommand(source=AdoptionCommandSource(
        workflow_id=workflow_id, run_id=run_id, amendment=command, wait_id=child.wait_id,
        registration_id=resolved["child_receipt"].registration_id, wait_version=child.version,
        status=child.status, resume_attempts=child.resume_attempts,
        journal_head=AdoptionRevision(**pair),
        entry=AdoptionEntry(wait_id=entry_reference["wait_id"], registration_id=entry_reference["registration_id"],
                            digest=entry_reference["digest"],
                            registration_revision=AdoptionRevision(step_index=entry_row.step_index,
                                                                   content_sha256=entry_row.metadata["content_sha256"])),
        definition_digest=old["definition_digest"], input_digest=old["input_digest"], goal_digest=old["goal_digest"],
    ))
    successor = _successor(child, successor_id, engine)
    delivery = {**(head.data.get("delivery") or {}), "wait_id": successor_id, "event_id": command.event_id,
                "wait_version": successor.version}

    def row_factory(registration_id: str) -> Any:
        target = WaitHandle(wait_id=successor_id, run_id=run_id, workflow_id=workflow_id,
                            suspended_node=successor.suspended_node, deadline_at=successor.deadline_at,
                            registration_id=registration_id, status="pending")
        return journal.adoption_row(definition, snapshot, head, position=position,
                                    fanout_progress=progress, time_recovery=fresh_link,
                                    values_incarnation=values.incarnation,
                                    adoption={"command": adoption_command.model_dump(mode="json"),
                                              "target": target.model_dump(mode="json"),
                                              "conversion_digest": converted.conversion_digest,
                                              "delivery": delivery})

    snapshot_json = load_machine_snapshot(snapshot.to_compact_json()).to_compact_json()
    await coordinator.register_adoption(
        successor, source_wait_id=child.wait_id, expected_registration_id=resolved["child_receipt"].registration_id,
        expected_version=child.version, snapshot_json=snapshot_json, definition_json=definition.model_dump_json(),
        event_binding=binding, checkpoint_store=store, legacy_head=pair, committed=None, row_factory=row_factory)
    row = committed_adoption(store, run_id)
    if row is None:
        raise _refuse("adoption commit unavailable after its transaction", "progress_unavailable")
    return _receipt_from(row)


def reentry(journal: Any, head: Any, link: Any, converted: _Converted) -> tuple:
    """Fresh edge (the v2 head is still owned by the PARENT wait: the child died before committing
    progress): apply exactly what the child's first delivery would have, so the ordinary
    successor re-enters the unfinished node through native acceptance reuse. That is the SAME
    ``time_recovery.recovery_snapshot`` rule (head-is-the-link's-progress check, re-entry,
    amended total, merged terminal usage), the executor's re-entry (cursor ``before``, the node's
    native round reopened) and the link the child's first row would carry (returned for the
    adoption row). A child-owned head already carries all of it and is kept verbatim (link None),
    with ONE exception (D1730): the child committed its own pause (``after`` at the suspended node,
    ``requires_user_input``) and died before registering it. Nothing ever exposed that pause, and
    its snapshot is sealed to the ADOPTED identity, so the successor must not replay it as
    committed. The adoption row persists ``before`` once instead: the successor's first delivery
    re-executes the paused node exactly as an ordinary resume does (its halt verdict cleared), and
    the pause it then commits carries its own ordinary identity. No time amendment or accounting is
    reapplied. A later committed boundary of the successor's own rows recovers as usual.
    Any node kind: a completed-after boundary stays committed, and an unfinished human gate asks
    again because the resume boundary suppresses the adopted command's payload
    (``adopted_control``), exactly as for a validated time link."""

    from ai_workflow_engine.time_recovery import recovery_snapshot

    snapshot, progress = converted.snapshot, dict(converted.fanout_progress)
    position = head.data["cursor"]["position"]
    node = snapshot.suspended_node
    if (head.data.get("delivery") or {}).get("wait_id") != link.amendment.source_wait_id:
        # child-owned head: its own rows carry the edge; only its never-registered pause re-enters
        unexposed_pause = (head.data["cursor"] == {"node_id": node, "position": "after"}
                           and snapshot.node_status.get(node) == "requires_user_input")
        return snapshot, progress, "before" if unexposed_pause else position, None
    # Raises NativeProgressError(stale_claim) unless the head IS the link's bound parent progress.
    snapshot = recovery_snapshot(journal, head, snapshot, {"wait_id": snapshot.durable_wait_id}, link)
    if snapshot.reason == "time_exhaustion_reentry":  # executor.resume's re-entry, persisted once
        position = "before"
        if progress.get(node, {}).get("phase", "corrected") != "corrected":
            progress[node] = {**progress[node], "phase": "running"}
    return snapshot, progress, position, link


def adopted_control(store: Any, run_id: str, delivery: Dict[str, Any], payload: Any, *, head: Any = None) -> bool:
    """A2b at the EXISTING resume boundary: is this claimed delivery the run's engine-issued
    adoption command on its successor? True ONLY when the committed adoption row names this exact
    full target (wait and registration) and the delivered event is exactly that command (id, kind
    and content digest); the caller has already verified the live claim. Like a validated time
    link, the command is control, never a domain answer: the boundary suppresses ONLY its
    payload. A marker or a dict merely shaped like an amendment is never authority; the same
    target and event id with other content refuses loudly."""

    from ai_workflow_engine.waits import WaitEvent, wait_event_digest

    row = committed_adoption(store, run_id, head=head)
    if row is None:
        return False
    receipt = _receipt_from(row)
    command = receipt.command.source.amendment
    if (delivery.get("wait_id") != receipt.target.wait_id
            or delivery.get("registration_id") != receipt.target.registration_id
            or delivery.get("event_id") != command.event_id):
        return False
    expected = WaitEvent(kind="signal", event_id=command.event_id, payload=command.model_dump(mode="json"))
    delivered = WaitEvent(kind="signal", event_id=command.event_id, payload=payload)
    if delivery.get("kind") != "signal" or wait_event_digest(delivered) != wait_event_digest(expected):
        raise _refuse("adopted successor delivery differs from its committed command", "stale_claim")
    return True


def _successor(child: Any, successor_id: str, engine: Any) -> Any:
    """W2: the child's control state verbatim (attempts, policy and its change history, deadline,
    node, definition, segment, correlation) as an ORDINARY pending registration (P2 B2 table)."""

    return child.model_copy(update={
        "wait_id": successor_id, "status": "pending", "resolution_kind": None,
        # Policy changes name the versions they followed, so such a child keeps its own.
        "version": child.version if child.recovery_policy_changes else 1,
        "created_at": engine.executor.wait_runtime.now(), "registration_attempt_id": "adopt-" + child.wait_id,
        "time_recovery": None, "failure_kind": None, "failure_detail": None,
    })


async def adopted_successor(engine: Any, child: Any, command: Any) -> Optional[WaitHandle]:
    """A2b: the authenticated successor handle when THIS recovery child was adopted, else None.
    The immutable adoption row (found from the head) and the exact coordinator registration must
    agree; a retired child alone, or its reason text, is never authority."""

    if child is None:
        return None
    row = committed_adoption(engine.checkpoint_store, child.run_id)
    if row is None:
        return None
    receipt = _receipt_from(row)
    if receipt.command.source.wait_id != child.wait_id or receipt.command.source.amendment != command:
        raise _refuse("adoption row names another child/command", "ineligible_recovery")
    if child.status != "cancelled":  # B1: a half-adopted run refuses BEFORE any claim or effect
        raise _refuse("adoption incomplete: retry adopt_saved_run with the same command", "progress_unavailable")
    record = await engine.wait_coordinator.get(receipt.target.wait_id)
    stored = await engine.wait_coordinator.load_receipt(receipt.target.wait_id)
    if record is None or stored is None or stored.registration_id != receipt.target.registration_id:
        raise _refuse("adopted successor registration is missing or differs", "progress_unavailable")
    return receipt.target.model_copy(update={"status": record.status})
