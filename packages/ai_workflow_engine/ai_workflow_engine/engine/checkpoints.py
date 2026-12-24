"""Checkpoint stores for reusable workflow session progress."""

from __future__ import annotations

import json
import hashlib
import os
import re
import tempfile
from copy import deepcopy
from dataclasses import dataclass
from pathlib import Path
from typing import Any, BinaryIO, Iterator, Protocol

from ai_workflow_engine.byte_safety import assert_byte_safe, _iter_strict_json_chunks
from ai_workflow_engine.models import WorkflowCheckpoint


class CheckpointStore(Protocol):
    """Stores workflow checkpoints outside product domain state."""

    def save(self, checkpoint: WorkflowCheckpoint) -> None:
        ...

    def latest(self, workflow_id: str) -> WorkflowCheckpoint | None:
        ...

    def list(self, workflow_id: str) -> list[WorkflowCheckpoint]:
        ...

    def put_value(self, workflow_id: str, value: Any) -> str:
        """Idempotently publish content in this run; puts are not reference counts."""
        ...

    def load_value(self, workflow_id: str, digest: str) -> Any:
        ...


def _value_json(value: Any) -> bytes:
    # Preserve JSON object iteration order as well as values. Reordering here
    # would change capability inputs and their already-declared work keys.
    return json.dumps(value, separators=(",", ":"), allow_nan=False).encode("utf-8")


def _value_chunks(value: Any) -> Iterator[str]:
    # A registered wire is itself a JSON string. iterencode emits that entire
    # escaped string at once; the same ASCII escaper is composable per code point.
    if type(value) is str:
        yield '"'
        for offset in range(0, len(value), 64 * 1024):
            yield json.encoder.encode_basestring_ascii(value[offset:offset + 64 * 1024])[1:-1]
        yield '"'
    else:
        yield from _iter_strict_json_chunks(value)


def _private_directory(path: Path) -> None:
    for component in reversed((path.absolute(), *path.absolute().parents)):
        if component.is_symlink():
            raise ValueError("private native persistence refuses symlink paths")
        if not component.exists():
            try:
                component.mkdir(mode=0o700)
            except FileExistsError:
                if component.is_symlink() or not component.is_dir():
                    raise ValueError("private native directory changed during creation")
            parent_fd = os.open(component.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            try:
                os.fsync(parent_fd)
            finally:
                os.close(parent_fd)


class _ImmutableValues:
    """Private adapter files, not a value service or a user-payload serializer.

    A fact is durable before a manifest may reference it. Unreferenced facts are
    retained; they cannot authorize acceptance or an older-prefix fallback.
    """

    def __init__(self, root: Path) -> None:
        self.root = root
        self._written: set[tuple[str, str]] = set()

    def _directory(self, namespace: str, *, create: bool = False) -> Path:
        directory = self.root / hashlib.sha256(namespace.encode()).hexdigest()
        for component in (directory.absolute(), *directory.absolute().parents):
            if component.is_symlink():
                raise ValueError("private native persistence refuses symlink paths")
        if create:
            _private_directory(directory)
        return directory

    def _path(self, namespace: str, digest: str, *, create: bool = False) -> Path:
        if not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest):
            raise ValueError("invalid immutable native value digest")
        return self._directory(namespace, create=create) / digest

    def put(self, namespace: str, value: Any) -> str:
        assert_checkpoint_payload_safe(value)
        directory = self._directory(namespace, create=True)
        fd, temporary = tempfile.mkstemp(prefix="value-", dir=directory)
        try:
            hasher = hashlib.sha256()
            with os.fdopen(fd, "wb") as output:
                # Written chunks ARE the hashed chunks: no aggregate text/bytes
                # buffer and no second encoding pass. Keep the existing wire.
                for text in _value_chunks(value):
                    encoded = text.encode("utf-8")
                    if output.write(encoded) != len(encoded):
                        raise OSError("short immutable value write; no manifest accepted")
                    hasher.update(encoded)
                digest = hasher.hexdigest()
                path = self._path(namespace, digest)
                if (namespace, digest) not in self._written and not path.exists() and not path.is_symlink():
                    output.flush()
                    os.fsync(output.fileno())
            if (namespace, digest) in self._written:
                return digest  # Actual reads still verify every published byte.
            if path.exists() or path.is_symlink():
                self._verify(namespace, digest)  # Never repair an existing/corrupt value.
                self._written.add((namespace, digest))
                return digest
            try:
                os.link(temporary, path)  # Publish once, never replace another writer.
            except FileExistsError:
                self._verify(namespace, digest)
            directory_fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            try:
                os.fsync(directory_fd)
            finally:
                os.close(directory_fd)
        finally:
            os.unlink(temporary)
        self._written.add((namespace, digest))
        return digest

    def _verify(self, namespace: str, digest: str) -> None:
        # The newly encoded value already establishes valid JSON for this digest.
        # Authenticate the existing bytes without decoding an unused second body.
        path = self._path(namespace, digest)
        if path.is_symlink():
            raise ValueError("private native value refuses symlink")
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
        hasher = hashlib.sha256()
        with os.fdopen(fd, "rb") as source:
            while chunk := source.read(64 * 1024):
                hasher.update(chunk)
        if hasher.hexdigest() != digest:
            raise ValueError("immutable native value integrity mismatch")

    def get(self, namespace: str, digest: str) -> Any:
        path = self._path(namespace, digest)
        if path.is_symlink():
            raise ValueError("private native value refuses symlink")
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
        with os.fdopen(fd, "rb") as source:
            encoded = source.read()
        if hashlib.sha256(encoded).hexdigest() != digest:
            raise ValueError("immutable native value integrity mismatch")
        return json.loads(encoded)


