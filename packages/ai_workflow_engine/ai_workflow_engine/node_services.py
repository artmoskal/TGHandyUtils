"""Node execution and scheduling services used by graph-node handlers.

Node handlers must not depend on the full ``WorkflowExecutor`` object: they receive a
``NodeExecutionServices`` implementation exposing ONLY the operations a node is allowed to
use — read its input, invoke a capability under the bound context, record its result,
route trace/observation events, consult the scheduler through a narrow facade, and (for
subworkflow nodes) resolve + run a registered child workflow. Everything else on the
executor is private by contract; the executor<->nodes coupling guard enforces this.

The concrete services own their behavior and state directly. They never retain a workflow
executor. The sole callback into lifecycle coordination is the typed child-run port used by
subworkflow nodes.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
from dataclasses import dataclass, replace
from typing import Any, Awaitable, Callable, Dict, Optional, Protocol, Tuple, runtime_checkable

from pydantic import TypeAdapter

from ai_workflow_engine._runtime_state import (
    _ACTIVE_RETRACE_PROVENANCE,
    RUNNING_PAYLOAD,
)
from ai_workflow_engine.engine.scheduler import WorkflowScheduler
from ai_workflow_engine.engine.capabilities import CapabilityCall, gather_capability_calls
from ai_workflow_engine.model_binding import model_profile_scope
from ai_workflow_engine.usage_events import capture_usage_events
from ai_workflow_engine.models import CapabilityContext, CapabilityResult, WorkflowTraceEvent
from ai_workflow_engine.planning import PlanArtifact, PlanTask, render_plan
from ai_workflow_engine.workflow import (
    WorkflowDefinition,
    WorkflowNode,
    render_machine_card,
)


@dataclass(frozen=True)
class SelectedInput:
    """A node's selected input: the accepted ORIGINAL reference plus a fresh private decode.

    Record ``ref`` as the node's accepted input; hand only ``value`` to a handler. A
    handler mutating ``value`` can never rewrite accepted history (R2).
    """

    ref: Any  # ValueRef
    value: Any


@dataclass(frozen=True)
class _BoundPlanCall:
    """Private native attribution; the handler still receives its original payload."""

    call: CapabilityCall
    task: PlanTask
    round_digest: str


@runtime_checkable
class NodeSchedulingServices(Protocol):
    """Narrow scheduling facade for nodes with a ``scheduling.backend_key`` lane."""

    def submit(self, *, key: str, run_id: str, payload: Any, policy: Any) -> Any: ...

    def complete(self, *, key: str, run_id: str) -> None: ...

    def active_run_id(self, key: str) -> Optional[str]: ...

    def register_task(self, key: str, run_id: str, task: "asyncio.Task[Any]") -> None: ...

    def registered_task(self, key: str) -> Optional[Tuple[str, "asyncio.Task[Any]"]]: ...

    def unregister_task(self, key: str, run_id: str) -> None: ...

    def mark_superseded(self, key: str, run_id: str, superseding_run_id: str) -> None: ...

    def pop_superseded(self, key: str, run_id: str) -> Optional[str]: ...


@runtime_checkable
class NodeExecutionServices(Protocol):
    """Everything a node handler may use. Nothing else on the executor is node-visible."""

    @property
    def runtime(self) -> Any: ...  # CapabilityRuntime: invoke/registry/trace_sink/observation

    @property
    def subworkflows(self) -> Dict[str, WorkflowDefinition]: ...

    @property
    def scheduling(self) -> NodeSchedulingServices: ...

    def select_input(self, state: Dict[str, Any], node: WorkflowNode) -> SelectedInput: ...

    def input_ref(self, state: Dict[str, Any], node: WorkflowNode) -> Any: ...

    def publish(self, node: WorkflowNode, value: Any, *, slot: str) -> Any: ...

    def resolve(self, ref: Any) -> Any: ...

    def record(
        self,
        state: Dict[str, Any],
        node: WorkflowNode,
        result: CapabilityResult,
        *,
        attempts: int,
        input_ref: Any,
        output_ref: Any = None,
        branch_label: Optional[str] = None,
        force_status: Optional[str] = None,
        error: Optional[str] = None,
        fallback_reason: Optional[str] = None,
    ) -> Dict[str, Any]: ...

    def record_progress(self, definition: WorkflowDefinition, node: WorkflowNode, state: Dict[str, Any], *, position: str, usage_only: bool = False) -> None: ...

    async def invoke_bound(
        self,
        node: WorkflowNode,
        capability: str,
        payload: Any,
        context: CapabilityContext,
        state: Dict[str, Any],
        *,
        attempt: int = 1,
        definition: Optional[WorkflowDefinition] = None,
        fanout_item_index: Optional[int] = None,
        work_binding: Optional[str] = None,
    ) -> CapabilityResult: ...

    async def gather_bound(
        self,
        node: WorkflowNode,
        calls: list[Any],
        context: CapabilityContext,
        state: Dict[str, Any],
        *,
        max_parallel: int,
        definition: Optional[WorkflowDefinition] = None,
    ) -> list[CapabilityResult] | list[tuple[int, CapabilityResult]]: ...

    def native_plan(self, definition: WorkflowDefinition, node: WorkflowNode,
                    context: CapabilityContext, state: Dict[str, Any], payload: Any,
                    *, input_ref: Any, plan: Optional[PlanArtifact] = None) -> Optional[PlanArtifact]: ...

    def context_for_node(
        self,
        node: WorkflowNode,
        context: CapabilityContext,
        state: Dict[str, Any],
        *,
        plan: Any = None,
        definition: Optional[WorkflowDefinition] = None,
    ) -> CapabilityContext: ...

    def sequential_predecessor(
        self, definition: WorkflowDefinition, node_id: str
    ) -> Optional[str]: ...

    def child_context(
        self, parent: CapabilityContext, child_def: WorkflowDefinition, ref: Any
    ) -> CapabilityContext: ...

    async def run_child(
        self, definition: WorkflowDefinition, payload: Any, context: CapabilityContext
    ) -> Any: ...  # WorkflowRunResult


@runtime_checkable
class ChildRunPort(Protocol):
    """The one allowed callback from node execution into lifecycle coordination."""

    def __call__(
        self,
        definition: WorkflowDefinition,
        payload: Any,
        context: CapabilityContext,
    ) -> Awaitable[Any]: ...


def build_child_context(
    parent: CapabilityContext,
    child_definition: WorkflowDefinition,
    reference: Any,
) -> CapabilityContext:
    """Project a parent context into one child workflow without opening a new budget."""

    plan = parent.plan
    if plan is not None and reference is not None and (
        reference.budget_usd is not None or reference.max_steps is not None
    ):
        limit_update: Dict[str, Any] = {}
        if reference.budget_usd is not None:
            limit_update["max_estimated_usd"] = reference.budget_usd
        if reference.max_steps is not None:
            limit_update["max_steps"] = reference.max_steps
        plan = plan.model_copy(
            update={"limits": plan.limits.model_copy(update=limit_update)}
        )
    goal = parent.goal.model_copy(update={"workflow_type": child_definition.workflow_id})
    return CapabilityContext(
        goal=goal,
        run_context=parent.run_context,
        plan=plan,
        usage_summary=parent.usage_summary,
        limits=plan.limits if plan is not None else parent.limits,
        metadata=dict(parent.metadata),
    )


class NodeSchedulingRuntime:
    """Own the shared scheduler and active/supersession task bookkeeping."""

    def __init__(self, scheduler: Optional[WorkflowScheduler] = None) -> None:
        self.scheduler = scheduler or WorkflowScheduler()
        self._tasks: Dict[str, tuple[str, asyncio.Task[Any]]] = {}
        self._cancellations: Dict[tuple[str, str], str] = {}

    def submit(self, *, key: str, run_id: str, payload: Any, policy: Any) -> Any:
        return self.scheduler.submit(key=key, run_id=run_id, payload=payload, policy=policy)

    def complete(self, *, key: str, run_id: str) -> None:
        self.scheduler.complete(key=key, run_id=run_id)

    def active_run_id(self, key: str) -> Optional[str]:
        return self.scheduler.active_run_id(key)

    def register_task(self, key: str, run_id: str, task: "asyncio.Task[Any]") -> None:
        self._tasks[key] = (run_id, task)

    def registered_task(self, key: str) -> Optional[Tuple[str, "asyncio.Task[Any]"]]:
        return self._tasks.get(key)

    def unregister_task(self, key: str, run_id: str) -> None:
        registered = self._tasks.get(key)
        if registered is not None and registered[0] == run_id:
            self._tasks.pop(key, None)

    def mark_superseded(self, key: str, run_id: str, superseding_run_id: str) -> None:
        self._cancellations[(key, run_id)] = superseding_run_id

    def pop_superseded(self, key: str, run_id: str) -> Optional[str]:
        return self._cancellations.pop((key, run_id), None)


class ExecutorNodeServices:
    """Concrete node behavior with explicit runtime and child-lifecycle dependencies."""

    def __init__(
        self,
        *,
        runtime: Any,
        subworkflows: Dict[str, WorkflowDefinition],
        model_profiles: Dict[str, Any],
        child_run: ChildRunPort,
        node_result_factory: Callable[..., Any],
        capability_binding_error: Callable[[str], Exception],
        scheduling: Optional[NodeSchedulingRuntime] = None,
        progress_recorder: Optional[Callable[..., None]] = None,
    ) -> None:
        self._runtime = runtime
        self._subworkflows = subworkflows
        self._model_profiles = model_profiles
        self._child_run = child_run
        self._node_result_factory = node_result_factory
        self._capability_binding_error = capability_binding_error
        self.scheduling: NodeSchedulingServices = scheduling or NodeSchedulingRuntime()
        self._progress_recorder = progress_recorder
        self.progress_enabled = False
        self._progress_store = None

    def set_checkpoint_store(self, store: Any) -> None:
        self._progress_store = store
        self.progress_enabled = store is not None

    @staticmethod
    def _native_digest(value: Any) -> str:
        from ai_workflow_engine.byte_safety import assert_byte_safe

        assert_byte_safe(value, mode="persist", path="native_plan.binding")
        return hashlib.sha256(TypeAdapter(Any).dump_json(value)).hexdigest()

    @staticmethod
    def _source_identity(ref: Any) -> Optional[str]:
        """A round's source is the ACCEPTED input reference's canonical digest (R2), never a
        handler-held object that its compiler may have mutated."""
        from ai_workflow_engine.run_values import ValueRef

        if ref is None:
            return None
        return (ref if isinstance(ref, ValueRef) else ValueRef.model_validate(ref)).digest

    def _plan_contracts(self, plan: Any, node: WorkflowNode) -> dict[str, str]:
        from ai_workflow_engine.model_binding import capability_contract_fingerprint

        names = {task.capability for task in plan.tasks} | {node.item_gate}
        return {name: capability_contract_fingerprint(self._runtime.registry, name)
                for name in sorted(names)}

    def native_plan(self, definition: WorkflowDefinition, node: WorkflowNode,
                    context: CapabilityContext, state: Dict[str, Any], payload: Any,
                    *, input_ref: Any, plan: Optional[PlanArtifact] = None) -> Optional[PlanArtifact]:
        """Admit or restore one immutable round through the existing native value port."""
        from ai_workflow_engine.byte_safety import assert_byte_safe
        from ai_workflow_engine.engine.checkpoints import NativeProgressError
        from ai_workflow_engine.planning import PlanArtifact

        if self._progress_store is None:
            raise NativeProgressError("gated plan requires a configured CheckpointStore")
        progress = state.setdefault("fanout_progress", {})
        previous = progress.get(node.id)
        run_id = context.run_context.workflow_id
        if plan is None:
            if previous is None or previous.get("phase") == "completed":
                return None
            try:
                frozen = self._progress_store.load_value(run_id, previous["plan_ref"])
                restored = PlanArtifact.model_validate(frozen["plan"])
                if (previous.get("kind") != "plan"
                        or previous["input_digest"] != self._native_digest(frozen)
                        or previous["generation"] != frozen["generation"]
                        or frozen["contracts"] != self._plan_contracts(restored, node)
                        or frozen["execution_bindings"] != definition.execution_bindings):
                    raise ValueError("native plan round/selected capability binding changed")
                # A declared input slot must still hold the exact input. A wait response
                # is control, not a replacement for an implicit running-payload input. Both
                # compare accepted references; no body is decoded for the comparison.
                source = input_ref if node.input_key else state.get("node_inputs", {}).get(node.id)
                if frozen["source_digest"] != self._source_identity(source):
                    raise ValueError("native plan round input changed")
                if isinstance(payload, (PlanArtifact, dict)):
                    raw = payload.model_dump(mode="json") if isinstance(payload, PlanArtifact) else payload
                    if "plan_version" in raw and "tasks" in raw and self._native_digest(raw) != self._native_digest(frozen["plan"]):
                        raise ValueError("native plan replacement is not Continue")
                return restored
            except (KeyError, ValueError, TypeError, OSError) as error:
                raise NativeProgressError(f"native plan unavailable/binding mismatch: {error}") from error

        assert_byte_safe(plan.model_dump(mode="python"), mode="persist", path="native_plan.plan")
        normalized = json.loads(plan.model_dump_json())
        plan = PlanArtifact.model_validate(normalized)
        frozen = {"plan": normalized, "source_digest": self._source_identity(input_ref),
                  "contracts": self._plan_contracts(plan, node),
                  "generation": previous["generation"] + 1 if previous else 1,
                  "execution_bindings": definition.execution_bindings}
        accepted: dict[str, Any] = {}
        # Only genuine native acceptance may seed retained history in a NEW round.
        # A caller/compiler writing status=done is not evidence that work ran.
        proofs: dict[str, tuple[PlanTask, Any, str, str]] = {}
        for origin, entry in progress.items():
            if entry.get("kind") != "plan" or entry.get("phase") != "completed":
                continue
            body = self._progress_store.load_value(run_id, entry["plan_ref"])
            prior = PlanArtifact.model_validate(body["plan"])
            for key, result in entry["accepted"].items():
                task = prior.tasks[int(key)]
                proofs[task.task_id] = (task, result, origin, body["contracts"][task.capability])
        for index, task in enumerate(plan.tasks):
            if task.status == "pending":
                continue
            proof = proofs.get(task.task_id)
            selected = task.model_dump(mode="json", include={"task_id", "description", "capability", "payload", "execution"})
            if (task.status != "done" or proof is None
                    or selected != proof[0].model_dump(mode="json", include=set(selected))):
                raise NativeProgressError("gated plan cannot import unaccepted terminal tasks")
            prior, result, origin, contract = proof
            # S1: an accepted item names its committed body by reference (published once at
            # acceptance). The evidence comparison is a SELECTED read through the run's value
            # owner (membership, size and store digest checks), never a raw store load.
            output = self.resolve(result.get("output_ref"))
            expected_ref = (prior.output_ref if prior.status == "done" else
                            f"{origin}.{task.task_id}" if output is not None else None)
            if (task.output_ref != expected_ref or task.error is not None
                    or task.artifact_refs != [artifact["artifact_id"] for artifact in result.get("artifacts", [])]
                    or task.result_metadata != result.get("metadata", {})
                    or contract != frozen["contracts"][task.capability]
                    or (expected_ref is not None and plan.metadata.get("task_outputs", {}).get(expected_ref) != output)):
                raise NativeProgressError("gated plan accepted history/evidence binding changed")
            accepted[str(index)] = proof[1]
        entry = {"kind": "plan", "input_digest": self._native_digest(frozen),
                 "generation": frozen["generation"],
                 "plan_ref": self._progress_store.put_value(run_id, frozen),
                 "accepted": accepted, "phase": "running"}
        progress[node.id] = entry
        state.setdefault("node_inputs", {})[node.id] = input_ref
        state["plan_artifact"] = self.publish(node, plan, slot="plan_artifact")
        # The same fenced commit publishes the completed compiler's exact output
        # and settles its invocation. A later task crash must not classify that
        # already committed compiler as an unknown effect or replay it.
        state.setdefault("pending_invocations", {}).pop(f"{node.id}:None", None)
        # Value publication precedes the fenced manifest. An orphan ref is not a round.
        self.record_progress(definition, node, state, position="before")
        return plan

    def record_progress(self, definition: WorkflowDefinition, node: WorkflowNode, state: Dict[str, Any], *, position: str, usage_only: bool = False) -> None:
        if self._progress_recorder is not None:
            self._progress_recorder(definition, node, state, position=position, usage_only=usage_only)

    def set_model_profiles(self, profiles: Dict[str, Any]) -> None:
        self._model_profiles = profiles

    @property
    def runtime(self) -> Any:
        return self._runtime

    @property
    def subworkflows(self) -> Dict[str, WorkflowDefinition]:
        return self._subworkflows

    @staticmethod
    def _values() -> Any:
        from ai_workflow_engine._runtime_state import current_run_values

        owner = current_run_values()
        if owner is None:
            raise RuntimeError("node execution requires its run's accepted-value owner")
        return owner

    def input_ref(self, state: Dict[str, Any], node: WorkflowNode) -> Any:
        """The accepted reference this node selects (input_key output, else running payload)."""

        if node.input_key:
            outputs = state.get("node_outputs", {})
            if node.input_key not in outputs:
                raise KeyError(
                    f"node '{node.id}' input_key '{node.input_key}' has no recorded output on "
                    "this path — the referenced node has not run yet; a legitimately-None output "
                    "would be present, so this is a wiring error, not empty data"
                )
            return outputs[node.input_key]
        return state.get(RUNNING_PAYLOAD)

    def select_input(self, state: Dict[str, Any], node: WorkflowNode) -> SelectedInput:
        ref = self.input_ref(state, node)
        return SelectedInput(ref=ref, value=self.resolve(ref))

    def resolve(self, ref: Any) -> Any:
        """A FRESH private decode of one accepted reference (None stays None)."""

        return None if ref is None else self._values().resolve(ref)

    def publish(self, node: WorkflowNode, value: Any, *, slot: str) -> Any:
        """Admit and publish one engine-derived value before any handler sees it."""

        return self._values().publish(value, node=node.id, slot=slot)

    def record(
        self,
        state: Dict[str, Any],
        node: WorkflowNode,
        result: CapabilityResult,
        *,
        attempts: int,
        input_ref: Any,
        output_ref: Any = None,
        branch_label: Optional[str] = None,
        force_status: Optional[str] = None,
        error: Optional[str] = None,
        fallback_reason: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Accept one visit: publish its output ONCE (unless an engine-owned reference is
        passed through) and record the ORIGINAL selected input reference."""

        from ai_workflow_engine.run_values import ValueRef

        if not isinstance(input_ref, ValueRef):
            raise TypeError(f"node '{node.id}' must record its selected input reference")
        status = force_status or result.status
        if output_ref is None:
            output_ref = self.publish(node, result.output, slot="output")
        node_outputs = {**state.get("node_outputs", {}), node.id: output_ref}
        if node.output_key:
            node_outputs[node.output_key] = output_ref
        node_inputs = {**state.get("node_inputs", {}), node.id: input_ref}
        node_status = {**state.get("node_status", {}), node.id: status}
        attempts_map = {**state.get("attempts", {}), node.id: attempts}
        artifacts = [*state.get("artifacts", []), *result.artifacts]
        record = self._node_result_factory(
            node_id=node.id,
            kind=node.kind,
            status=status,
            output_ref=output_ref,
            branch_label=branch_label,
            error=error or result.error,
            fallback_reason=fallback_reason,
            attempts=attempts,
            artifact_ids=[artifact.artifact_id for artifact in result.artifacts],
        )
        node_results = [*state.get("node_results", []), record]
        self._runtime.trace_sink.record(
            WorkflowTraceEvent(
                node=node.id,
                attempt=attempts,
                node_status=status,
                phase="node:result",
                error=(error or result.error) if status in ("failed", "partial") else None,
                metadata={
                    "kind": node.kind,
                    **({"branch_label": branch_label} if branch_label else {}),
                },
            )
        )
        update: Dict[str, Any] = {
            RUNNING_PAYLOAD: output_ref,
            "node_outputs": node_outputs,
            "node_inputs": node_inputs,
            "node_status": node_status,
            "attempts": attempts_map,
            "artifacts": artifacts,
            "node_results": node_results,
        }
        if fallback_reason:
            update["fallback_reason"] = fallback_reason
        if status == "failed":
            update["status"] = "failed"
            update["error"] = error or result.error
        return update

    async def invoke_bound(
        self,
        node: WorkflowNode,
        capability: str,
        payload: Any,
        context: CapabilityContext,
        state: Dict[str, Any],
        *,
        attempt: int = 1,
        definition: Optional[WorkflowDefinition] = None,
        fanout_item_index: Optional[int] = None,
        work_binding: Optional[str] = None,
    ) -> CapabilityResult:
        context = self.context_for_node(node, context, state, definition=definition)
        pending_key = None
        if self.progress_enabled and definition is not None:
            from ai_workflow_engine.byte_safety import assert_byte_safe

            assert_byte_safe(payload, mode="persist", path="native_progress.invocation")
            input_digest = work_binding or hashlib.sha256(TypeAdapter(Any).dump_json(payload)).hexdigest()
            # Stable logical work identity, NOT an attempt counter. A repeated
            # action with the same input must retain its idempotency key; a new
            # action must declare a different input/work identity.
            key = f"{node.id}:{fanout_item_index}"
            pending_key = key
            spec, _ = self._runtime.registry.get(capability)
            selected = self._model_profiles.get(node.model_profile) if node.model_profile else None
            state.setdefault("pending_invocations", {})[key] = {
                "node_id": node.id, "capability": capability,
                "input_digest": input_digest, "recovery": spec.recovery,
                "kind": spec.kind, "metered": spec.metered,
                "provider": selected.provider if selected else "unknown",
                "model": selected.model if selected else "",
                "worker_count_at_start": state["usage_summary"].worker_call_count,
                "usage_event_ids": [],
            }
            self.record_progress(definition, node, state, position="before")
            context = context.model_copy(update={"metadata": {
                **context.metadata,
                "work_idempotency": hashlib.sha256(
                    f"{context.run_context.workflow_id}:{key}:{input_digest}".encode()
                ).hexdigest(),
            }})
        if node.memory is not None:
            context = context.model_copy(
                update={"metadata": {**context.metadata, "agent_memory": node.memory}}
            )
        if not node.model_profile:
            return await self._invoke_runtime(
                capability, payload, context, state, node, definition, pending_key, attempt,
            )
        profile = self._model_profiles.get(node.model_profile)
        if profile is None:
            raise self._capability_binding_error(
                f"node '{node.id}' references unknown model profile: {node.model_profile}"
            )
        bound_context = context.model_copy(update={"model_profile": profile})
        # C2: model_used derives from the events THIS invocation emitted (task-local capture
        # at the usage-event owner) — never from an index window over the shared summary,
        # which concurrent fanout siblings interleave.
        with capture_usage_events() as captured:
            with model_profile_scope(profile):
                result = await self._invoke_runtime(
                    capability, payload, bound_context, state, node, definition, pending_key, attempt,
                )
        model_used = next((event.model for event in reversed(captured) if event.model), None)
        binding_metadata: Dict[str, Any] = {
            "model_profile_requested": node.model_profile,
            "model_profile_model": profile.model,
            "model_used": model_used,
        }
        if fanout_item_index is not None:
            # Deterministic input-order identity for fanout items only; never fabricated
            # for ordinary sequential bindings and never leaked into payload/context.
            binding_metadata["fanout_item_index"] = fanout_item_index
        self._runtime.trace_sink.record(
            WorkflowTraceEvent(
                node=node.id,
                attempt=attempt,
                decision="model_binding",
                metadata=binding_metadata,
            )
        )
        return result

    async def _invoke_runtime(self, capability, payload, context, state, node, definition, pending_key, attempt):
        """Persist native usage at its existing ledger/sink boundary, not from traces."""
        from ai_workflow_engine.budget import current_usage_context, workflow_usage_scope

        active = current_usage_context()
        if pending_key is None or active is None:
            return await self._runtime.invoke(capability, payload, context, attempt=attempt)
        owner = self
        inner = active.usage_sink

        class ProgressUsageSink:
            def record(self, event):
                pending = state["pending_invocations"][pending_key]
                pending["usage_event_ids"].append(event.event_id)
                event.metadata["native_work_id"] = context.metadata["work_idempotency"]
                owner.record_progress(definition, node, state, position="before", usage_only=True)
                if inner is not None:
                    inner.record(event)

        with workflow_usage_scope(replace(active, usage_sink=ProgressUsageSink())):
            return await self._runtime.invoke(capability, payload, context, attempt=attempt)

    async def gather_bound(
        self,
        node: WorkflowNode,
        calls: list[Any],
        context: CapabilityContext,
        state: Dict[str, Any],
        *,
        max_parallel: int,
        definition: Optional[WorkflowDefinition] = None,
    ) -> list[CapabilityResult] | list[tuple[int, CapabilityResult]]:
        """Run fanout items concurrently while every item crosses the bound node door."""

        from ai_workflow_engine.run_values import ValueRef

        # Plan injection renders ONE decode of the active plan for every task context,
        # never a per-task decode of the plan reference.
        plan_for_context = state.get("plan_artifact")
        if node.inject_plan and isinstance(plan_for_context, ValueRef):
            plan_for_context = self.resolve(plan_for_context)

        async def invoke_call(unit: Any, index: int) -> CapabilityResult:
            call = unit.call if isinstance(unit, _BoundPlanCall) else unit
            unit_context = context
            binding = None
            if isinstance(unit, _BoundPlanCall):
                unit_context = self.context_for_node(node, context, state, plan=plan_for_context)
                if unit.task.execution is not None:
                    unit_context = unit_context.model_copy(update={"execution_request": unit.task.execution})
                binding = self._native_digest({"round": unit.round_digest, "task": unit.task.model_dump(mode="json")})
            return await self.invoke_bound(
                node,
                call.name,
                call.payload,
                unit_context,
                state,
                attempt=call.attempt,
                definition=definition,
                fanout_item_index=index,
                work_binding=binding,
            )

        if not node.item_gate:
            return await gather_capability_calls(
                calls, max_parallel=max_parallel, invoke_call=invoke_call,
            )
        if definition is None:
            raise ValueError("durable fanout requires its native workflow definition")
        progress = state.setdefault("fanout_progress", {})
        previous = progress.get(node.id)
        if node.kind == "planner":
            if previous is None or previous.get("kind") != "plan":
                raise ValueError("gated plan must admit its frozen round before dispatch")
            input_digest = previous["input_digest"]
        else:
            encoded = TypeAdapter(Any).dump_json([call.payload for call in calls])
            input_digest = hashlib.sha256(json.dumps(
                json.loads(encoded), sort_keys=True, separators=(",", ":"), allow_nan=False,
            ).encode()).hexdigest()
        if previous is not None and previous.get("phase") != "completed":
            if previous.get("input_digest") != input_digest:
                raise ValueError("durable fanout input changed during continuation")
            entry = previous
        else:
            entry = {"input_digest": input_digest, "accepted": {}, "phase": "running"}
            progress[node.id] = entry
        accepted = entry["accepted"]
        # Accepted items are references; this ACTIVE fanout node resolves them to assemble
        # its gathered output (the S1 aggregate-body cost that S2 splits).
        cached = {
            int(index): CapabilityResult.model_validate({
                **{key: item for key, item in value.items() if key != "output_ref"},
                "output": self.resolve(value["output_ref"]),
            })
            for index, value in accepted.items()
        }
        if any(result.status != "accepted" for result in cached.values()):
            raise ValueError("native fanout cache contains unaccepted work")
        dispositions: dict[int, str] = {}

        async def accept_result(index: int, result: CapabilityResult) -> bool:
            unit = calls[index]
            call = unit.call if isinstance(unit, _BoundPlanCall) else unit
            gate_input = {"index": index, "input": call.payload, "result": result.model_dump()}
            if isinstance(unit, _BoundPlanCall):
                gate_input["task"] = unit.task.model_dump(mode="json")
            gate = await self._runtime.invoke(
                node.item_gate,
                gate_input,
                context,
            )
            if gate.status != "accepted" or not isinstance(gate.output, str) or gate.output not in {"accept", "interrupt", "reject"}:
                disposition = "reject"
                result.error = gate.error or "fanout item_gate must return accept, interrupt or reject"
            else:
                disposition = gate.output
            if disposition == "accept" and result.status != "accepted":
                disposition = "reject"
                result.error = "fanout item_gate cannot accept failed or partial work"
            dispositions[index] = disposition
            if disposition == "accept":
                from ai_workflow_engine.byte_safety import assert_byte_safe

                assert_byte_safe(result, mode="persist", path="native_progress.accepted")
                accepted[str(index)] = {
                    **result.model_dump(mode="json", exclude={"output"}),
                    "output_ref": self.publish(node, result.output, slot=f"fanout[{index}].output").model_dump(mode="json"),
                }
            else:
                entry["phase"] = "interrupted" if disposition == "interrupt" else "rejected"
            for key, pending in list(state.get("pending_invocations", {}).items()):
                if pending["node_id"] == node.id and key.rsplit(":", 1)[-1] == str(index):
                    del state["pending_invocations"][key]
            self.record_progress(definition, node, state, position="before")
            return disposition == "accept"

        results = await gather_capability_calls(
            calls,
            max_parallel=max_parallel,
            invoke_call=invoke_call,
            cached_results=cached,
            on_result=accept_result,
        )
        if len(accepted) == len(calls):
            entry["phase"] = "completed"
        # Preserve input-order association even when a sibling finishes after an
        # interrupt. The output remains typed work data; only accepted results cache.
        indexes = sorted(set(cached) | set(dispositions))
        associated = [
            (index,
            result.model_copy(update={"status": "partial" if dispositions[index] == "interrupt" else "failed"})
            if dispositions.get(index) in {"interrupt", "reject"} else result)
            for index, result in zip(indexes, results)
        ]
        return associated if node.kind == "planner" else [result for _, result in associated]

    def context_for_node(
        self,
        node: WorkflowNode,
        context: CapabilityContext,
        state: Dict[str, Any],
        *,
        plan: Any = None,
        definition: Optional[WorkflowDefinition] = None,
    ) -> CapabilityContext:
        extra: Dict[str, Any] = {}
        if node.inject_plan:
            current_plan = plan or state.get("plan_artifact")
            from ai_workflow_engine.run_values import ValueRef

            if isinstance(current_plan, ValueRef):
                current_plan = self.resolve(current_plan)
            if current_plan is not None:
                if not isinstance(current_plan, PlanArtifact):
                    current_plan = PlanArtifact.model_validate(current_plan)
                extra["plan"] = render_plan(current_plan)
        if node.inject_machine and definition is not None:
            extra["machine"] = render_machine_card(definition, node.id, state)
        provenance = _ACTIVE_RETRACE_PROVENANCE.get()
        if provenance is not None:
            update: Dict[str, Any] = {"retrace_provenance": provenance}
            if extra:
                update["metadata"] = {**context.metadata, **extra}
            return context.model_copy(update=update)
        if not extra:
            return context
        return context.model_copy(update={"metadata": {**context.metadata, **extra}})

    def sequential_predecessor(self, definition: WorkflowDefinition, node_id: str) -> Optional[str]:
        for transition in definition.transitions:
            if transition.target == node_id and transition.policy == "always":
                return transition.source
        return None

    def child_context(
        self, parent: CapabilityContext, child_def: WorkflowDefinition, ref: Any
    ) -> CapabilityContext:
        return build_child_context(parent, child_def, ref)

    async def run_child(
        self, definition: WorkflowDefinition, payload: Any, context: CapabilityContext
    ) -> Any:
        return await self._child_run(definition, payload, context)
