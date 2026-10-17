"""Single-host POSIX persistence for the existing wait/claim state machine.

The directory must be private, durable, and shared by all processes serving these
waits. Its filesystem must support flock, atomic rename and fsync. This is not a
distributed lock or a cross-host storage service.
"""

from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime
import fcntl
import json
import os
from pathlib import Path
import tempfile
from typing import Any, Callable

from pydantic import TypeAdapter

from ai_workflow_engine.waits import (
    InMemoryWaitCoordinator, WaitClaim, WaitClaimOutcome, WaitEvent, WaitHealth,
    WaitReceipt, WaitRecord, WaitRegistrationAbortOutcome,
)


class FileWaitCoordinator:
    """Durable WaitCoordinator using the reference transitions under one flock.

    Compose native progress with ``coordinator.checkpoint_store(store)`` so claim
    validation and cursor writes share this exact transaction lock. No background
    worker or automatic retry is started. Supply an aware datetime clock.
    """

    adapter_id = "file"

    def __init__(self, directory: str | Path, *, clock: Callable[[], datetime]) -> None:
        if not callable(clock):
            raise ValueError("FileWaitCoordinator requires an injected clock callable")
        self.directory = Path(directory)
        self.directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        self._clock = clock
        self._path = self.directory / "coordinator.json"

    @contextmanager
    def _transaction(self):
        fd = os.open(self.directory / "coordinator.lock", os.O_CREAT | os.O_RDWR, 0o600)
        with os.fdopen(fd, "rb") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            yield

    def _load(self, *, raw_records: bool = False) -> dict:
        state = json.loads(self._path.read_text()) if self._path.exists() else {}
        for table, model in (("records", WaitRecord), ("receipts", WaitReceipt), ("claims", WaitClaim)):
            if table == "records" and raw_records:
                continue  # reference health owns representation-independent record checks
            state[table] = {key: model.model_validate(value) for key, value in state.get(table, {}).items()}
            if any(value.wait_id != key for key, value in state[table].items()):
                raise ValueError(f"wait store {table} key/identity mismatch")
        state["registration_attempts"] = {
            key: set(value) for key, value in state.get("registration_attempts", {}).items()
        }
        state["leases"] = {
            key: datetime.fromisoformat(value) for key, value in state.get("leases", {}).items()
        }
        return state

    def _commit(self, state: dict) -> None:
        encoded = TypeAdapter(dict).dump_json(state)
        fd, temporary = tempfile.mkstemp(prefix="coordinator-", suffix=".tmp", dir=self.directory)
        try:
            with os.fdopen(fd, "wb") as output:
                output.write(encoded)
                output.flush()
                os.fsync(output.fileno())
            os.replace(temporary, self._path)
            directory_fd = os.open(self.directory, os.O_RDONLY)
            try:
                os.fsync(directory_fd)
            finally:
                os.close(directory_fd)
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)

    async def _call(self, operation: str, *args, **kwargs):
        with self._transaction():
            reference = InMemoryWaitCoordinator(clock=self._clock, shared_state=self._load(raw_records=operation == "health"))
            reference.adapter_id = self.adapter_id
            result = await getattr(reference, operation)(*args, **kwargs)
            if operation in {"register", "claim_event", "abort_registration", "complete", "fail", "cancel"}:
                self._commit(reference._state)
            return result

    async def register(self, record: WaitRecord, snapshot_json: str, definition_json: str) -> WaitReceipt:
        return await self._call("register", record, snapshot_json, definition_json)

    async def get(self, wait_id: str) -> WaitRecord | None:
        return await self._call("get", wait_id)

    async def load_receipt(self, wait_id: str) -> WaitReceipt | None:
        return await self._call("load_receipt", wait_id)

    async def load_snapshot(self, wait_id: str) -> str | None:
        return await self._call("load_snapshot", wait_id)

    async def load_definition(self, wait_id: str) -> str | None:
        return await self._call("load_definition", wait_id)

    async def claim_event(self, wait_id: str, event: WaitEvent, *, registration_id: str, lease_until: datetime) -> WaitClaimOutcome:
        return await self._call("claim_event", wait_id, event, registration_id=registration_id, lease_until=lease_until)

    async def abort_registration(self, wait_id: str, *, expected_registration_id: str,
                                 expected_registration_attempt_id: str, expected_definition_digest: str,
                                 reason: str) -> WaitRegistrationAbortOutcome:
        return await self._call("abort_registration", wait_id,
                                expected_registration_id=expected_registration_id,
                                expected_registration_attempt_id=expected_registration_attempt_id,
                                expected_definition_digest=expected_definition_digest, reason=reason)

    async def complete(self, wait_id: str, claim: WaitClaim, *, resolution_kind: str) -> WaitRecord:
        return await self._call("complete", wait_id, claim, resolution_kind=resolution_kind)

    async def fail(self, wait_id: str, claim: WaitClaim, *, error: str, failure_kind: str = "resume_failed") -> WaitRecord:
        return await self._call("fail", wait_id, claim, error=error, failure_kind=failure_kind)

    async def due(self, now: datetime) -> list[WaitRecord]:
        return await self._call("due", now)

    async def stalled(self, now: datetime) -> list[WaitRecord]:
        return await self._call("stalled", now)

    async def cancel(self, wait_id: str, *, reason: str) -> WaitRecord:
        return await self._call("cancel", wait_id, reason=reason)

    async def health(self) -> WaitHealth:
        return await self._call("health")

    def checkpoint_store(self, store):
        """Fence an existing CheckpointStore with this coordinator's claim lock."""
        return _ClaimFencedCheckpointStore(self, store)


class _ClaimFencedCheckpointStore:
    def __init__(self, coordinator: FileWaitCoordinator, store: Any) -> None:
        self.coordinator = coordinator
        self.store = store

    def save(self, checkpoint) -> None:
        from ai_workflow_engine.engine.checkpoints import NativeProgressError

        with self.coordinator._transaction():
            state = self.coordinator._load()
            delivery = checkpoint.data.get("delivery") or {}
            if delivery:
                wait_id = delivery.get("wait_id")
                record = state["records"].get(wait_id)
                claim = state["claims"].get(wait_id)
                if (record is None or record.run_id != checkpoint.workflow_id
                        or record.status != "claimed" or claim is None
                        or claim.event_id != delivery.get("event_id")
                        or claim.wait_version != delivery.get("wait_version")):
                    raise NativeProgressError("stale claimant cannot commit native progress", reason="stale_claim")
                # Expiry permits another process to reclaim; it is not a new
                # execution timeout. That atomic reclaim changes the version and
                # fences this owner under the SAME lock (as terminal CAS does).
            elif any(record.run_id == checkpoint.workflow_id for record in state["records"].values()):
                raise NativeProgressError("registered run requires its native claim before progress writes", reason="stale_claim")
            previous = self.store.latest(checkpoint.workflow_id)
            expected_index = previous.step_index + 1 if previous is not None else 0
            if checkpoint.step_index != expected_index:
                raise NativeProgressError("native progress revision changed before commit", reason="stale_claim")
            self.store.save(checkpoint)

    def latest(self, workflow_id):
        with self.coordinator._transaction():
            return self.store.latest(workflow_id)

    def list(self, workflow_id):
        with self.coordinator._transaction():
            return self.store.list(workflow_id)
