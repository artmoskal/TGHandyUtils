"""Executable workflow runtime.

``WorkflowExecutor`` is the run/resume coordinator. It composes dedicated owners for machine
compilation, node execution, suspension registration, and result assembly while keeping LangGraph
an internal backend. Products see only ``WorkflowBuilder``/``WorkflowEngine``.

Control loops that are naturally node-local (retry, evaluator retry/retrace, fan-out gather) stay
inside the relevant node. The compiled graph therefore remains a predictable DAG with explicit,
bounded back-edges only where a workflow declares graph-level retrace.

Public concepts: ``WorkflowExecutor``, ``NodeResult``, ``WorkflowRunResult``,
``UnsupportedNodeError``, ``CapabilityBindingError``.

S1 reference-backed state: accepted bodies are ``ValueRef`` s owned by the run session's
``RunValues``; nodes select private decodes and results expose selected reads plus an explicit
lossless ``export_full()``.
"""

from __future__ import annotations

import asyncio
from contextvars import ContextVar
from typing import Any, Callable, Dict, List, Optional, TypedDict

from pydantic import field_validator, model_validator, BaseModel, ConfigDict, Field, PrivateAttr

from ai_workflow_engine.engine.capabilities import CapabilityRuntime

# R-C2-2: private staging channel for authored-flow run-birth provenance. ONLY
# WorkflowEngine.run_authored_flow may set it; the executor consumes it exactly once per run.
# It is deliberately NOT a run() parameter — a caller-forged flow:authored event must not be
# expressible through any public signature.
_AUTHORED_PROVENANCE: ContextVar[Optional[Dict[str, Any]]] = ContextVar(
    "ai_workflow_engine_authored_provenance", default=None
)
from ai_workflow_engine.engine.runner import WorkflowRunner
from ai_workflow_engine.child_window import ChildWorkflowWindow
from ai_workflow_engine.machine_compiler import WorkflowMachineCompiler
from ai_workflow_engine.node_services import (
    ExecutorNodeServices,
    NodeSchedulingRuntime,
)
from ai_workflow_engine.node_replay import NodeReplayRuntime
from ai_workflow_engine.node_timing import TraceTiming
from ai_workflow_engine.result_assembly import RunResultAssembler
from ai_workflow_engine.nodes import NODE_HANDLERS
from ai_workflow_engine.run_session import child_trace_slice, WorkflowRunSession
from ai_workflow_engine._runtime_state import (
    CONTEXT,
    current_run_session,
    RUNNING_PAYLOAD,
    observation_capture_scope,
    retrace_provenance_scope,
    run_session_scope,
    run_values_scope,
)
from ai_workflow_engine.models import (
    CapabilityContext,
    WorkflowArtifact,
    WorkflowResultStatus,
    WorkflowTraceEvent,
    WorkflowUsageSummary,
)
from ai_workflow_engine.planning import PlanProgressSummary
from ai_workflow_engine.snapshot import MachineSnapshot
from ai_workflow_engine.run_values import (
    NodeAggregate, RunValues, RunValuesBinding, ValueRef, ValueReferenceError, compose_aggregate,
)
from ai_workflow_engine import run_state
from ai_workflow_engine.suspension import SuspensionCoordinator
from ai_workflow_engine.wait_contract import WaitHandle
from ai_workflow_engine.workflow import WorkflowDefinition, WorkflowNode, declared_step_bound

class WorkflowState(TypedDict, total=False):
    """LangGraph state schema. Every key is declared so LangGraph propagates it across nodes
    (an undeclared key on a plain ``dict`` schema would be dropped by the channel layer).
    Keys ``workflow_context``/``workflow_goal``/``usage_summary`` are injected by ``WorkflowRunner``.
    """

    payload: Any
    engine_context: Any
    node_outputs: Dict[str, Any]
    node_inputs: Dict[str, Any]
    # S1 (amendment 2 point 2): node id -> the latest admitted resume event it consumed.
    node_events: Dict[str, Any]
    node_results: List[Any]
    node_status: Dict[str, str]
    branch_decisions: Dict[str, str]
    routes: Dict[str, str]
    transition_counts: Dict[str, int]
    eval_counters: Dict[str, Dict[str, int]]
    attempts: Dict[str, int]
    artifacts: List[Any]
    status: str
    error: Optional[str]
    fallback_reason: Optional[str]
    workflow_context: Any
    workflow_goal: Any
    usage_summary: Any
    plan_artifact: Any
    resume_suspended_node: Optional[str]
    resume_event: Any
    machine_replay_done: bool
    # v0.10: {"target": <node id>, "provenance": RetraceProvenance} set by the evaluate
    # retrace route; consumed exactly once when the target node re-runs.
    pending_retrace_provenance: Any
    fanout_progress: Dict[str, Any]
    pending_invocations: Dict[str, Any]
    resume_cursor_position: str


class UnsupportedNodeError(ValueError):
    """Raised/surfaced when a node kind has no executor handler."""


class CapabilityBindingError(ValueError):
    """Raised/surfaced when a node binds to a capability/subworkflow that is not registered."""


