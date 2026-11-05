"""Durable machine position: capture at suspension, resume anywhere.

A :class:`MachineSnapshot` is the serializable position of a suspended state machine — node
status, recorded routes, loop counters and usage, with every accepted body held as a compact
:class:`~ai_workflow_engine.run_values.ValueRef` into the run's value owner (S1). It is captured
automatically when a run returns ``requires_user_input``. ``engine.resume(snapshot, event)``
fast-forwards through completed nodes (zero re-execution: recorded routes steer the compiled
graph) and continues live from the suspended node with the resume event injected.

Two serialized forms exist and both are explicit:

* the COMPACT form (``to_compact_json``): references only; meaningful where a durable value
  store holds the run's values (durable-wait registration with a CheckpointStore);
* the PORTABLE form (``to_json``): the compact snapshot plus every referenced body inline,
  each authenticated by digest and size on import. A local snapshot's public JSON is portable,
  so a fresh process can resume it without the original run's memory.
"""

from __future__ import annotations

import json
from typing import Any, Dict, List, Literal, Optional

from pydantic import BaseModel, ConfigDict, Field, PrivateAttr, model_validator

from ai_workflow_engine.models import WorkflowGoal, WorkflowRunContext
from ai_workflow_engine.run_values import ValueRef, ValueReferenceError


SNAPSHOT_SCHEMA_VERSION = "v0.15"
PORTABLE_SNAPSHOT_FORMAT = "portable-machine-snapshot-v0.15"


