"""Checkpoint stores for reusable workflow session progress."""

from __future__ import annotations

import json
import hashlib
import os
from pathlib import Path
from typing import Any, BinaryIO, Iterator, Protocol

from ai_workflow_engine.byte_safety import assert_byte_safe
from ai_workflow_engine.models import WorkflowCheckpoint


class CheckpointStore(Protocol):
    """Stores workflow checkpoints outside product domain state."""

    def save(self, checkpoint: WorkflowCheckpoint) -> None:
        ...

    def latest(self, workflow_id: str) -> WorkflowCheckpoint | None:
        ...

    def list(self, workflow_id: str) -> list[WorkflowCheckpoint]:
        ...


class InMemoryCheckpointStore:
    """Checkpoint store for tests and short local runs."""

    def __init__(self) -> None:
        self._items: dict[str, list[WorkflowCheckpoint]] = {}

    def save(self, checkpoint: WorkflowCheckpoint) -> None:
        assert_checkpoint_payload_safe(checkpoint.data)
        self._items.setdefault(checkpoint.workflow_id, []).append(checkpoint)

    def latest(self, workflow_id: str) -> WorkflowCheckpoint | None:
        items = self._items.get(workflow_id, [])
        return items[-1] if items else None

    def list(self, workflow_id: str) -> list[WorkflowCheckpoint]:
        return list(self._items.get(workflow_id, []))