class NodeResult(BaseModel):
    """Completed execution record for one node (one entry per node visit)."""

    node_id: str
    kind: str
    status: str
    # S1: the visit's published output (every recorded output is published, None included).
    output_ref: Optional[ValueRef] = None
    branch_label: Optional[str] = None
    error: Optional[str] = None
    fallback_reason: Optional[str] = None
    attempts: int = 1
    artifact_ids: List[str] = Field(default_factory=list)
    # S2: a planner/fanout visit's committed elements (key -> reference); None otherwise.
    aggregate: Optional[NodeAggregate] = None
    # S2-R1: a BRANCH visit passes the value it selected on as the running payload; this is the
    # index (in the same visit list) of the visit that produced that value, None when no visit
    # did (the run input). Every other visit's own output is the running payload after it.
    payload_source: Optional[int] = Field(default=None, ge=0)
    # G2: a PLANNER visit's compact task-status counts of the plan it committed; an explicit
    # None when it committed no valid plan. Display/progress data, never recovery authority.
    plan_summary: Optional[PlanProgressSummary] = None

    @model_validator(mode="after")
    def _planner_rows_carry_their_summary(self) -> "NodeResult":
        """G2/A1b: every current planner row states its summary explicitly (object or None), so a
        row without the field is unsupported older data, never a silent "no plan"; other kinds
        never carry one."""

        if self.kind == "planner" and "plan_summary" not in self.model_fields_set:
            raise ValueError(f"planner visit {self.node_id!r} must carry an explicit plan_summary")
        if self.kind != "planner" and self.plan_summary is not None:
            raise ValueError(f"only a planner visit carries a plan_summary (got {self.kind!r})")
        return self


class WorkflowRunResult(BaseModel):
    """Terminal result envelope of a workflow run (product-neutral)."""

    model_config = ConfigDict(arbitrary_types_allowed=True)

    workflow_id: str
    status: WorkflowResultStatus = "completed"
    # S1 compact result: the final output is a reference; read it with read_output().
    output_ref: Optional[ValueRef] = None
    # S1 (amendment 2 point 2): every ACCEPTED INPUT slot this return references, so its
    # association binds them: "__input__" (the run input), "plan_artifact" where present,
    # "node_inputs.<node>" (each node's latest selected input) and "node_events.<node>"
    # (the latest admitted resume event each resumed node consumed).
    input_refs: Dict[str, ValueRef] = Field(default_factory=dict)
    error: Optional[str] = None
    fallback_reason: Optional[str] = None
    node_results: List[NodeResult] = Field(default_factory=list)
    artifacts: List[WorkflowArtifact] = Field(default_factory=list)
    usage: WorkflowUsageSummary = Field(default_factory=WorkflowUsageSummary)
    trace: List[WorkflowTraceEvent] = Field(default_factory=list)
    # Where this run's durable observation bundle lives (set when a bundle was attached).
    observation_bundle_path: Optional[str] = None
    # LOCAL suspension: set ONLY when status == "requires_user_input" AND the wait is a
    # LocalWaitPolicy — feed it back through engine.resume(snapshot, event). Registered
    # DURABLE waits expose wait_handle INSTEAD (C1/W1.4): exactly one of the two, never both.
    snapshot: Optional[MachineSnapshot] = None
    # W1R.2b: GENUINELY typed — runtime validation, static consumers, and the generated
    # JSON schema all see the same WaitHandle contract (tiny contract leaf; the full waits
    # module stays out of the simple tier).
    wait_handle: Optional[WaitHandle] = None
    # Serializable run binding (namespace/incarnation/committed record); never a path or a
    # store object. The in-process value owner itself is private.
    values: Optional[RunValuesBinding] = None
    _values: Any = PrivateAttr(default=None)

    @model_validator(mode="after")
    def _status_dependent_wait_door(self) -> "WorkflowRunResult":
        return self._assert_wait_doors()

    def _assert_wait_doors(self) -> "WorkflowRunResult":
        """W1R.2 invariant: requires_user_input carries EXACTLY ONE public door (local
        snapshot XOR durable handle); every other status carries NEITHER."""

        has_snapshot = self.snapshot is not None
        has_handle = self.wait_handle is not None
        if self.status == "requires_user_input":
            if has_snapshot == has_handle:  # both or neither
                raise ValueError(
                    "requires_user_input must carry exactly one public wait door — "
                    f"snapshot={has_snapshot}, wait_handle={has_handle}"
                )
        elif has_snapshot or has_handle:
            raise ValueError(
                f"status {self.status!r} must carry no wait door — "
                f"snapshot={has_snapshot}, wait_handle={has_handle}"
            )
        return self

    def model_copy(self, *, update: Optional[Dict[str, Any]] = None, deep: bool = False) -> "WorkflowRunResult":
        # W1R.2b: copies are FULLY validated — reconstruction through the constructor runs
        # every field validator and the status XOR on the ACTUAL objects (no serialization),
        # so no engine or public update path can smuggle a forged handle or invalid status.
        copied = super().model_copy(update=update, deep=deep)
        rebuilt = WorkflowRunResult(**{name: getattr(copied, name) for name in WorkflowRunResult.model_fields})
        rebuilt._values = self._values
        return rebuilt

    def node(self, node_id: str) -> Optional[NodeResult]:
        for record in reversed(self.node_results):
            if record.node_id == node_id:
                return record
        return None

    # ---- S1 selected reads and explicit lossless export --------------------------------
    def _decode(self, ref: Optional[ValueRef], model: Optional[type] = None) -> Any:
        if ref is None:
            value = None
        else:
            if self._values is None:
                raise ValueReferenceError(
                    "this run result is not bound to its run's values; rebind it with "
                    "engine.bind_result(...) on an engine configured with its store"
                )
            value = self._values.resolve(ref)
        return model.model_validate(value) if model is not None else value

    def _visit_value(self, record: "NodeResult", model: Optional[type] = None) -> Any:
        """One visit's value: an aggregate visit is composed from ITS OWN committed elements."""

        if record.aggregate is None:
            return self._decode(record.output_ref, model)
        value = compose_aggregate(record.aggregate, self._decode(record.output_ref), self._decode)
        return model.model_validate(value) if model is not None else value

    def read(self, node_id: str, model: Optional[type] = None) -> Any:
        """Decode the LATEST RECORDED visit of ``node_id`` whatever its status — the same
        record :meth:`node` selects. ``model`` validates the decoded JSON into that type. An
        aggregate (planner/fanout) visit is a WHOLE read: every element is decoded."""

        record = self.node(node_id)
        if record is None:
            raise KeyError(f"node {node_id!r} has no recorded visit in this result")
        return self._visit_value(record, model)

    def read_item(self, node_id: str, key: Any, model: Optional[type] = None) -> Any:
        """Decode ONE element of the latest planner/fanout visit of ``node_id`` — a plan's task
        output by key (``"<planner>.<task>"``) or a fanout item by input index — without
        decoding any sibling."""

        record = self.node(node_id)
        if record is None:
            raise KeyError(f"node {node_id!r} has no recorded visit in this result")
        if record.aggregate is None:
            raise KeyError(f"node {node_id!r} latest visit is not a planner/fanout aggregate")
        wanted = str(key)
        for element in record.aggregate.elements:
            if element.key == wanted:
                return self._decode(element.ref, model)
        raise KeyError(f"node {node_id!r} latest visit has no element {wanted!r}")

    def read_output(self, model: Optional[type] = None) -> Any:
        """Decode the run's final output (the running payload when the run returned). When its
        committed producer -- the last visit, or the visit a final branch passed on -- is an
        aggregate visit with exactly this output, it is composed from that visit's elements;
        a value no visit produced (the run input, a recursion-fallback value) stays ordinary."""

        from ai_workflow_engine.node_services import source_visit

        index = source_visit(self.node_results, None, None)
        producer = self.node_results[index] if index is not None else None
        if producer is not None and producer.aggregate is not None and producer.output_ref == self.output_ref:
            return self._visit_value(producer, model)
        return self._decode(self.output_ref, model)

    def export_full(self) -> Dict[str, Any]:
        """Explicit LOSSLESS export: every visit's decoded output in order, the final output,
        all metadata/statuses, artifacts, usage, trace and the full wait door (a local
        snapshot in its portable form). Costs the size of everything it decodes."""

        data = self.model_dump(mode="json", exclude={"output_ref", "node_results", "snapshot"})
        data["output"] = self.read_output()
        data["node_results"] = [
            {**row.model_dump(mode="json", exclude={"output_ref"}), "output": self._visit_value(row)}
            for row in self.node_results
        ]
        import json as _json

        data["snapshot"] = _json.loads(self.snapshot.to_json()) if self.snapshot is not None else None
        return data