class MachineSnapshot(BaseModel):
    """Complete, restorable position of a suspended workflow run (current line only).

    v0.11 clean contract (manifest row M6): the schema is versioned and CLOSED — unknown keys are
    rejected, the capturing run's identity (goal/run_context) is REQUIRED, and pre-v0.11 persisted
    snapshots fail with an actionable unsupported-version error instead of being half-read.
    Historical data is inspected with its matching historical tag; the current engine has no
    importer."""

    model_config = ConfigDict(arbitrary_types_allowed=True, extra="forbid")

    schema_version: Literal["v0.15"]
    workflow_id: str
    suspended_node: str
    reason: str = "requires_user_input"
    # S1: every accepted body is a reference into the run's value owner, never inline.
    payload: Optional[ValueRef] = None
    node_outputs: Dict[str, ValueRef] = Field(default_factory=dict)
    node_inputs: Dict[str, ValueRef] = Field(default_factory=dict)
    # S1 (amendment 2 point 2): node id -> the latest admitted resume event it consumed.
    node_events: Dict[str, ValueRef] = Field(default_factory=dict)
    node_status: Dict[str, str] = Field(default_factory=dict)
    routes: Dict[str, str] = Field(default_factory=dict)
    branch_decisions: Dict[str, str] = Field(default_factory=dict)
    eval_counters: Dict[str, Dict[str, int]] = Field(default_factory=dict)
    transition_counts: Dict[str, int] = Field(default_factory=dict)
    attempts: Dict[str, int] = Field(default_factory=dict)
    node_results: List[Dict[str, Any]] = Field(default_factory=list)
    artifacts: List[Any] = Field(default_factory=list)
    plan_artifact: Optional[ValueRef] = None
    usage: Dict[str, Any] = Field(default_factory=dict)
    fallback_reason: Optional[str] = None
    # B-post3: the run's identity travels with the machine position, so resume continues under
    # the SAME goal/constraints/user/delivery/run-id lineage unless the caller overrides them.
    # REQUIRED and TYPED (v0.11, review finding 1): an empty/malformed identity fails at the
    # model — resume can never see a hollow identity and mint a replacement.
    goal: WorkflowGoal
    run_context: WorkflowRunContext
    # W4/R1: the LOGICAL observation position of the run-half that captured this snapshot
    # (segment index within the logical run). Deliberately NOT a physical directory key —
    # physical attempt identity varies per delivery retry, and the machine position must
    # stay byte-identical across retries of the same delivery (W2B reuse). None = the run
    # half executed without observation. Resume derives the continuation's logical index
    # from this field, never from a directory scan.
    segment_index: Optional[int] = Field(default=None, ge=0)
    # W3R.1: a DURABLE suspension's snapshot is sealed to its registered wait — the public
    # resume door rejects it; only the engine's claimed delivery path (which validates an
    # unforgeable in-flight claim) may execute it. None = local wait, public resume as ever.
    durable_wait_id: Optional[str] = None
    # v0.10: cumulative ACTIVE run-budget already consumed when this snapshot was captured,
    # as a DURATION in seconds (never a monotonic timestamp — those are process-local and
    # unsafe to persist). Resume rebuilds the run deadline from the remaining active budget,
    # so time spent suspended at the gate does not count against the run timeout.
    active_elapsed_s: float = Field(default=0.0, ge=0, allow_inf_nan=False, strict=True)
    # Effective total active-run timeout after profile/request intersection. Local resume
    # continues this contract even when the caller omits the original invocation request.
    run_timeout_s: Optional[float] = Field(
        default=None, gt=0, allow_inf_nan=False, strict=True
    )
    # The run value owner this in-process snapshot resolves through (never serialized).
    _values: Any = PrivateAttr(default=None)

    @model_validator(mode="before")
    @classmethod
    def _current_schema_only(cls, data: Any) -> Any:
        if not isinstance(data, dict):
            return data
        found = data.get("schema_version")
        if found != SNAPSHOT_SCHEMA_VERSION:
            raise ValueError(
                f"unsupported machine-snapshot schema: expected "
                f"{SNAPSHOT_SCHEMA_VERSION!r}, got {found!r} — this engine reads only "
                f"current-line snapshots; inspect or resume older data with its matching "
                f"historical engine tag (the current line has no importer)"
            )

        # Recheck R1: the PERSISTED identity is sealed at the DECODE boundary — resume under
        # the exact captured identity or fail before anything executes. The seal applies when
        # identity arrives as RAW WIRE DATA (dicts from JSON — the only shape resume/deliver
        # ever decode). Live in-process capture passes typed WorkflowGoal/WorkflowRunContext
        # instances composed by the engine itself; a discarded CHILD-suspension envelope
        # legitimately pairs the child's goal with the parent's run lineage (B-post3) and is
        # never persisted or resumable, so instance-shaped identity is not wire data and is
        # not re-sealed here. Typed nested models alone cannot provide the wire seal:
        # WorkflowGoal mints goal_id for NEW live goals (correct for live construction, never
        # while decoding), run_context.goal_id is optional for live contexts, and the nested
        # models tolerate unknown keys.
        # Recheck RRR1: each raw side is validated INDEPENDENTLY — a wire-shaped identity gets
        # its decode rules (no minting, no unknown keys) regardless of how the OTHER side is
        # represented, so dict/dict and mixed inputs behave identically. Cross-field equality
        # lives exclusively in the unconditional after-validator.
        def _blank(value: Any) -> bool:
            return value is None or (isinstance(value, str) and not value.strip())

        problems: list[str] = []
        goal_raw = data.get("goal")
        rc_raw = data.get("run_context")
        if isinstance(goal_raw, dict):
            if _blank(goal_raw.get("goal_id")):
                problems.append("goal.goal_id is missing/blank (a snapshot may never mint identity)")
            unknown = set(goal_raw) - set(WorkflowGoal.model_fields)
            if unknown:
                problems.append(f"unknown goal fields: {sorted(unknown)}")
        if isinstance(rc_raw, dict):
            if _blank(rc_raw.get("workflow_id")):
                problems.append("run_context.workflow_id is missing/blank")
            if _blank(rc_raw.get("goal_id")):
                problems.append("run_context.goal_id is missing/blank")
            unknown = set(rc_raw) - set(WorkflowRunContext.model_fields)
            if unknown:
                problems.append(f"unknown run_context fields: {sorted(unknown)}")
        if problems:
            raise ValueError(
                "unsupported machine-snapshot identity: " + "; ".join(problems)
                + " — resume requires the exact captured identity"
            )
        return data

    @model_validator(mode="after")
    def _identity_is_consistent(self) -> "MachineSnapshot":
        """Recheck RR1: identity consistency is an UNCONDITIONAL post-parse invariant — dict,
        typed, and mixed inputs all land here, so no representation can smuggle a conflicting
        or hollow identity into a valid snapshot. (Raw-dict pre-validation above additionally
        blocks decode-time minting and unknown nested keys.)"""

        problems: list[str] = []
        if not (self.goal.goal_id or "").strip():
            problems.append("goal.goal_id is blank")
        if not (self.run_context.workflow_id or "").strip():
            problems.append("run_context.workflow_id is blank")
        rc_goal_id = self.run_context.goal_id
        if not (rc_goal_id or "").strip():
            problems.append("run_context.goal_id is missing/blank")
        elif rc_goal_id != self.goal.goal_id:
            problems.append(
                f"conflicting identities: goal.goal_id={self.goal.goal_id!r} != "
                f"run_context.goal_id={rc_goal_id!r}"
            )
        if self.run_context.workflow_type != self.goal.workflow_type:
            problems.append(
                f"conflicting workflow_type: goal={self.goal.workflow_type!r} != "
                f"run_context={self.run_context.workflow_type!r}"
            )
        if problems:
            raise ValueError(
                "unsupported machine-snapshot identity: " + "; ".join(problems)
                + " — resume requires the exact captured identity"
            )
        for index, row in enumerate(self.node_results):
            if "output" in row:
                raise ValueError(
                    f"node_results[{index}] carries an inline output body; a machine snapshot "
                    "holds output_ref references only"
                )
            if row.get("output_ref") is not None:
                ValueRef.model_validate(row["output_ref"])
            if row.get("aggregate") is not None:
                from ai_workflow_engine.run_values import NodeAggregate

                NodeAggregate.model_validate(row["aggregate"])  # S2: a malformed carrier is refused
            # G2/A1b: a current planner row states its summary explicitly; a corrupt summary
            # (broken count invariant, negative count, unknown key) is refused at load.
            if row.get("kind") == "planner" and "plan_summary" not in row:
                raise ValueError(f"node_results[{index}] planner visit carries no explicit plan_summary")
            if row.get("plan_summary") is not None:
                from ai_workflow_engine.planning import PlanProgressSummary

                PlanProgressSummary.model_validate(row["plan_summary"])
        return self

    # ---- value references ---------------------------------------------------------------
    def value_refs(self) -> List[ValueRef]:
        """Every referenced slot of this position (the snapshot's committed membership)."""

        refs: List[ValueRef] = []
        if self.payload is not None:
            refs.append(self.payload)
        refs.extend(self.node_outputs.values())
        refs.extend(self.node_inputs.values())
        refs.extend(self.node_events.values())
        if self.plan_artifact is not None:
            refs.append(self.plan_artifact)
        for row in self.node_results:
            if row.get("output_ref") is not None:
                refs.append(ValueRef.model_validate(row["output_ref"]))
            for element in (row.get("aggregate") or {}).get("elements") or []:  # S2 visit elements
                refs.append(ValueRef.model_validate(element["ref"]))
        return refs

    @property
    def values_owner(self) -> Any:
        return self._values

    def bind_values(self, owner: Any) -> "MachineSnapshot":
        """Attach the run value owner every referenced slot resolves through."""

        if owner is not None:
            owner.adopt(self.value_refs())
        self._values = owner
        return self

    def to_compact_json(self) -> str:
        """References only: for durable registration where a value store holds the bodies."""

        return self.model_dump_json()

    def to_json(self) -> str:
        """The PORTABLE form: compact snapshot plus every referenced body, digest-checked on
        import. Requires the snapshot's run value owner; raises loudly without it."""

        if self._values is None:
            raise ValueReferenceError(
                "this machine snapshot has no run value owner; export it from the run result "
                "or engine that captured it"
            )
        values = self._values.export_values(self.value_refs())
        return json.dumps(
            {
                "format": PORTABLE_SNAPSHOT_FORMAT,
                "snapshot": self.model_dump(mode="json"),
                "values": values,
            },
            separators=(",", ":"),
            allow_nan=False,
        )


def load_machine_snapshot(text: str) -> MachineSnapshot:
    """Parse either serialized form.

    The PORTABLE form imports its bodies into a fresh memory-only run value owner after
    authenticating each digest and size. The COMPACT form returns an unbound snapshot; the
    caller binds the run's durable value owner (or the resume fails loudly on first read).
    """

    data = json.loads(text)
    if isinstance(data, dict) and data.get("format") == PORTABLE_SNAPSHOT_FORMAT:
        from ai_workflow_engine.run_values import RunValues

        if set(data) != {"format", "snapshot", "values"} or not isinstance(data["values"], dict):
            raise ValueError("malformed portable machine snapshot envelope")
        snapshot = MachineSnapshot.model_validate(data["snapshot"])
        owner = RunValues.memory(snapshot.run_context.workflow_id)
        owner.import_values(data["values"], snapshot.value_refs())
        return snapshot.bind_values(owner)
    return MachineSnapshot.model_validate(data)