class InMemoryCheckpointStore:
    """Checkpoint store for tests and short local runs."""

    def __init__(self) -> None:
        self._items: dict[str, list[WorkflowCheckpoint]] = {}
        self._values: dict[tuple[str, str], bytes] = {}

    def put_value(self, workflow_id: str, value: Any) -> str:
        assert_checkpoint_payload_safe(value)
        encoded = _value_json(value)
        digest = hashlib.sha256(encoded).hexdigest()
        self._values.setdefault((workflow_id, digest), encoded)
        return digest

    def _put_encoded_value(self, workflow_id: str, digest: str, encoded: bytes) -> None:
        """Engine-internal: the run value owner already admitted, encoded and hashed this
        exact JSON projection; keep its bytes once instead of encoding them again. Reads
        still authenticate these bytes against the digest."""
        self._values.setdefault((workflow_id, digest), encoded)

    def load_value(self, workflow_id: str, digest: str) -> Any:
        encoded = self._values[(workflow_id, digest)]
        if hashlib.sha256(encoded).hexdigest() != digest:
            raise ValueError("immutable native value integrity mismatch")
        return json.loads(encoded)

    def save(self, checkpoint: WorkflowCheckpoint) -> None:
        assert_checkpoint_payload_safe(checkpoint.data)
        self._items.setdefault(checkpoint.workflow_id, []).append(checkpoint)

    def latest(self, workflow_id: str) -> WorkflowCheckpoint | None:
        items = self._items.get(workflow_id, [])
        return items[-1] if items else None

    def list(self, workflow_id: str) -> list[WorkflowCheckpoint]:
        return list(self._items.get(workflow_id, []))

    def find_reverse(self, workflow_id: str, predicate) -> WorkflowCheckpoint | None:
        """Newest-first: the first committed revision of ``workflow_id`` the predicate accepts."""
        return next((item for item in reversed(self._items.get(workflow_id, [])) if predicate(item)), None)