class WorkflowExecutor:
    """Compile + run workflow definitions on a single shared execution backend.

    The same executor instance runs every workflow (Anki, GoPro inventory, MageQA audit,
    calendar) — that single-executor invariant is the contract's central proof.
    """

    def __init__(
        self,
        runtime: CapabilityRuntime,
        *,
        subworkflows: Optional[Dict[str, WorkflowDefinition]] = None,
        config: Any = None,
    ) -> None:
        self.runtime = runtime
        self.subworkflows = subworkflows or {}
        self.runner = WorkflowRunner(config, trace_sink=runtime.trace_sink)
        self._bound_loop: Optional[asyncio.AbstractEventLoop] = None
        # ModelProfile registry for declarative per-node model binding (set by WorkflowEngine).
        self._model_profiles: Dict[str, Any] = {}
        self._node_scheduling = NodeSchedulingRuntime()
        self._node_services: ExecutorNodeServices = ExecutorNodeServices(
            runtime=runtime,
            subworkflows=self.subworkflows,
            model_profiles=self._model_profiles,
            child_run=self._run_inner,
            node_result_factory=NodeResult,
            capability_binding_error=CapabilityBindingError,
            scheduling=self._node_scheduling,
            progress_recorder=self._record_progress,
        )
        self._suspension = SuspensionCoordinator(runtime)
        self._checkpoint_store: Any = None
        self._child_window = ChildWorkflowWindow(runtime)
        self._results = RunResultAssembler(
            runtime=runtime,
            result_factory=WorkflowRunResult,
            suspension=self._suspension,
        )
        # Node-kind handler table. Kinds present here are *implemented*; any valid-but-absent
        # kind fails loudly (never silently downgraded). Phases register more kinds.
        handlers = dict(NODE_HANDLERS)
        self._compiler = WorkflowMachineCompiler(
            runtime=runtime,
            handlers=handlers,
            node_services=self._node_services,
            replay_runtime=NodeReplayRuntime(runtime, progress_recorder=self._record_progress),
            state_schema=WorkflowState,
            subworkflows=self.subworkflows,
            model_profiles=self._model_profiles,
            unsupported_node_error=UnsupportedNodeError,
        )

    def _record_progress(self, definition: Any, node: Any, state: Dict[str, Any], *, position: str = "after", usage_only: bool = False) -> None:
        if self.checkpoint_store is None:
            return
        from ai_workflow_engine._runtime_state import current_run_session
        from ai_workflow_engine.engine.checkpoints import CompiledProgressJournal

        session = current_run_session()
        if session is None:
            raise RuntimeError("native progress requires the active execution session")
        if session.workflow_id != definition.workflow_id:
            # An opaque child commits at its declared parent boundary, not into
            # the root's native machine position from arbitrary Python locals.
            return
        # One lock from reading the state to saving the row, so rows stay in order.
        with session.progress_lock, TraceTiming(self.runtime, node, phase="progress", metadata={
            "position": position, "usage_only": usage_only,
        }):
            journal = getattr(session, "_native_progress_journal", None)
            if journal is None:
                journal = CompiledProgressJournal(self.checkpoint_store)
                session._native_progress_journal = journal
            if usage_only:
                journal.record_usage(
                    run_id=session.run_context.workflow_id, node_id=node.id,
                    usage=session.usage_summary, active_elapsed_s=session.active_elapsed_s(),
                    pending_invocations=state.get("pending_invocations", {}),
                    limits=state[CONTEXT].limits,
                )
                return
            if position == "before" and node.kind == "subworkflow":
                # A completed child is reusable at its parent boundary, but there is
                # no persisted nested stack/cursor. Loss INSIDE an opaque child must
                # not silently repeat unknown descendant effects.
                state.setdefault("pending_invocations", {})[f"child:{node.id}"] = {
                    "node_id": node.id, "kind": "subworkflow", "recovery": "never",
                }
            snapshot = self._suspension.build_snapshot(definition, node.id, state, session)
            journal.record(
                definition, snapshot, position=position,
                fanout_progress=state.get("fanout_progress", {}),
                pending_invocations=state.get("pending_invocations", {}),
                delivery=getattr(state.get(CONTEXT), "metadata", {}).get("wait_delivery"),
                limits=state[CONTEXT].limits,
                time_recovery=getattr(session, "_time_recovery", None),
                values_incarnation=getattr(session.values, "incarnation", None),
                pending_retrace=state.get("pending_retrace_provenance"),
            )

    @property
    def checkpoint_store(self) -> Any:
        return self._checkpoint_store

    @checkpoint_store.setter
    def checkpoint_store(self, store: Any) -> None:
        self._checkpoint_store = store
        self._compiler.progress_enabled = store is not None
        self._node_services.set_checkpoint_store(store)
        self._suspension.checkpoint_store = store

    @property
    def model_profiles(self) -> Dict[str, Any]:
        return self._model_profiles

    @model_profiles.setter
    def model_profiles(self, profiles: Dict[str, Any]) -> None:
        self._model_profiles = profiles
        if hasattr(self, "_node_services"):
            self._node_services.set_model_profiles(profiles)
        if hasattr(self, "_compiler"):
            self._compiler.set_model_profiles(profiles)

    @property
    def scheduler(self) -> Any:
        """The shared scheduler, exposed for runtime inspection and policy tests."""

        return self._node_scheduling.scheduler

    @property
    def wait_runtime(self) -> Any:
        return self._suspension.wait_runtime

    @wait_runtime.setter
    def wait_runtime(self, wait_runtime: Any) -> None:
        self._suspension.set_wait_runtime(wait_runtime)
        if hasattr(self, "_compiler"):
            self._compiler.set_wait_runtime(wait_runtime)

    # ---------------------------------------------------------------- public API
    def supported_kinds(self) -> set[str]:
        return self._compiler.supported_kinds()

    def register_subworkflow(self, definition: WorkflowDefinition) -> None:
        self._compiler.register_subworkflow(definition)

    async def _recover_registration(
        self, definition: WorkflowDefinition, payload: Any, context: CapabilityContext,
    ) -> Optional[MachineSnapshot]:
        return await self._suspension.recover_registration(definition, payload, context)

    async def run(
        self,
        definition: WorkflowDefinition,
        payload: Any,
        context: CapabilityContext,
        *,
        recursion_fallback: Optional[Callable[..., Any]] = None,
        recursion_limit: Optional[int] = None,
        observation_bundle: Any = None,
        terminal_status: Optional[Callable[[WorkflowRunResult], Optional[str]]] = None,
    ) -> WorkflowRunResult:
        """Execute ``definition`` from ``payload`` under ``context`` and return the envelope.

        A4 (single bundle owner): pass ``observation_bundle`` and the RUN SESSION owns its
        lifecycle — finalized exactly once with the run's true terminal status, including
        when the run raises. ``terminal_status`` is the narrow product hook: it sees the
        finished envelope and may override the archived status (e.g. product post-validation
        deciding "failed") BEFORE the bundle is finalized — the durable record never says
        completed for a user-visible failure.
        """

        self._bind_or_validate_event_loop()
        # Pre-flight: bindings and node kinds must resolve, or fail loudly + trace (no run).
        binding_error = self._preflight(definition)
        if binding_error is not None:
            envelope = self._results.failed(definition, binding_error)
            if observation_bundle is not None:
                WorkflowRunSession(
                    workflow_id=definition.workflow_id,
                    context=context,
                    definition=definition,
                    bundle=observation_bundle,
                ).close("failed")
            return envelope

        compiled = self.compile(definition)
        limit = recursion_limit or self._recursion_limit(definition, context)
        graph_config = {"recursion_limit": limit}
        # H2: one session per run — the single home for run identity + usage aggregation
        # + the run-scoped trace buffer the envelope reads (B6/B7).
        session = WorkflowRunSession(
            workflow_id=definition.workflow_id,
            context=context,
            definition=definition,
            bundle=observation_bundle,
            capture_active_time=self.checkpoint_store is not None,
            values=self._values_for(str(context.run_context.workflow_id)),
        )
        # Top-level run: WorkflowRunner installs the usage/budget scope + lifecycle logging.
        try:
            with observation_capture_scope(self.runtime.observation), run_session_scope(session):
                recovered = await self._recover_registration(definition, payload, context)
                recovered_state = (
                    run_state.waiting_state(recovered, context, session.values)
                    if recovered is not None else None
                )
                if recovered_state is not None:
                    session.usage_summary = recovered_state["usage_summary"]
                session.start_execution_window(
                    run_timeout_s=context.limits.timeout_s if context.limits else None,
                    prior_active_elapsed_s=recovered.active_elapsed_s if recovered is not None else 0.0,
                    completion_reserve_s=getattr(
                        self.runner, "graph_cancellation_grace_s", 0.0
                    ),
                )
                # Run-birth provenance (R7+R12+R-C2-2): engine-owned and UNFORGEABLE from the
                # public surface — no run() parameter carries it. run_authored_flow stages the
                # typed payload in a module-private context variable; the executor CONSUMES it
                # exactly once here (so nested/subsequent runs in the same context never
                # inherit it), byte-checks it, and constructs the ONE event itself (fresh
                # event id, run-id stamped, inside the session).
                _authored_provenance = _AUTHORED_PROVENANCE.get()
                if _authored_provenance is not None:
                    _AUTHORED_PROVENANCE.set(None)  # consume-once
                    from ai_workflow_engine.byte_safety import assert_byte_safe

                    assert_byte_safe(
                        dict(_authored_provenance), mode="prompt", path="authored_provenance"
                    )
                    self.runtime.trace_sink.record(
                        WorkflowTraceEvent(
                            node=definition.workflow_id,
                            decision="flow:authored",
                            # the announcement is terminal the instant it is recorded — NEW
                            # events carry the TYPED lifecycle; string inference is legacy-only
                            node_status="completed",
                            run_id=str(context.run_context.workflow_id),
                            metadata=dict(_authored_provenance),
                        )
                    )
                # Exact re-registration exposes the existing suspension without
                # executing any graph node or writing outside its native claim.
                final_state = recovered_state
                if final_state is None:
                    final_state = await self.runner.run(
                        compiled,
                        run_state.fresh_state(payload, context, session.values),
                        workflow_type=context.goal.workflow_type,
                        goal=context.goal,
                        graph_config=graph_config,
                        recursion_fallback=recursion_fallback,
                        session=session,
                    )
                # W2.3: durable suspensions register BEFORE anything is exposed. A
                # registration failure converts the run to FAILED with NO public wait door
                # (the bundle finalizes failed; no orphan snapshot/handle is representable).
                durable_handle, final_state = await self._suspension.register_or_fold(
                    definition, final_state, context, session
                )
        except asyncio.CancelledError as cancellation:
            try:
                self._close_cancelled_session(session, definition)
            except Exception as finalization_error:
                raise finalization_error from cancellation
            raise
        except Exception:
            # The run raised: the bundle must still close, truthfully, as failed.
            session.close("failed")
            raise
        envelope = self._results.envelope(
            definition, final_state, session=session, durable_handle=durable_handle)
        if terminal_status is not None:
            envelope = await self._results.project_terminal_status(
                session,
                envelope,
                terminal_status,
            )
        return self._bind_return(definition, self._finalize_result(session, envelope), session, context)

    async def _run_inner(
        self,
        definition: WorkflowDefinition,
        payload: Any,
        context: CapabilityContext,
    ) -> WorkflowRunResult:
        """Run a child workflow inside the parent's already-installed usage/budget scope.

        Used by subworkflow nodes so child metered calls aggregate into the parent's usage
        summary (shared budget) instead of opening a fresh scope.

        This is the UNIVERSAL child-workflow boundary (declared subworkflow nodes AND
        workflows registered as ordinary capabilities), so it also owns retrace isolation
        (C1, FENCE-4): a retraced PARENT's ambient provenance is shielded to ``None`` for
        the entire child preflight/compile/run/envelope path — child node invocations never
        see parent provenance, while a child-internal retrace still publishes its own inside
        the shield. The parent's value is restored on every exit path by the scope owner.
        """

        self._bind_or_validate_event_loop()
        with retrace_provenance_scope(None):
            # CXR-1: the boundary owns BOTH provenance surfaces — the ambient scope above
            # AND any explicit stale value already carried by the incoming context. The
            # built-in doors build fresh child contexts, but the universal owner must not
            # depend on caller discipline.
            if getattr(context, "retrace_provenance", None) is not None:
                context = context.model_copy(update={"retrace_provenance": None})
            binding_error = self._preflight(definition)
            if binding_error is not None:
                return self._results.failed(definition, binding_error)
            compiled = self.compile(definition)
            graph_config = {"recursion_limit": self._recursion_limit(definition, context)}
            with observation_capture_scope(self.runtime.observation):
                session = current_run_session()
                values = (
                    session.values
                    if session is not None and session.values is not None
                    else RunValues.memory(str(context.run_context.workflow_id))
                )
                child_state = run_state.fresh_state(payload, context, values)
                if session is not None:
                    # Child workflows share the parent's usage/budget scope. Carry that same
                    # summary into the child envelope too; an empty fabricated summary would
                    # make nested costs look like zero and emit a false plumbing warning on
                    # every run.
                    child_state["usage_summary"] = session.usage_summary
                    child_state["workflow_context"] = session.run_context
                child_decision = self._child_window.resolve(definition, session)
                # The child's nodes resolve through the SAME owner its envelope reports: the
                # session's (shared with the parent) or, invoked outside any run, its own.
                with run_values_scope(values), child_trace_slice() as child_events:
                    if child_decision is None:
                        final_state = await compiled.ainvoke(child_state, config=graph_config)
                    else:
                        final_state = await self._child_window.run_bounded(
                            definition,
                            lambda: compiled.ainvoke(child_state, config=graph_config),
                            child_state,
                            child_decision,
                        )
            return self._results.envelope(definition, final_state, child_trace=child_events, values=values)

    async def resume(
        self,
        definition: WorkflowDefinition,
        snapshot: MachineSnapshot,
        event_payload: Any,
        context: CapabilityContext,
        observation_bundle: Optional[Any] = None,
        *,
        time_recovery: Any = None,
        time_recovery_reenter: bool = False,
    ) -> WorkflowRunResult:
        """Continue a suspended machine: fast-forward replay (zero re-execution — recorded routes
        steer the compiled graph) to the suspended node, execute it live with the resume event,
        then run on normally. Restored usage seeds the run scope, so budgets stay cumulative."""

        # W3.2/W3.4: durable deliveries arrive wrapped — unwrap ONCE here so the whole
        # resumed run (not just the wait node) carries the stable wait/event-derived
        # idempotency context, and the wait node sees only the inner payload.
        if isinstance(event_payload, dict) and "__wait_delivery__" in event_payload:
            delivery = event_payload["__wait_delivery__"]
            # W3R.1: the claim token is a door credential, not run context — it must not
            # leak into capability metadata or traces.
            exposed = {k: v for k, v in dict(delivery).items()
                       if k not in {"claim_token", "time_recovery", "origin_segment_index"}}
            context = context.model_copy(
                update={
                    "metadata": {
                        **context.metadata,
                        "wait_idempotency": f"{delivery['wait_id']}:{delivery['event_id']}",
                        "wait_delivery": exposed,
                    }
                }
            )
            event_payload = event_payload.get("payload")
        def _close_failed_bundle() -> None:
            # F8/R0: builder.resume creates the bundle directory EAGERLY, so every exit
            # path from here on must finalize it — an unfinalized directory is invisible
            # to retention forever. Mirrors run()'s preflight/raise handling.
            if observation_bundle is not None:
                WorkflowRunSession(
                    workflow_id=definition.workflow_id,
                    context=context,
                    definition=definition,
                    bundle=observation_bundle,
                ).close("failed")

        try:
            if snapshot.workflow_id != definition.workflow_id:
                raise ValueError(
                    f"snapshot is for workflow '{snapshot.workflow_id}', not '{definition.workflow_id}'"
                )
            if not snapshot.suspended_node:
                raise ValueError("snapshot has no suspended node — only suspended runs can resume")
            self._bind_or_validate_event_loop()
            binding_error = self._preflight(definition)
        except Exception:
            _close_failed_bundle()
            raise
        if binding_error is not None:
            _close_failed_bundle()
            return self._results.failed(definition, binding_error)
        compiled = self.compile(definition)
        values = self._resume_values(snapshot, context)
        fanout_progress = pending_invocations = cursor_position = pending_retrace = None
        if self.checkpoint_store is not None and context.run_context.workflow_id == snapshot.run_context.workflow_id:
            from ai_workflow_engine.engine.checkpoints import CompiledProgressJournal

            journal = CompiledProgressJournal(self.checkpoint_store)
            # This path needs restored progress controls, not a second live machine.
            saved = journal.restore_progress(definition, snapshot)
            fanout_progress = saved.data.get("fanout_progress", {})
            pending_invocations = saved.data.get("pending_invocations", {})
            pending_retrace = saved.data.get("pending_retrace")
            delivery = context.metadata.get("wait_delivery")
            if delivery and saved.data.get("delivery", {}).get("wait_id") == delivery.get("wait_id"):
                cursor_position = saved.data["cursor"]["position"]
            if (time_recovery is not None
                    and saved.data.get("delivery", {}).get("wait_id") == time_recovery.amendment.source_wait_id):
                # The source may have committed an accepted boundary before the
                # graph window expired. Never repeat an already-completed step.
                cursor_position = saved.data["cursor"]["position"]
            if time_recovery_reenter:
                cursor_position = "before"
                # A round that an evaluator ended stays ended: the step starts its next one.
                if fanout_progress.get(snapshot.suspended_node, {}).get("phase", "corrected") != "corrected":
                    fanout_progress[snapshot.suspended_node] = {
                        **fanout_progress[snapshot.suspended_node], "phase": "running"}
        try:
            state = run_state.continuation_state(
                snapshot, context, values,
                event_payload=event_payload,
                fanout_progress=fanout_progress,
                pending_invocations=pending_invocations,
                pending_retrace=pending_retrace,
                cursor_position=cursor_position,
            )
        except Exception:
            # The resume event is admitted here: a refusal is an exit path of this resume,
            # so the eagerly created bundle is finalized like every other one (F8/R0).
            _close_failed_bundle()
            raise
        restored_usage = (
            WorkflowUsageSummary.model_validate(snapshot.usage) if snapshot.usage else None
        )
        # H2: resume rebuilds the session from the snapshot — budgets stay cumulative.
        session = WorkflowRunSession(
            workflow_id=definition.workflow_id,
            context=context,
            usage_summary=restored_usage,
            definition=definition,
            # Q-R5: the RESUMED half is a run too — it gets its own observation bundle, so
            # the suspend→resume lifecycle is inspectable end to end, not only in memory.
            bundle=observation_bundle,
            # Caller cancellation has no final graph envelope. Seed the run-owned journal
            # from the snapshot so pre-suspension evidence and newly completed artifacts are
            # finalized together in this continuation segment.
            artifacts=state["artifacts"],
            capture_active_time=self.checkpoint_store is not None,
            values=values,
        )
        session._time_recovery = time_recovery
        try:
            with observation_capture_scope(self.runtime.observation), run_session_scope(session):
                session.start_execution_window(
                    run_timeout_s=context.limits.timeout_s if context.limits else None,
                    prior_active_elapsed_s=getattr(snapshot, "active_elapsed_s", 0.0) or 0.0,
                    completion_reserve_s=getattr(
                        self.runner, "graph_cancellation_grace_s", 0.0
                    ),
                )
                # Recorded inside the session scope so the resumed-run envelope carries it too.
                self.runtime.trace_sink.record(
                    WorkflowTraceEvent(
                        node=snapshot.suspended_node,
                        decision="machine:resumed",
                        run_id=context.run_context.workflow_id,
                        metadata={
                            "workflow_id": definition.workflow_id,
                            "completed_nodes": len(snapshot.node_results),
                        },
                    )
                )
                final_state = await self.runner.run(
                    compiled,
                    state,
                    workflow_type=context.goal.workflow_type,
                    goal=context.goal,
                    graph_config={"recursion_limit": self._recursion_limit(definition, context)},
                    session=session,
                )
                # W4.2 (closing a W3 gap): a resumed run that suspends at the NEXT durable
                # wait registers it under the SAME W2.3 contract as run() — chained/repeated
                # waits get handles; an unregistered raw snapshot is never exposed.
                durable_handle, final_state = await self._suspension.register_or_fold(
                    definition, final_state, context, session
                )
        except asyncio.CancelledError as cancellation:
            try:
                self._close_cancelled_session(session, definition)
            except Exception as finalization_error:
                raise finalization_error from cancellation
            raise
        except Exception:
            # F8/R0: a raising resume must still finalize its bundle truthfully (run() parity).
            session.close("failed")
            raise
        envelope = self._results.envelope(
            definition, final_state, session=session, durable_handle=durable_handle)
        return self._bind_return(definition, self._finalize_result(session, envelope), session, context)

    def _bind_or_validate_event_loop(self) -> None:
        current = asyncio.get_running_loop()
        if self._bound_loop is None or self._bound_loop.is_closed():
            self._bound_loop = current
            return
        if self._bound_loop is not current:
            raise RuntimeError(
                "This WorkflowExecutor is bound to one event loop; from other threads/loops use "
                "asyncio.run_coroutine_threadsafe(engine.run(...), engine_loop)"
            )

    def _values_for(self, run_id: str) -> RunValues:
        """The run's ONE value owner: its durable store when configured, else memory only."""

        if self.checkpoint_store is None:
            return RunValues.memory(run_id)
        from ai_workflow_engine.engine.checkpoints import CompiledProgressJournal

        return RunValues(
            self.checkpoint_store, run_id, durable=True,
            incarnation=CompiledProgressJournal(self.checkpoint_store).values_incarnation(run_id),
        )

    def _resume_values(self, snapshot: MachineSnapshot, context: CapabilityContext) -> RunValues:
        """The resuming run's ONE value owner, holding every body its snapshot references.

        Unchanged identity reuses the snapshot's owner (or the run's durable owner for a
        compact snapshot). Where they differ, the referenced bodies are published into the
        resuming run's owner, each verified against its reference: a PORTABLE snapshot resumed
        where the run has a durable store keeps that store's owner and saved incarnation, and
        a deliberate fork (full replacement goal, new run identity) carries the accepted
        history it references into its own run, leaving the source run untouched.
        """

        run_id = str(context.run_context.workflow_id)
        source = snapshot.values_owner
        if source is None:
            if self.checkpoint_store is None:
                raise ValueReferenceError(
                    "this machine snapshot is in its COMPACT form and this engine has no value store "
                    "for its run; resume the portable form (snapshot.to_json()) instead"
                )
            source_id = str(snapshot.run_context.workflow_id)
            if source_id == run_id:
                return self._values_for(run_id)
            source = self._values_for(source_id)
            source.adopt(snapshot.value_refs())
        elif source.namespace == run_id and (self.checkpoint_store is None or source.durable):
            return source
        target = self._values_for(run_id)
        for ref in snapshot.value_refs():
            if target.publish_projection(source.resolve(ref)) != ref:
                raise ValueReferenceError("resumed snapshot value does not match its reference")
        return target

    def _bind_return(
        self,
        definition: WorkflowDefinition,
        envelope: WorkflowRunResult,
        session: WorkflowRunSession,
        context: CapabilityContext,
    ) -> WorkflowRunResult:
        """Name the EXACT record this compact return binds to (plan amendment 2)."""

        from ai_workflow_engine.result_binding import (
            association_digest,
            attach_record,
            registration_association,
            result_association,
        )
        from ai_workflow_engine.run_values import CommittedRecordRef

        if envelope.values is None:
            return envelope
        if envelope.wait_handle is not None:
            handle = envelope.wait_handle
            association = registration_association(
                status=envelope.status,
                output_ref=envelope.output_ref,
                node_results=[row.model_dump(mode="json") for row in envelope.node_results],
                input_refs=envelope.input_refs,
                wait_id=handle.wait_id,
                registration_id=handle.registration_id,
            )
            return attach_record(envelope, CommittedRecordRef(
                kind="wait_registration",
                identity={"wait_id": handle.wait_id, "registration_id": handle.registration_id},
                digest=association_digest(association),
            ))
        if context.metadata.get("wait_delivery"):
            # A claimed delivery's record is its committed outcome; the wait runtime names it.
            return envelope
        association = result_association(envelope)
        if self.checkpoint_store is not None and session.values is not None and session.values.durable:
            from ai_workflow_engine.engine.checkpoints import CompiledProgressJournal

            revision = CompiledProgressJournal(self.checkpoint_store).record_result(
                str(context.run_context.workflow_id), definition.workflow_id, association,
                status=envelope.status,
            )
            return attach_record(envelope, CommittedRecordRef(
                kind="manifest",
                identity={"step_index": revision.step_index,
                          "content_sha256": revision.metadata["content_sha256"]},
                digest=association_digest(association),
            ))
        return attach_record(envelope, CommittedRecordRef(
            kind="memory", identity={}, digest=association_digest(association)))

    @staticmethod
    def _finalize_result(
        session: WorkflowRunSession,
        envelope: WorkflowRunResult,
    ) -> WorkflowRunResult:
        """Close one run segment and project its bundle path exactly once."""

        session.close(envelope.status, artifacts=envelope.artifacts)
        if session.bundle is not None and getattr(session.bundle, "path", None):
            return envelope.model_copy(
                update={"observation_bundle_path": str(session.bundle.path)}
            )
        return envelope

    def _close_cancelled_session(
        self,
        session: WorkflowRunSession,
        definition: WorkflowDefinition,
    ) -> None:
        """Record and finalize caller cancellation without translating it.

        The caller's ``CancelledError`` is re-raised by the surrounding handler after this
        synchronous close succeeds. A trace or bundle write failure remains loud and is chained
        from that cancellation instead of reporting false archival success.
        """

        with run_session_scope(session):
            try:
                self.runtime.trace_sink.record(
                    WorkflowTraceEvent(
                        node=definition.workflow_id,
                        decision="cancelled",
                        phase="run:result",
                        severity="warning",
                        metadata={"reason": "caller_cancelled"},
                    )
                )
            finally:
                session.close("cancelled")

    def compile(self, definition: WorkflowDefinition) -> Any:
        """Compile through the engine-owned machine compiler."""

        return self._compiler.compile(definition)

    def _preflight(self, definition: WorkflowDefinition) -> Optional[str]:
        return self._compiler.preflight(definition)

    # ---------------------------------------------------------------- bounds
    def _recursion_limit(self, definition: WorkflowDefinition, context: CapabilityContext) -> int:
        """ONE graph step guard for run, child and resume. The definition's own declared finite
        budgets bound its steps; the shape-only value stays the floor, and stays alone while a
        cycle no counter bounds remains, so a truly unbounded loop still trips this guard."""
        limits = context.limits
        loops = (limits.max_retries + limits.max_retrace + 1) if limits else 1
        shape = len(definition.nodes) * (2 + loops)
        return 25 + max(shape, declared_step_bound(definition, limits) or 0)
