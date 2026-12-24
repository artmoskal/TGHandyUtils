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
import math
import os
from pathlib import Path
import tempfile
from typing import Any, Callable

from pydantic import TypeAdapter

from ai_workflow_engine.engine.checkpoints import _ImmutableValues, _private_directory

from ai_workflow_engine.waits import (
    InMemoryWaitCoordinator, WaitClaim, WaitClaimOutcome, WaitEvent, WaitHealth,
    WaitReceipt, WaitRecord, WaitRegistrationAbortOutcome, WaitDeliveryCommit,
    WaitTerminalOutcome,
    WaitHandle, WaitRecoveryPolicyAmendment,
    _validated_recovery_parent,
)


def _json_mode_inert(value: Any) -> bool:
    """Prove owned containers need no Pydantic JSON transformation, per call.

    Normalization/validation has already rejected cycles and unsafe values.
    Never reuse this proof across calls or trust subclass/metaclass equality.
    """
    kind = type(value)
    if kind is str or kind is int or kind is bool or kind is type(None):
        return True
    if kind is float:
        return math.isfinite(value)
    if kind is dict:
        return all(type(key) is str and _json_mode_inert(item) for key, item in value.items())
    if kind is list:
        return all(_json_mode_inert(item) for item in value)
    return False


class _FileWaitTransitions(InMemoryWaitCoordinator):
    """Same transitions, but immutable storage owns the validated outcome body."""

    def __init__(self, values: _ImmutableValues, **kwargs):
        super().__init__(**kwargs)
        self._values = values

    def _store_outcome(self, outcome: WaitDeliveryCommit) -> tuple[dict, str]:
        if _json_mode_inert(outcome.result):
            header = outcome.model_dump(mode="json", exclude={"result"})
            wire = {key: outcome.result if key == "result" else header[key]
                    for key in WaitDeliveryCommit.model_fields}
        else:
            # Tuples, coerced keys and custom scalars retain the full old
            # projection; this optimization cannot narrow working outputs.
            wire = outcome.model_dump(mode="json")
        namespace = json.dumps([outcome.wait_id, outcome.registration_id, "outcomes"])
        digest = self._values.put(namespace, wire)
        return {"wait_id": outcome.wait_id, "registration_id": outcome.registration_id,
                "digest": digest}, digest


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
        _private_directory(self.directory)
        self._clock = clock
        self._path = self.directory / "coordinator.json"
        self._values = _ImmutableValues(self.directory / "wait-values")

    @contextmanager
    def _transaction(self):
        _private_directory(self.directory)
        fd = os.open(self.directory / "coordinator.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "rb") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            yield

    def _load(self, *, raw_records: bool = False) -> dict:
        if self._path.is_symlink():
            raise ValueError("private wait control refuses symlink")
        state = json.loads(self._path.read_text()) if self._path.exists() else {}
        if state and state.get("schema_version") != "file-waits-v3":
            raise ValueError("unsupported file wait storage version; use its matching historical engine")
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
        if not raw_records:
            for record in state["records"].values():
                if record.time_recovery is not None:
                    _validated_recovery_parent(state, record)
        return state

    def _body(self, state: dict, table: str, wait_id: str, *, _seen=None) -> Any:
        from ai_workflow_engine.engine.checkpoints import NativeProgressError

        reference = state.get(table, {}).get(wait_id)
        if reference is None:
            if wait_id in state["records"]:
                raise NativeProgressError("registered wait immutable body reference missing")
            return None
        receipt = state["receipts"].get(wait_id)
        body_wait_id = wait_id
        body_registration_id = receipt.registration_id if receipt is not None else None
        record = state["records"].get(wait_id)
        link = record.time_recovery if record is not None else None
        if link is not None and table in {"snapshots", "definitions"}:
            # A child borrows ONLY its exact parent's immutable entry body.
            parent_id = link.amendment.source_wait_id
            parent_receipt = state["receipts"].get(parent_id)
            seen = set(_seen or ())
            if (wait_id in seen or parent_id in seen or parent_receipt is None
                    or parent_receipt.registration_id != link.source_registration_id
                    or reference != state.get(table, {}).get(parent_id)):
                raise NativeProgressError("recovery entry reference differs from its bound parent")
            return self._body(state, table, parent_id, _seen=seen | {wait_id})
        if (not isinstance(reference, dict) or set(reference) != {"wait_id", "registration_id", "digest"}
                or reference["wait_id"] != body_wait_id
                or receipt is None
                or reference["registration_id"] != body_registration_id):
            raise NativeProgressError("immutable wait body belongs to a different registration")
        namespace = json.dumps([body_wait_id, body_registration_id, table])
        try:
            value = self._values.get(namespace, reference["digest"])
        except (OSError, ValueError) as error:
            raise NativeProgressError("immutable registered wait body unavailable or corrupt") from error
        if table == "outcomes":
            try:
                return WaitDeliveryCommit.model_validate(value)
            except ValueError as error:
                raise NativeProgressError("immutable delivery outcome malformed") from error
        if not isinstance(value, str):
            raise NativeProgressError("immutable wait body must preserve its exact registered text")
        return value

    def _commit(self, state: dict) -> None:
        # Reference state transitions never need the other waits' bodies. A new
        # or identical registration may carry only its own exact strings here.
        state = {**state, "schema_version": "file-waits-v3"}
        state["records"] = {
            key: record.model_dump(exclude=(
                ({"time_recovery"} if record.time_recovery is None else set())
                | ({"recovery_policy_changes"} if not record.recovery_policy_changes else set())))
            for key, record in state["records"].items()
        }
        for table in ("snapshots", "definitions", "outcomes"):
            values = dict(state.get(table, {}))
            for wait_id, value in values.items():
                if isinstance(value, str):
                    registration_id = state["receipts"][wait_id].registration_id
                    namespace = json.dumps([wait_id, registration_id, table])
                    values[wait_id] = {
                        "wait_id": wait_id, "registration_id": registration_id,
                        "digest": self._values.put(namespace, value),
                    }
            state[table] = values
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
            state = self._load(raw_records=operation == "health")
            recovery_created = operation == "register_recovery" and args[0].wait_id not in state["records"]
            if operation in {"load_snapshot", "load_definition"}:
                return self._body(state, "snapshots" if operation == "load_snapshot" else "definitions", args[0])
            if operation == "register" and args[0].wait_id in state["records"]:
                wait_id = args[0].wait_id
                for table in ("snapshots", "definitions"):
                    state[table][wait_id] = self._body(state, table, wait_id)
            if operation == "claim_event":
                wait_id, event = args
                record = state["records"].get(wait_id)
                receipt = state["receipts"].get(wait_id)
                binding = state.get("event_bindings", {}).get(wait_id) or {}
                if (record is not None and record.status in {"completed", "failed", "cancelled"}
                        and receipt is not None and receipt.registration_id == kwargs["registration_id"]
                        and state.get("accepted_events", {}).get(wait_id) == event.event_id
                        and binding.get("outcome_digest") is not None):
                    state["outcomes"][wait_id] = self._body(state, "outcomes", wait_id)
            reference = _FileWaitTransitions(self._values, clock=self._clock, shared_state=state)
            reference.adapter_id = self.adapter_id
            prior_version = (state["records"][args[0].wait_id].version
                             if operation == "amend_recovery_policy" and args[0].wait_id in state["records"] else None)
            result = await getattr(reference, operation)(*args, **kwargs)
            if (operation in {"register", "abort_registration", "complete", "fail", "cancel", "register_adoption"}
                    or recovery_created
                    or operation == "amend_recovery_policy" and result.version != prior_version
                    or operation == "claim_event" and result.kind in {"claimed", "attempts_exhausted"}):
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

    async def load_committed_outcome(self, wait_id: str, event_id: str) -> WaitTerminalOutcome:
        with self._transaction():
            state = self._load()
            record = state["records"].get(wait_id)
            receipt = state["receipts"].get(wait_id)
            binding = state.get("event_bindings", {}).get(wait_id) or {}
            reference = state.get("outcomes", {}).get(wait_id) or {}
            if (record is None or receipt is None or record.status not in {"completed", "failed"}
                    or state.get("accepted_events", {}).get(wait_id) != event_id
                    or binding.get("event_id") != event_id or not binding.get("outcome_digest")
                    or reference.get("digest") != binding["outcome_digest"]):
                raise ValueError("matching committed terminal delivery is unavailable")
            # _body verifies the exact written bytes once; no result-sized
            # re-encoding/hash/projection after that integrity check.
            body = self._body(state, "outcomes", wait_id)
            InMemoryWaitCoordinator._validate_outcome(record, receipt, binding, body)
            return WaitTerminalOutcome(commit=body, content_digest=binding["outcome_digest"])

    async def register_recovery(self, record: WaitRecord, *, checkpoint_store: Any) -> WaitReceipt:
        if (not isinstance(checkpoint_store, _ClaimFencedCheckpointStore)
                or checkpoint_store.coordinator.directory != self.directory):
            raise ValueError("recovery requires this coordinator's claim-fenced checkpoint store")
        # _call holds this SAME flock; unwrap only the already bound store to
        # avoid recursively acquiring a second flock during the compact CAS.
        return await self._call("register_recovery", record, checkpoint_store=checkpoint_store.store)

    async def registered_entry(self, wait_id: str) -> dict:
        """G1 C1: the registered snapshot body's IMMUTABLE owner, registration and stored digest;
        the stored bytes are verified in chunks and never decoded. A recovery chain is walked
        through its compact links only: every hop's parent lineage is validated, a child's
        inherited reference must equal its parent's exactly, and a cycle refuses; the owner is the
        first non-recovery wait, whose reference must name itself and its current registration."""
        from ai_workflow_engine.engine.checkpoints import NativeProgressError

        with self._transaction():
            state = self._load()
            snapshots = state.get("snapshots", {})
            owner, record, seen = wait_id, state["records"].get(wait_id), set()
            while record is not None and record.time_recovery is not None:
                if owner in seen:
                    raise NativeProgressError("recovery entry chain is cyclic", reason="ineligible_recovery")
                seen.add(owner)
                parent = _validated_recovery_parent(state, record)
                if snapshots.get(owner) != snapshots.get(parent.wait_id):
                    raise NativeProgressError("recovery entry reference differs from its bound parent",
                                              reason="ineligible_recovery")
                owner, record = parent.wait_id, parent
            reference, receipt = snapshots.get(owner), state["receipts"].get(owner)
            if (record is None or receipt is None or not isinstance(reference, dict)
                    or set(reference) != {"wait_id", "registration_id", "digest"}
                    or reference["wait_id"] != owner or reference["registration_id"] != receipt.registration_id):
                raise ValueError("registered wait entry reference unavailable")
            namespace = json.dumps([reference["wait_id"], reference["registration_id"], "snapshots"])
            self._values._verify(namespace, reference["digest"])
            return dict(reference)

    async def register_adoption(self, *args, **kwargs) -> WaitReceipt:
        return await self._call("register_adoption", *args, **kwargs)

    async def claim_event(self, wait_id: str, event: WaitEvent, *, registration_id: str, lease_until: datetime) -> WaitClaimOutcome:
        return await self._call("claim_event", wait_id, event, registration_id=registration_id, lease_until=lease_until)

    async def amend_recovery_policy(self, handle: WaitHandle, amendment: WaitRecoveryPolicyAmendment,
                                    *, current_digest: str) -> WaitRecord:
        from ai_workflow_engine.waits import _stored_model_data

        handle = WaitHandle.model_validate(_stored_model_data(handle))
        amendment = WaitRecoveryPolicyAmendment.model_validate(_stored_model_data(amendment))
        return await self._call("amend_recovery_policy", handle, amendment, current_digest=current_digest)

    async def abort_registration(self, wait_id: str, *, expected_registration_id: str,
                                 expected_registration_attempt_id: str, expected_definition_digest: str,
                                 reason: str) -> WaitRegistrationAbortOutcome:
        return await self._call("abort_registration", wait_id,
                                expected_registration_id=expected_registration_id,
                                expected_registration_attempt_id=expected_registration_attempt_id,
                                expected_definition_digest=expected_definition_digest, reason=reason)

    async def complete(self, wait_id: str, claim: WaitClaim, *, resolution_kind: str,
                       outcome: WaitDeliveryCommit | None = None) -> WaitRecord:
        return await self._call("complete", wait_id, claim, resolution_kind=resolution_kind, outcome=outcome)

    async def fail(self, wait_id: str, claim: WaitClaim, *, error: str, failure_kind: str = "resume_failed",
                   outcome: WaitDeliveryCommit | None = None) -> WaitRecord:
        return await self._call("fail", wait_id, claim, error=error, failure_kind=failure_kind, outcome=outcome)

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
        from ai_workflow_engine.engine.checkpoints import CompiledProgressJournal, NativeProgressError

        with self.coordinator._transaction():
            state = self.coordinator._load()
            delivery = checkpoint.data.get("delivery") or {}
            if delivery:
                wait_id = delivery.get("wait_id")
                record = state["records"].get(wait_id)
                claim = state["claims"].get(wait_id)
                if (record is None or record.run_id != checkpoint.workflow_id
                        or record.status != "claimed" or claim is None
                        or claim.wait_version != record.version
                        or claim.event_id != delivery.get("event_id")
                        or claim.wait_version != delivery.get("wait_version")):
                    raise NativeProgressError("stale claimant cannot commit native progress", reason="stale_claim")
                # Expiry permits another process to reclaim; it is not a new
                # execution timeout. That atomic reclaim changes the version and
                # fences this owner under the SAME lock (as terminal CAS does).
            elif any(record.run_id == checkpoint.workflow_id and record.status in {"pending", "claimed"}
                     for record in state["records"].values()):
                # An open wait owns the run. Once every wait is finished, a local pause or the
                # closing product status writes without a claim, fenced by the predecessor below.
                raise NativeProgressError("registered run requires its native claim before progress writes", reason="stale_claim")
            previous = self.store.latest(checkpoint.workflow_id)
            if checkpoint.data.get("schema_version") == CompiledProgressJournal.schema:
                expected_digest = None
                if previous is not None:
                    expected_digest = previous.metadata.get("content_sha256")
                    if (previous.data.get("schema_version") != CompiledProgressJournal.schema
                            or not isinstance(expected_digest, str)
                            or CompiledProgressJournal._digest(previous.data) != expected_digest):
                        raise NativeProgressError("native progress predecessor integrity mismatch")
                if checkpoint.metadata.get("previous_content_sha256") != expected_digest:
                    raise NativeProgressError("native progress predecessor changed before commit", reason="stale_claim")
                # G1/A2b: an adopted run's rows keep naming their immutable adoption commit.
                if previous is not None and ("adoption" in previous.data or "adoption_ref" in previous.data):
                    expected_ref = (previous.data["adoption_ref"] if "adoption_ref" in previous.data else
                                    {"step_index": previous.step_index, "content_sha256": expected_digest})
                    if checkpoint.data.get("adoption_ref") != expected_ref or "adoption" in checkpoint.data:
                        raise NativeProgressError("adopted native progress lost its adoption binding", reason="stale_claim")
                prior_link = previous.data.get("time_recovery") if previous is not None else None
                next_link = checkpoint.data.get("time_recovery")
                if next_link != prior_link:
                    from ai_workflow_engine.wait_contract import TimeExhaustionRecovery

                    if next_link is None:
                        raise NativeProgressError("persisted active time amendment cannot be cleared", reason="stale_claim")
                    link = TimeExhaustionRecovery.model_validate(next_link)
                    registered = record.time_recovery if delivery else None
                    owner = previous.data.get("delivery") or {} if previous is not None else {}
                    if (registered != link or previous is None
                            or previous.step_index != link.progress_revision
                            or expected_digest != link.progress_digest
                            or owner.get("wait_id") != link.amendment.source_wait_id
                            or owner.get("event_id") != link.amendment.source_event_id
                            or checkpoint.data.get("limits", {}).get("timeout_s") != link.amendment.new_total_timeout_s):
                        raise NativeProgressError("active time amendment lacks its exact linked claim", reason="stale_claim")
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

    def find_reverse(self, workflow_id, predicate):
        with self.coordinator._transaction():
            return self.store.find_reverse(workflow_id, predicate)

    def put_value(self, workflow_id, value):
        # Facts alone never grant acceptance. The cursor still crosses save's
        # authoritative claim+revision fence AFTER these immutable facts fsync.
        return self.store.put_value(workflow_id, value)

    def load_value(self, workflow_id, digest):
        return self.store.load_value(workflow_id, digest)