class JsonlCheckpointStore:
    """Append-only history; latest validates the relevant suffix, list the full file."""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        _private_directory(self.path.parent)
        self._values = _ImmutableValues(self.path.with_name(self.path.name + ".values"))

    def put_value(self, workflow_id: str, value: Any) -> str:
        return self._values.put(workflow_id, value)

    def load_value(self, workflow_id: str, digest: str) -> Any:
        return self._values.get(workflow_id, digest)

    def save(self, checkpoint: WorkflowCheckpoint) -> None:
        assert_checkpoint_payload_safe(checkpoint.data)
        # One append, then fsync BEFORE acknowledging durable acceptance. A short
        # write is loud; readers never skip a torn row and fall back to an older cursor.
        encoded = (checkpoint.model_dump_json() + "\n").encode("utf-8")
        created = not self.path.exists()
        fd = os.open(self.path, os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        try:
            if os.write(fd, encoded) != len(encoded):
                raise OSError("short checkpoint append; durable acceptance was not committed")
            os.fsync(fd)
        finally:
            os.close(fd)
        if created:
            directory_fd = os.open(self.path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            try:
                os.fsync(directory_fd)
            finally:
                os.close(directory_fd)

    def latest(self, workflow_id: str) -> WorkflowCheckpoint | None:
        if self.path.is_symlink():
            raise ValueError("private checkpoint journal refuses symlink")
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

    def find_reverse(self, workflow_id: str, predicate) -> WorkflowCheckpoint | None:
        """G1: newest-first, ONE validated row at a time (the ``latest`` corruption semantics),
        the first revision of ``workflow_id`` the predicate accepts. Never ``list()``: a long
        history is scanned, not held."""
        if self.path.is_symlink():
            raise ValueError("private checkpoint journal refuses symlink")
        if not self.path.exists():
            return None
        with self.path.open("rb") as source:
            for line in _reverse_jsonl_lines(source):
                checkpoint = WorkflowCheckpoint.model_validate_json(line)
                if checkpoint.workflow_id == workflow_id and predicate(checkpoint):
                    return checkpoint
                del checkpoint
        return None

    def list(self, workflow_id: str) -> list[WorkflowCheckpoint]:
        if self.path.is_symlink():
            raise ValueError("private checkpoint journal refuses symlink")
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


@dataclass(frozen=True)
class _RecoveryProof:
    """One call's compact binding, never a retained registered machine or lease."""

    saved: WorkflowCheckpoint
    bindings: dict[str, str]
    durable_wait_id: str | None


class CompiledProgressJournal:
    """Private native machine progress in the EXISTING checkpoint-store port.

    This owns neither execution nor continuation claims. A row is engine-produced
    machine state, never an observation/trace import. Recovery must still cross
    the native claimed-delivery boundary; a store's mere presence is not a lease.
    """

    # S1: body slots are ValueRefs ({digest,size}) published by the run's value owner.
    schema = "compiled-progress-v3"

    def __init__(self, store: CheckpointStore) -> None:
        self.store = store
        # Writer-local construction state is never an authorization credential.
        # The fenced store re-reads the compact current revision under its lock.
        self._previous: WorkflowCheckpoint | None = None
        self._initialized = False
        self._value_refs: dict[str, str] = {}
        self._value_run_id: str | None = None

    @staticmethod
    def _digest(value: Any) -> str:
        encoded = json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)
        return hashlib.sha256(encoded.encode("utf-8")).hexdigest()

    def _manifest(self, run_id: str) -> WorkflowCheckpoint | None:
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

    def _put(self, run_id: str, value: Any) -> str:
        # Inputs here have already crossed the native Python projection/byte
        # guard. Hash the current JSON CONTENT, including in-place mutations.
        if self._value_run_id != run_id:
            self._value_refs.clear()
            self._value_run_id = run_id
        digest = hashlib.sha256(_value_json(value)).hexdigest()
        if digest in self._value_refs:
            return self._value_refs[digest]
        reference = self.store.put_value(run_id, value)
        if reference == digest:  # Differently encoding custom ports keep their own put path.
            self._value_refs[digest] = reference
        return reference

    def _get(self, run_id: str, digest: str) -> Any:
        try:
            return self.store.load_value(run_id, digest)
        except OSError as error:
            raise ValueError("immutable native value unavailable; no older-prefix fallback") from error

    def _pack_usage(self, run_id: str, usage: dict) -> dict:
        usage = dict(usage)
        usage["event_refs"] = [self._put(run_id, event) for event in usage.pop("events", [])]
        return usage

    def _compact_machine(self, run_id: str, packed: dict) -> dict:
        """The snapshot fields of a packed manifest; metadata decoded, NO body decoded."""
        machine = deepcopy(packed)
        for key in ("goal", "run_context"):
            machine[key] = self._get(run_id, machine.pop(key + "_ref"))
        for key in ("payload", "plan_artifact"):
            machine[key] = machine.pop(key + "_ref")
        machine["artifacts"] = [self._get(run_id, digest) for digest in machine["artifacts"]]
        machine["usage"] = dict(machine["usage"])
        machine["usage"]["events"] = [self._get(run_id, digest) for digest in machine["usage"].pop("event_refs")]
        return machine

    def _pack_snapshot(self, run_id: str, snapshot: Any) -> dict:
        """Compact manifest: body slots are already references; only identity/metadata
        values (goal, run context, artifacts, usage events) cross the value port here."""
        data = snapshot.model_dump(mode="json")
        for key in ("goal", "run_context"):
            data[key + "_ref"] = self._put(run_id, data.pop(key))
        for key in ("payload", "plan_artifact"):
            data[key + "_ref"] = data.pop(key)
        data["artifacts"] = [self._put(run_id, artifact) for artifact in data["artifacts"]]
        data["usage"] = self._pack_usage(run_id, data["usage"])
        return data

    def values_incarnation(self, run_id: str) -> str | None:
        """The run value owner's persisted incarnation (None before the first record)."""
        saved = self._manifest(run_id)
        return None if saved is None else saved.data.get("values_incarnation")

    def load(self, run_id: str) -> WorkflowCheckpoint | None:
        """The committed manifest with its COMPACT snapshot wire (references only)."""
        loaded = self.load_snapshot(run_id)
        if loaded is None:
            return None
        saved, snapshot = loaded
        return saved.model_copy(update={"data": {**saved.data, "snapshot_json": snapshot.to_compact_json()}})


    def load_snapshot(self, run_id: str) -> tuple[WorkflowCheckpoint, Any] | None:
        """Native typed boundary: the committed position as a REFERENCE-backed snapshot.

        No accepted body is decoded here. Each selected body is authenticated later, at
        its own read, before use; full verification belongs to explicit export/adoption.
        """
        from ai_workflow_engine.snapshot import MachineSnapshot

        saved = self._manifest(run_id)
        if saved is None:
            return None
        snapshot = MachineSnapshot.model_validate(self._compact_machine(run_id, saved.data["machine"]))
        return saved, snapshot


    def validate_snapshot(self, definition: Any, snapshot: Any) -> tuple[WorkflowCheckpoint, Any]:
        loaded = self.load_snapshot(snapshot.run_context.workflow_id)
        if loaded is None:
            raise ValueError("native progress record missing; refusing continuation")
        saved, committed = loaded
        self.validate_loaded_snapshot(definition, snapshot, saved)
        return saved, committed

    def _visit_committed_slots(self, definition: Any, saved: WorkflowCheckpoint, *, wire: bool):
        """The committed compact position, its identity bindings and (optionally) its wire.

        S1: the wire is the COMPACT snapshot JSON; bodies stay in the value store.
        """
        from ai_workflow_engine.snapshot import MachineSnapshot

        run_id = saved.workflow_id
        compact = MachineSnapshot.model_validate(self._compact_machine(run_id, saved.data["machine"]))
        if compact.run_context.workflow_id != run_id:
            raise ValueError("native progress run/input/definition/goal binding changed")
        bindings = self._snapshot_bindings(definition, compact)
        return compact, bindings, (compact.to_compact_json() if wire else None)


    def registration_wire(self, definition: Any, run_id: str, initial: Any, goal: Any):
        """The exact committed COMPACT wire, without constructing a discarded live machine."""
        from ai_workflow_engine.models import WorkflowGoal

        saved = self._manifest(run_id)
        if saved is None:
            raise ValueError("native progress record missing; refusing continuation")
        goal = WorkflowGoal.model_validate(goal)
        expected = {
            "definition_digest": definition.definition_digest(),
            "input_digest": self._input_binding(initial),
            "goal_id": goal.goal_id,
            "goal_digest": self._digest(goal.model_dump(mode="json")),
        }
        compact, committed, wire = self._visit_committed_slots(definition, saved, wire=True)
        self._validate_bindings(definition, saved, [expected, committed])
        return saved, compact, wire


    def validate_loaded_snapshot(self, definition: Any, snapshot: Any, saved: WorkflowCheckpoint,
                                 *, additional_snapshots: tuple[Any, ...] = ()) -> None:
        """Recheck fresh compact authority, never rematerialize the same bodies."""
        expected_bindings = []
        for candidate in (snapshot, *additional_snapshots):
            if candidate.run_context.workflow_id != saved.workflow_id:
                raise ValueError("native progress run/input/definition/goal binding changed")
            expected_bindings.append(self._snapshot_bindings(definition, candidate))
        self._validate_bindings(definition, saved, expected_bindings)

    @staticmethod
    def _input_binding(initial: Any) -> str:
        """The run-input identity binding: the ``__input__`` value reference's digest."""
        from ai_workflow_engine.run_values import ValueRef

        if initial is None:
            raise ValueError("native progress requires the run's published __input__ reference")
        return ValueRef.model_validate(initial).digest

    def _snapshot_bindings(self, definition: Any, snapshot: Any) -> dict[str, str]:
        initial = snapshot.node_outputs.get("__input__", snapshot.payload)
        return {
            "definition_digest": definition.definition_digest(),
            "input_digest": self._input_binding(initial),
            "goal_id": snapshot.goal.goal_id,
            "goal_digest": self._digest(snapshot.goal.model_dump(mode="json")),
        }


    @staticmethod
    def _same_revision(saved: WorkflowCheckpoint, current: WorkflowCheckpoint | None) -> None:
        if (current is None or current.workflow_id != saved.workflow_id
                or current.workflow_type != saved.workflow_type or current.step_index != saved.step_index
                or current.metadata["content_sha256"] != saved.metadata["content_sha256"]):
            raise NativeProgressError("native progress revision changed during materialization; retry current progress")

    def _require_current(self, saved: WorkflowCheckpoint) -> WorkflowCheckpoint:
        current = self._manifest(saved.workflow_id)
        self._same_revision(saved, current)
        return current

    def _validate_bindings(self, definition: Any, saved: WorkflowCheckpoint, expected_bindings: list[dict]) -> None:
        # Re-read AFTER all candidate bindings have been computed. Both the
        # supplied request and restored state must match this ONE fresh revision.
        current = self._require_current(saved)
        if (current.workflow_type != definition.workflow_id
                or any(current.data.get(key) != value
                       for expected in expected_bindings for key, value in expected.items())):
            raise ValueError("native progress run/input/definition/goal binding changed")

    def restore_progress(self, definition: Any, snapshot: Any) -> WorkflowCheckpoint:
        """Restore execution controls against an ALREADY restored reference-backed machine.

        Accepted fanout items stay references; the active fanout node resolves them.
        """
        saved = self._manifest(snapshot.run_context.workflow_id)
        if saved is None:
            raise NativeProgressError("native progress record missing; refusing continuation")
        self.validate_loaded_snapshot(definition, snapshot, saved)
        return saved


    @staticmethod
    def _native_selection(saved: WorkflowCheckpoint, delivery: Any) -> tuple[bool, Any]:
        owner = saved.data.get("delivery") or {}
        link = delivery.get("time_recovery")
        if link is not None:
            from ai_workflow_engine.time_recovery import validate_recovery_source
            from ai_workflow_engine.wait_contract import TimeExhaustionRecovery
            from ai_workflow_engine.waits import _stored_model_data

            link = TimeExhaustionRecovery.model_validate(_stored_model_data(link))
            validate_recovery_source(saved, delivery, link)
            return True, link
        if not owner or owner.get("wait_id") != delivery["wait_id"]:
            return False, None
        if owner.get("event_id") != delivery["event_id"]:
            raise ValueError("native progress belongs to a different accepted event")
        return True, None

    def preflight_accounting(self, definition: Any, run_id: str, delivery: Any, *,
                             limits_for_goal: Any, acknowledgement: Any = None) -> None:
        """A compact refusal is NOT an execution/entry-validation credential."""
        from ai_workflow_engine.models import WorkflowGoal, WorkflowRunContext

        try:
            saved = self._manifest(run_id)
            if saved is None:
                raise ValueError("native progress record missing; refusing continuation")
            selected, link = self._native_selection(saved, delivery)
            if not selected:
                return  # Fresh registered-source waits keep their full original path.
            machine = saved.data["machine"]
            goal = WorkflowGoal.model_validate(self._get(run_id, machine["goal_ref"]))
            context = WorkflowRunContext.model_validate(self._get(run_id, machine["run_context_ref"]))
            if (saved.workflow_type != definition.workflow_id or machine["workflow_id"] != definition.workflow_id
                    or saved.data["definition_digest"] != definition.definition_digest()
                    or context.workflow_id != run_id or context.goal_id != goal.goal_id
                    or context.workflow_type != goal.workflow_type
                    or saved.data["goal_id"] != goal.goal_id
                    or saved.data["goal_digest"] != self._digest(goal.model_dump(mode="json"))):
                raise ValueError("native progress run/input/definition/goal binding changed")
            limits = limits_for_goal(goal)
            try:
                summary = self._recovery_usage(saved, link)
                self._accounting_usage(run_id, summary, limits, saved, delivery, acknowledgement)
            finally:
                self._require_current(saved)
        except NativeProgressError:
            raise
        except (ValueError, KeyError, TypeError) as exc:
            raise NativeProgressError(str(exc)) from exc

    def prepare_recovery(self, definition: Any, snapshot: Any, delivery: Any) -> _RecoveryProof | None:
        """Validate an entry, returning only compact facts needed after its release."""
        try:
            saved = self._manifest(snapshot.run_context.workflow_id)
            if saved is None:
                raise ValueError("native progress record missing; refusing continuation")
            selected, _ = self._native_selection(saved, delivery)
            if not selected:
                return None
            bindings = self._snapshot_bindings(definition, snapshot)
            if snapshot.run_context.workflow_id != saved.workflow_id:
                raise ValueError("native progress run/input/definition/goal binding changed")
            self._validate_bindings(definition, saved, [bindings])
            return _RecoveryProof(saved, bindings, snapshot.durable_wait_id)
        except NativeProgressError:
            raise
        except (ValueError, KeyError, TypeError) as exc:
            raise NativeProgressError(str(exc)) from exc

    def materialize_recovery(self, definition: Any, proof: _RecoveryProof, delivery: Any, *,
                             limits: Any = None, acknowledgement: Any = None) -> Any:
        """Caller releases its entry BEFORE this full latest-machine load."""
        try:
            loaded = self.load_snapshot(proof.saved.workflow_id)
            if loaded is None:
                raise ValueError("native progress record missing; refusing continuation")
            saved, recovered = loaded
            self._same_revision(proof.saved, saved)
            if recovered.run_context.workflow_id != saved.workflow_id:
                raise ValueError("native progress run/input/definition/goal binding changed")
            self._validate_bindings(definition, saved, [proof.bindings, self._snapshot_bindings(definition, recovered)])
            selected, link = self._native_selection(saved, delivery)
            if not selected:
                raise NativeProgressError("native recovery selection changed; retry current progress")
            return self._finish_recovery(saved, recovered, delivery, link, proof.durable_wait_id,
                                         limits, acknowledgement)
        except NativeProgressError:
            raise
        except (ValueError, KeyError, TypeError) as exc:
            raise NativeProgressError(str(exc)) from exc

    def _finish_recovery(self, saved: WorkflowCheckpoint, recovered: Any, delivery: Any, link: Any,
                         durable_wait_id: str | None, limits: Any, acknowledgement: Any) -> Any:
        if link is not None:
            from ai_workflow_engine.time_recovery import recovery_snapshot

            recovered = recovery_snapshot(self, saved, recovered, delivery, link)
        if saved.data.get("pending_invocations"):
            usage = self._recovery_usage(saved, None, recovered.usage)
            recovered = recovered.model_copy(update={"usage": usage.model_dump(mode="json")})
        try:
            recovered = self._validate_accounting(recovered, limits, saved, delivery, acknowledgement)
        finally:
            self._require_current(saved)
        return recovered.model_copy(update={
            "durable_wait_id": delivery["wait_id"] if link is not None else durable_wait_id})

    def remaining_limits(self, run_id: str, current: Any) -> Any:
        """Ordinary Continue cannot grant limits; a committed time link is explicit."""
        saved = self._manifest(run_id)
        original = saved.data["limits"] if saved is not None else {}
        if saved is not None and saved.data.get("time_recovery") is not None:
            from ai_workflow_engine.time_recovery import amended_limits

            current = amended_limits(saved.data["time_recovery"], current)
        return self._intersect_limits(original, current)

    @staticmethod
    def _intersect_limits(original: dict, current: Any) -> Any:
        values = current.model_dump()
        for key, prior in original.items():
            if prior is not None:
                values[key] = prior if values[key] is None else min(prior, values[key])
        return type(current).model_validate(values)

    def validate_local_resume(self, definition: Any, snapshot: Any) -> None:
        """A private ordinary-work cursor is not a public local suspension."""
        saved, committed = self.validate_snapshot(definition, snapshot)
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
        try:
            # Typed callers own their entry. Builder releases a native-selected
            # entry via the split proof path; fresh registered-source callers
            # need just this one load/selection, not another preparation read.
            saved = self._manifest(snapshot.run_context.workflow_id)
            if saved is None:
                raise ValueError("native progress record missing; refusing continuation")
            selected, link = self._native_selection(saved, delivery)
            if not selected:
                _compact, committed, _wire = self._visit_committed_slots(definition, saved, wire=False)
                if snapshot.run_context.workflow_id != saved.workflow_id:
                    raise ValueError("native progress run/input/definition/goal binding changed")
                self._validate_bindings(definition, saved, [self._snapshot_bindings(definition, snapshot), committed])
                return self._validate_accounting(snapshot, limits, saved, delivery, acknowledgement)
            loaded, recovered = self.load_snapshot(snapshot.run_context.workflow_id)
            self._same_revision(saved, loaded)
            self.validate_loaded_snapshot(definition, snapshot, loaded, additional_snapshots=(recovered,))
            return self._finish_recovery(saved, recovered, delivery, link, snapshot.durable_wait_id,
                                         limits, acknowledgement)
        except NativeProgressError:
            raise
        except (ValueError, KeyError, TypeError) as exc:
            raise NativeProgressError(str(exc)) from exc

    def _recovery_usage(self, saved: WorkflowCheckpoint, link: Any, native_usage: Any = None) -> Any:
        from ai_workflow_engine.models import WorkflowUsageEvent, WorkflowUsageSummary

        if link is not None:
            from ai_workflow_engine.time_recovery import merged_usage

            summary = merged_usage(self, saved, link, native_usage)
        else:
            if native_usage is None:
                packed = saved.data["machine"]["usage"]
                native_usage = {**{key: value for key, value in packed.items() if key != "event_refs"},
                                "events": [self._get(saved.workflow_id, digest) for digest in packed["event_refs"]]}
            summary = WorkflowUsageSummary.model_validate(native_usage)
        unknown = saved.data.get("pending_invocations", {})
        unsafe = [key for key, value in unknown.items() if value["recovery"] == "never"]
        if unsafe:
            raise NativeProgressError(
                f"unknown in-flight effects at {unsafe!r}; explicit capability safe_retry/"
                "idempotent disposition is required before recovery", reason="unsafe_recovery",
            )
        for key, pending in unknown.items():
            if pending.get("kind") in {"agent", "external"}:
                summary.worker_call_count = max(summary.worker_call_count, pending["worker_count_at_start"] + 1)
            summary.add_event(WorkflowUsageEvent(
                provider=pending["provider"], model=pending["model"],
                operation="chat" if pending["kind"] in {"llm", "agent"} else "tool",
                node=pending["node_id"], run_id=saved.workflow_id,
                usage_error="usage_event_missing", success=False,
                error="completion/remaining usage unknown after execution loss",
                event_id="unknown-" + self._digest([saved.workflow_id, saved.step_index, key]),
                metadata={"unknown_inflight": True, "work_key": key,
                          "usage_unknown": bool(pending.get("metered") or pending.get("kind") in {"llm", "agent", "external"}),
                          "known_usage_event_ids": pending["usage_event_ids"], "active_elapsed_unknown": True},
            ))
        return summary

    def _validate_accounting(self, snapshot: Any, limits: Any, saved: Any, delivery: Any, acknowledgement: Any) -> Any:
        from ai_workflow_engine.models import WorkflowUsageSummary

        summary = self._accounting_usage(snapshot.run_context.workflow_id,
            WorkflowUsageSummary.model_validate(snapshot.usage), limits, saved, delivery, acknowledgement)
        return (snapshot.model_copy(update={"usage": summary.model_dump(mode="json")})
                if acknowledgement is not None else snapshot)

    def _accounting_usage(self, run_id: str, summary: Any, limits: Any, saved: Any,
                          delivery: Any, acknowledgement: Any) -> Any:
        from ai_workflow_engine.wait_contract import AccountingUncertainty

        effective = self.remaining_limits(run_id, limits) if limits is not None else None
        if effective is not None and delivery.get("time_recovery") is not None:
            from ai_workflow_engine.time_recovery import amended_limits

            effective = amended_limits(delivery["time_recovery"], effective)
        events = summary.events
        unknown_time = any(event.metadata.get("active_elapsed_unknown") for event in events)
        unknown_cost = bool(summary.terminal_uncertainties) or any(event.metadata.get("usage_unknown") for event in events)
        uncertainty = None
        if unknown_time or unknown_cost:
            uncertainty = AccountingUncertainty(
                run_id=run_id, wait_id=delivery["wait_id"],
                registration_id=delivery["registration_id"], event_id=delivery["event_id"],
                claim_version=delivery["wait_version"], progress_revision=saved.step_index,
                progress_digest=saved.metadata["content_sha256"],
                unknown_event_ids=tuple(sorted({event.event_id for event in events
                    if event.metadata.get("active_elapsed_unknown") or event.metadata.get("usage_unknown")}
                    | {fact.uncertainty_id for fact in summary.terminal_uncertainties})),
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
            return summary
        if effective is not None and (
                effective.timeout_s is not None and unknown_time
                or effective.max_estimated_usd is not None and unknown_cost):
            raise NativeProgressError(
                "historical active time/usage is unknown; the original capped remainder "
                "cannot be proven, and Continue does not grant a fresh allowance",
                reason="accounting_unknown",
                accounting_uncertainty=uncertainty,
            )
        return summary

    def record(self, definition: Any, snapshot: Any, *, position: str = "after", fanout_progress: Any = None, pending_invocations: Any = None, delivery: Any = None, limits: Any = None, time_recovery: Any = None, values_incarnation: Any = None, pending_retrace: Any = None) -> None:
        from ai_workflow_engine.byte_safety import assert_byte_safe
        from pydantic import TypeAdapter

        if position not in {"before", "after"}:
            raise ValueError("native progress cursor position must be before or after")
        # S1: every body was admitted (byte-checked BEFORE projection) once, at publication.
        # This machine carries references and metadata only, so recording is O(metadata).
        assert_byte_safe(snapshot.model_dump(), mode="persist", path="native_progress.snapshot")
        run_id = snapshot.run_context.workflow_id
        input_digest = self._input_binding(snapshot.node_outputs.get("__input__", snapshot.payload))
        if not self._initialized:
            self._previous = self._manifest(run_id)
            self._initialized = True
        previous = self._previous
        identity = {
            "definition_digest": definition.definition_digest(),
            "input_digest": input_digest,
            "goal_id": snapshot.goal.goal_id,
            "goal_digest": self._digest(snapshot.goal.model_dump(mode="json")),
        }
        if previous is not None and any(previous.data.get(k) != v for k, v in identity.items()):
            raise ValueError("native progress run/input/definition binding changed")
        prior_incarnation = previous.data.get("values_incarnation") if previous is not None else None
        if prior_incarnation is not None and values_incarnation is not None and values_incarnation != prior_incarnation:
            raise ValueError("native progress run value owner incarnation changed")
        data, status = self._manifest_data(
            snapshot, previous, identity=identity, values_incarnation=prior_incarnation or values_incarnation,
            position=position, fanout_progress=fanout_progress, pending_invocations=pending_invocations,
            delivery=delivery, limits=limits, time_recovery=time_recovery)
        if pending_retrace is not None:  # the step it names has not run yet
            data["pending_retrace"] = {
                "target": pending_retrace["target"],
                "provenance": jsonable_checkpoint_data(pending_retrace["provenance"]),
            }
        self._save(run_id, definition.workflow_id, data, status=status)

    def _manifest_data(self, snapshot: Any, previous: Any, *, identity: dict, values_incarnation: Any,
                       position: str, fanout_progress: Any, pending_invocations: Any, delivery: Any,
                       limits: Any, time_recovery: Any) -> tuple[dict, str]:
        """ONE builder of a v3 manifest row's data (ordinary records and the G1 adoption row)."""
        from ai_workflow_engine.byte_safety import assert_byte_safe
        from pydantic import TypeAdapter

        run_id = snapshot.run_context.workflow_id
        data = {
            "schema_version": self.schema,
            **identity,
            "values_incarnation": values_incarnation,
            "cursor": {"node_id": snapshot.suspended_node, "position": position},
            "machine": self._pack_snapshot(run_id, snapshot),
        }
        # Accepted fanout items already hold output references (published once).
        assert_byte_safe(fanout_progress or {}, mode="persist", path="native_progress.items")
        data["fanout_progress"] = json.loads(TypeAdapter(Any).dump_json(fanout_progress or {}))
        data["pending_invocations"] = jsonable_checkpoint_data(pending_invocations or {})
        data["delivery"] = dict(delivery or {})
        prior_limits = previous.data["limits"] if previous is not None else {}
        link = time_recovery or (previous.data.get("time_recovery") if previous is not None else None)
        if link is not None:
            from ai_workflow_engine.time_recovery import amended_limits
            from ai_workflow_engine.wait_contract import TimeExhaustionRecovery
            from ai_workflow_engine.waits import _stored_model_data

            link = TimeExhaustionRecovery.model_validate(_stored_model_data(link))
            data["time_recovery"] = link.model_dump(mode="json")
            if limits is not None:
                limits = amended_limits(link, limits)
            prior_limits = {**prior_limits, "timeout_s": link.amendment.new_total_timeout_s}
        data["limits"] = self._intersect_limits(prior_limits, limits).model_dump(mode="json") if limits is not None else {}
        # G1/A2b: every row after an adoption names that immutable adoption row (O(1) lookup).
        if previous is not None and "adoption" in previous.data:
            data["adoption_ref"] = {"step_index": previous.step_index,
                                    "content_sha256": previous.metadata["content_sha256"]}
        elif previous is not None and "adoption_ref" in previous.data:
            data["adoption_ref"] = dict(previous.data["adoption_ref"])
        node_status = snapshot.node_status.get(snapshot.suspended_node)
        status = (
            "waiting" if node_status == "requires_user_input"
            else "failed" if node_status in {"failed", "rejected"}
            else "running"
        )
        return data, status

    def adoption_row(self, definition: Any, snapshot: Any, legacy_head: WorkflowCheckpoint, *,
                     fanout_progress: Any, values_incarnation: str, adoption: dict,
                     position: str | None = None, time_recovery: Any = None) -> WorkflowCheckpoint:
        """G1: the FIRST v3 row of an adopted run (the adoption commit). Its predecessor is the
        exact legacy v2 head; cursor, delivery owner, pending invocations, recovery link and
        limits are that head's, verbatim; ``adoption`` is the closed command/target preimage.
        A FRESH-edge head (still the parent's) instead carries what the child's first row would:
        the re-entry ``position`` and the explicit ``time_recovery`` link with the
        ``_manifest_data`` prior-limits rule (the bound time total replaced).
        Returned unsaved: only the coordinator's adoption transaction appends it."""
        run_id = snapshot.run_context.workflow_id
        identity = {
            "definition_digest": definition.definition_digest(),
            "input_digest": self._input_binding(snapshot.node_outputs.get("__input__", snapshot.payload)),
            "goal_id": snapshot.goal.goal_id,
            "goal_digest": self._digest(snapshot.goal.model_dump(mode="json")),
        }
        data, status = self._manifest_data(
            snapshot, None, identity=identity, values_incarnation=values_incarnation,
            position=position or legacy_head.data["cursor"]["position"], fanout_progress=fanout_progress,
            pending_invocations=legacy_head.data.get("pending_invocations") or {},
            delivery=adoption["delivery"], limits=None,
            time_recovery=time_recovery if time_recovery is not None else legacy_head.data.get("time_recovery"))
        data["limits"] = dict(legacy_head.data.get("limits") or {})
        if time_recovery is not None:
            data["limits"]["timeout_s"] = data["time_recovery"]["amendment"]["new_total_timeout_s"]
        data["adoption"] = {key: value for key, value in adoption.items() if key != "delivery"}
        return WorkflowCheckpoint(
            workflow_id=run_id, workflow_type=definition.workflow_id, session_id=run_id,
            step_index=legacy_head.step_index + 1, status=status, data=data,
            metadata={"content_sha256": self._digest(data),
                      "previous_content_sha256": legacy_head.metadata["content_sha256"]},
        )

    def record_result(self, run_id: str, workflow_type: str, association: dict, *, status: str) -> WorkflowCheckpoint:
        """Write ONE return-boundary revision carrying the compact result association.

        It repeats the committed position unchanged and goes through the same fenced save
        (claim/revision/hash-chain checks). Returns the written revision for exact binding.
        """
        previous = self._manifest(run_id)
        if previous is None:
            raise ValueError("native progress record missing; a result revision needs its run")
        self._previous, self._initialized = previous, True
        manifest_status = {"completed": "completed", "partial": "completed",
                           "failed": "failed", "requires_user_input": "waiting"}[status]
        self._save(run_id, workflow_type, {**previous.data, "result": association}, status=manifest_status)
        return self._previous

    def result_revision(self, run_id: str, step_index: int, content_sha256: str) -> dict:
        """The exact committed revision a manifest-bound result names (integrity checked)."""
        for checkpoint in self.store.list(run_id):
            if checkpoint.step_index != step_index:
                continue
            checkpoint = WorkflowCheckpoint.model_validate(checkpoint.model_dump(mode="json"))
            data = checkpoint.data
            if (checkpoint.workflow_id != run_id or data.get("schema_version") != self.schema
                    or checkpoint.metadata.get("content_sha256") != content_sha256
                    or self._digest(data) != content_sha256 or "result" not in data):
                break
            return data
        raise ValueError("the committed result revision is unavailable or does not match its binding")

    def _save(self, run_id: str, workflow_type: str, data: dict, *, status: str) -> None:
        previous = self._previous
        checkpoint = WorkflowCheckpoint(
            workflow_id=run_id,
            workflow_type=workflow_type,
            session_id=run_id,
            step_index=(previous.step_index + 1 if previous is not None else 0),
            status=status,
            data=data,
            metadata={"content_sha256": self._digest(data),
                      "previous_content_sha256": previous.metadata["content_sha256"] if previous is not None else None},
        )
        self.store.save(checkpoint)
        self._previous = checkpoint

    def record_usage(self, *, run_id: str, node_id: str, usage: Any,
                     active_elapsed_s: float, pending_invocations: dict, limits: Any) -> None:
        """A usage revision changes facts/accounting, not accepted structured work."""
        previous = self._previous
        if previous is None or previous.workflow_id != run_id:
            raise ValueError("native usage requires its preceding invocation checkpoint")
        assert_checkpoint_payload_safe(usage.model_dump())
        if previous.data.get("time_recovery") is not None:
            from ai_workflow_engine.time_recovery import amended_limits

            limits = amended_limits(previous.data["time_recovery"], limits)
        data = {**previous.data,
                "cursor": {"node_id": node_id, "position": "before"},
                "pending_invocations": jsonable_checkpoint_data(pending_invocations),
                "limits": self._intersect_limits(previous.data["limits"], limits).model_dump(mode="json")}
        data["machine"] = {**data["machine"], "active_elapsed_s": active_elapsed_s,
                           "usage": self._pack_usage(run_id, usage.model_dump(mode="json"))}
        self._save(run_id, previous.workflow_type, data, status="running")
