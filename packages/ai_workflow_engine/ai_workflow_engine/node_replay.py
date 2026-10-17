"""Resume fast-forward and typed retrace delivery for compiled node callables."""

from __future__ import annotations

from typing import Any, Awaitable, Callable, Dict, Optional

from ai_workflow_engine._runtime_state import retrace_provenance_scope
from ai_workflow_engine.models import WorkflowTraceEvent
from ai_workflow_engine.workflow import WorkflowNode


NodeCallable = Callable[[Dict[str, Any]], Awaitable[Dict[str, Any]]]


class NodeReplayRuntime:
    """Wrap node callables with resume replay and one-shot retrace context."""

    def __init__(self, runtime: Any, *, progress_recorder: Optional[Callable[..., None]] = None) -> None:
        self._runtime = runtime
        self._progress_recorder = progress_recorder

    def wrap(self, node: WorkflowNode, fn: NodeCallable, *, definition: Any = None) -> NodeCallable:
        async def execute(state: Dict[str, Any]) -> Dict[str, Any]:
            if self._progress_recorder is not None:
                self._progress_recorder(definition, node, state, position="before")
            update = await self._run_with_retrace_provenance(node, fn, state)
            update["pending_invocations"] = {
                key: value for key, value in state.get("pending_invocations", {}).items()
                if value["node_id"] != node.id
            }
            if self._progress_recorder is not None:
                self._progress_recorder(definition, node, {**state, **update})
            return update

        async def replay_aware(state: Dict[str, Any]) -> Dict[str, Any]:
            suspended = state.get("resume_suspended_node")
            if suspended and not state.get("machine_replay_done"):
                if node.id != suspended:
                    self._runtime.trace_sink.record(
                        WorkflowTraceEvent(
                            node=node.id,
                            decision="machine:fastforward",
                            metadata={"status": state.get("node_status", {}).get(node.id)},
                        )
                    )
                    return {}
                if state.get("resume_cursor_position") == "after":
                    update = {"machine_replay_done": True}
                    if state.get("node_status", {}).get(node.id) == "requires_user_input":
                        # Loss after committing/registering a chained wait must
                        # re-expose that exact pending handle, not a local snapshot.
                        update["status"] = "requires_user_input"
                    return update
                update = await execute(state)
                update["machine_replay_done"] = True
                return update
            return await execute(state)

        return replay_aware

    @staticmethod
    async def _run_with_retrace_provenance(
        node: WorkflowNode,
        fn: NodeCallable,
        state: Dict[str, Any],
    ) -> Dict[str, Any]:
        pending = state.get("pending_retrace_provenance")
        if not (isinstance(pending, dict) and pending.get("target") == node.id):
            return await fn(state)
        with retrace_provenance_scope(pending.get("provenance")):
            update = await fn(state)
        update["pending_retrace_provenance"] = None
        return update