class JsonlCheckpointStore:
    """Append-only history; latest validates the relevant suffix, list the full file."""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)

    def save(self, checkpoint: WorkflowCheckpoint) -> None:
        assert_checkpoint_payload_safe(checkpoint.data)
        # One append, then fsync BEFORE acknowledging durable acceptance. A short
        # write is loud; readers never skip a torn row and fall back to an older cursor.
        encoded = (checkpoint.model_dump_json() + "\n").encode("utf-8")
        fd = os.open(self.path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
        try:
            if os.write(fd, encoded) != len(encoded):
                raise OSError("short checkpoint append; durable acceptance was not committed")
            os.fsync(fd)
        finally:
            os.close(fd)

    def latest(self, workflow_id: str) -> WorkflowCheckpoint | None:
        if not self.path.exists():
            return None
        with self.path.open("rb") as source:
            for line in _reverse_jsonl_lines(source):
                # Validate every encountered newer row. Never skip corrupt/torn
                # latest data and silently select an older accepted prefix.
                checkpoint = WorkflowCheckpoint.model_validate_json(line)
                if checkpoint.workflow_id == workflow_id:
                    return checkpoint
        return None

    def list(self, workflow_id: str) -> list[WorkflowCheckpoint]:
        if not self.path.exists():
            return []
        checkpoints: list[WorkflowCheckpoint] = []
        with self.path.open("r", encoding="utf-8") as fh:
            for line in fh:
                if not line.strip():
                    continue
                checkpoint = WorkflowCheckpoint.model_validate_json(line)
                if checkpoint.workflow_id == workflow_id:
                    checkpoints.append(checkpoint)
        return checkpoints


def _reverse_jsonl_lines(source: BinaryIO) -> Iterator[bytes]:
    """Read complete lines from the tail without retaining/parsing older history.

    Joining fragments only when a row is complete keeps large UTF-8 rows linear
    in their size; decoding separate backwards chunks could split a codepoint.
    """
    position = source.seek(0, os.SEEK_END)
    fragments: list[bytes] = []
    while position:
        size = min(position, 64 * 1024)
        position -= size
        source.seek(position)
        chunk = source.read(size)
        if len(chunk) != size:
            raise ValueError("checkpoint journal changed during latest read")
        parts = chunk.split(b"\n")
        for tail in reversed(parts[1:]):
            line = b"".join([tail, *reversed(fragments)]) if fragments else tail
            fragments = []
            if line.strip():
                yield line
        fragments.append(parts[0])
    line = b"".join(reversed(fragments))
    if line.strip():
        yield line


def assert_checkpoint_payload_safe(value: Any) -> None:
    """Reject raw bytes (and image transport payloads) before checkpoint state is persisted."""

    try:
        assert_byte_safe(value, mode="persist", path="checkpoint")
    except ValueError as exc:
        raise ValueError(
            "checkpoint data must store byte-free JSON-like state and refs, not raw transport "
            f"payloads; store EvidenceRefs for media/artifacts: {exc}"
        ) from exc


def jsonable_checkpoint_data(value: Any) -> Any:
    """Convert common model outputs into JSON-compatible checkpoint data."""

    assert_checkpoint_payload_safe(value)
    if hasattr(value, "model_dump"):
        return value.model_dump(mode="json")
    return json.loads(json.dumps(value, default=str))


class NativeProgressError(ValueError):
    """A claimed continuation cannot safely consume its native progress."""

    def __init__(self, message: str, *, reason: str = "progress_unavailable", accounting_uncertainty: Any = None) -> None:
        super().__init__(message)
        self.reason = reason
        self.accounting_uncertainty = accounting_uncertainty


class CompiledProgressJournal:
    """Private native machine progress in the EXISTING checkpoint-store port.

    This owns neither execution nor continuation claims. A row is engine-produced
    machine state, never an observation/trace import. Recovery must still cross
    the native claimed-delivery boundary; a store's mere presence is not a lease.
    """

    schema = "compiled-progress-v1"

    def __init__(self, store: CheckpointStore) -> None:
        self.store = store

    @staticmethod
    def _digest(value: Any) -> str:
        encoded = json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)
        return hashlib.sha256(encoded.encode("utf-8")).hexdigest()

    def load(self, run_id: str) -> WorkflowCheckpoint | None:
        checkpoint = self.store.latest(run_id)
        if checkpoint is None:
            return None
        checkpoint = WorkflowCheckpoint.model_validate(checkpoint.model_dump(mode="json"))
        if checkpoint.workflow_id != run_id:
            raise ValueError("native progress store returned a different logical run")
        data = checkpoint.data
        if data.get("schema_version") != self.schema:
            raise ValueError("unsupported native progress schema; no implicit checkpoint import")
        expected = checkpoint.metadata.get("content_sha256")
        if not isinstance(expected, str) or self._digest(data) != expected:
            raise ValueError("native progress integrity mismatch; refusing an older-prefix fallback")
        return checkpoint

    def validate_snapshot(self, definition: Any, snapshot: Any) -> WorkflowCheckpoint:
        from pydantic import TypeAdapter

        saved = self.load(snapshot.run_context.workflow_id)
        if saved is None:
            raise ValueError("native progress record missing; refusing continuation")
        initial = snapshot.node_outputs.get("__input__", snapshot.payload)
        expected = {
            "definition_digest": definition.definition_digest(),
            "input_digest": self._digest(json.loads(TypeAdapter(Any).dump_json(initial))),
            "goal_id": snapshot.goal.goal_id,
            "goal_digest": self._digest(snapshot.goal.model_dump(mode="json")),
        }
        if saved.workflow_type != definition.workflow_id or any(saved.data.get(k) != v for k, v in expected.items()):
            raise ValueError("native progress run/input/definition/goal binding changed")
        return saved

    def remaining_limits(self, run_id: str, current: Any) -> Any:
        """Continue never increases a persisted numeric allowance."""
        saved = self.load(run_id)
        original = saved.data["limits"] if saved is not None else {}
        values = current.model_dump()
        for key, prior in original.items():
            if prior is not None:
                values[key] = prior if values[key] is None else min(prior, values[key])
        return type(current).model_validate(values)

    def validate_local_resume(self, definition: Any, snapshot: Any) -> None:
        """A private ordinary-work cursor is not a public local suspension."""
        from ai_workflow_engine.snapshot import MachineSnapshot

        saved = self.validate_snapshot(definition, snapshot)
        committed = MachineSnapshot.model_validate_json(saved.data["snapshot_json"])
        if (saved.data["cursor"] != {"node_id": snapshot.suspended_node, "position": "after"}
                or committed.durable_wait_id is not None
                or committed.node_status.get(snapshot.suspended_node) != "requires_user_input"):
            raise NativeProgressError(
                "private native cursor requires its claimed durable delivery, not public resume",
                reason="unsafe_recovery",
            )
        # Public local snapshots may include a later measured capture time, but
        # cannot replace accepted work or lower the already committed duration.
        if (snapshot.model_dump(mode="json", exclude={"active_elapsed_s"})
                != committed.model_dump(mode="json", exclude={"active_elapsed_s"})
                or snapshot.active_elapsed_s < committed.active_elapsed_s):
            raise NativeProgressError("local suspension conflicts with committed native progress")

    def recovery_snapshot(self, definition: Any, snapshot: Any, delivery: Any, *, limits: Any = None, acknowledgement: Any = None) -> Any:
        """Select the native committed cursor ONLY inside an authenticated claim.

        A fresh wait delivery uses its immutable registered snapshot. Reclaiming
        the SAME accepted event may advance to the engine's private journal, never
        a consumer-supplied cursor or an older prefix.
        """
        from ai_workflow_engine.snapshot import MachineSnapshot

        try:
            saved = self.validate_snapshot(definition, snapshot)
            owner = saved.data.get("delivery") or {}
            if not owner or owner.get("wait_id") != delivery["wait_id"]:
                return self._validate_accounting(snapshot, limits, saved, delivery, acknowledgement)
            if owner.get("event_id") != delivery["event_id"]:
                raise ValueError("native progress belongs to a different accepted event")
            unknown = saved.data.get("pending_invocations", {})
            unsafe = [key for key, value in unknown.items() if value["recovery"] == "never"]
            if unsafe:
                raise NativeProgressError(
                    f"unknown in-flight effects at {unsafe!r}; explicit capability safe_retry/"
                    "idempotent disposition is required before recovery", reason="unsafe_recovery",
                )
            recovered = MachineSnapshot.model_validate_json(saved.data["snapshot_json"])
            self.validate_snapshot(definition, recovered)
            if unknown:
                from ai_workflow_engine.models import WorkflowUsageEvent, WorkflowUsageSummary

                summary = WorkflowUsageSummary.model_validate(recovered.usage)
                for key, pending in unknown.items():
                    if pending.get("kind") in {"agent", "external"}:
                        summary.worker_call_count = max(
                            summary.worker_call_count, pending["worker_count_at_start"] + 1,
                        )
                    summary.add_event(WorkflowUsageEvent(
                            provider=pending["provider"], model=pending["model"],
                            operation="chat" if pending["kind"] in {"llm", "agent"} else "tool",
                            node=pending["node_id"], run_id=recovered.run_context.workflow_id,
                            usage_error="usage_event_missing", success=False,
                            error="completion/remaining usage unknown after execution loss",
                            event_id="unknown-" + self._digest([saved.workflow_id, saved.step_index, key]),
                            metadata={"unknown_inflight": True, "work_key": key,
                                      "usage_unknown": bool(pending.get("metered") or pending.get("kind") in {"llm", "agent", "external"}),
                                      "known_usage_event_ids": pending["usage_event_ids"],
                                      "active_elapsed_unknown": True},
                    ))
                recovered = recovered.model_copy(update={
                    "usage": summary.model_dump(mode="json"),
                })
            # Unknown is not zero or a full-timeout charge. Ordinary Continue is
            # strict; an explicit exact receipt accepts uncertainty, not new caps.
            recovered = self._validate_accounting(recovered, limits, saved, delivery, acknowledgement)
            # The original native claim remains the ONLY credential. A journal
            # cursor at an ordinary work node must never open public resume().
            return recovered.model_copy(update={"durable_wait_id": snapshot.durable_wait_id})
        except NativeProgressError:
            raise
        except (ValueError, KeyError, TypeError) as exc:
            raise NativeProgressError(str(exc)) from exc

    def _validate_accounting(self, snapshot: Any, limits: Any, saved: Any, delivery: Any, acknowledgement: Any) -> Any:
        from ai_workflow_engine.models import WorkflowUsageSummary
        from ai_workflow_engine.wait_contract import AccountingUncertainty

        effective = self.remaining_limits(snapshot.run_context.workflow_id, limits) if limits is not None else None
        summary = WorkflowUsageSummary.model_validate(snapshot.usage)
        events = summary.events
        unknown_time = any(event.metadata.get("active_elapsed_unknown") for event in events)
        unknown_cost = any(event.metadata.get("usage_unknown") for event in events)
        uncertainty = None
        if unknown_time or unknown_cost:
            uncertainty = AccountingUncertainty(
                run_id=snapshot.run_context.workflow_id, wait_id=delivery["wait_id"],
                registration_id=delivery["registration_id"], event_id=delivery["event_id"],
                claim_version=delivery["wait_version"], progress_revision=saved.step_index,
                progress_digest=saved.metadata["content_sha256"],
                unknown_event_ids=tuple(sorted({event.event_id for event in events
                    if event.metadata.get("active_elapsed_unknown") or event.metadata.get("usage_unknown")})),
                unknown_active_time=unknown_time, unknown_cost=unknown_cost,
            )
        if acknowledgement is not None:
            if acknowledgement != uncertainty:
                raise NativeProgressError(
                    "acknowledgement does not match the current run/wait/event/progress/claim uncertainty",
                    reason="accounting_unknown", accounting_uncertainty=uncertainty,
                )
            if acknowledgement not in summary.accounting_acknowledgements:
                summary.accounting_acknowledgements.append(acknowledgement)
            return snapshot.model_copy(update={"usage": summary.model_dump(mode="json")})
        if effective is not None and (
                effective.timeout_s is not None and unknown_time
                or effective.max_estimated_usd is not None and unknown_cost):
            raise NativeProgressError(
                "historical active time/usage is unknown; the original capped remainder "
                "cannot be proven, and Continue does not grant a fresh allowance",
                reason="accounting_unknown",
                accounting_uncertainty=uncertainty,
            )
        return snapshot

    def record(self, definition: Any, snapshot: Any, *, position: str = "after", fanout_progress: Any = None, pending_invocations: Any = None, delivery: Any = None, limits: Any = None) -> None:
        from ai_workflow_engine.byte_safety import assert_byte_safe
        from pydantic import TypeAdapter

        if position not in {"before", "after"}:
            raise ValueError("native progress cursor position must be before or after")
        # Check the typed values BEFORE encoding: a JSON string must not launder bytes.
        assert_byte_safe(snapshot.model_dump(), mode="persist", path="native_progress.snapshot")
        run_id = snapshot.run_context.workflow_id
        initial_input = snapshot.node_outputs.get("__input__", snapshot.payload)
        input_digest = self._digest(json.loads(TypeAdapter(Any).dump_json(initial_input)))
        previous = self.load(run_id)
        identity = {
            "definition_digest": definition.definition_digest(),
            "input_digest": input_digest,
            "goal_id": snapshot.goal.goal_id,
            "goal_digest": self._digest(snapshot.goal.model_dump(mode="json")),
        }
        if previous is not None and any(previous.data.get(k) != v for k, v in identity.items()):
            raise ValueError("native progress run/input/definition binding changed")
        data = {
            "schema_version": self.schema,
            **identity,
            "cursor": {"node_id": snapshot.suspended_node, "position": position},
            "snapshot_json": snapshot.to_json(),
        }
        assert_byte_safe(fanout_progress or {}, mode="persist", path="native_progress.items")
        data["fanout_progress"] = json.loads(TypeAdapter(Any).dump_json(fanout_progress or {}))
        data["pending_invocations"] = pending_invocations or {}
        data["delivery"] = delivery or {}
        data["limits"] = self.remaining_limits(run_id, limits).model_dump(mode="json") if limits is not None else {}
        node_status = snapshot.node_status.get(snapshot.suspended_node)
        status = (
            "waiting" if node_status == "requires_user_input"
            else "failed" if node_status in {"failed", "rejected"}
            else "running"
        )
        self.store.save(WorkflowCheckpoint(
            workflow_id=run_id,
            workflow_type=definition.workflow_id,
            session_id=run_id,
            step_index=(previous.step_index + 1 if previous is not None else 0),
            status=status,
            data=data,
            metadata={"content_sha256": self._digest(data)},
        ))
