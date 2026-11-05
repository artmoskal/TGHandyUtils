"""Durable-wait coordination — W1 public contract (models + vocabulary ONLY).

This is a dependency-light LEAF: pydantic + stdlib. No provider, viewer, or executor
imports. Wait intent is explicit machine data:

- ``LocalWaitPolicy``  — today's in-process suspension: the snapshot is exposed publicly and
  the product resumes it directly (``engine.resume``). No coordinator, no wall clock.
- ``DurableWaitPolicy`` — the wait must be REGISTERED with a product-owned coordinator
  before the engine exposes anything (W2); a finite timeout and one declared ``on_timeout``
  transition are mandatory; the public result carries a typed ``WaitHandle``, never a raw
  snapshot (C1).

Lifecycle vocabulary (C5): processing status is separate from resolution reason.
``overdue`` is a DERIVED health predicate (pending + deadline passed), never a stored
terminal status — a passed deadline proves nothing about timeout processing.
"""

from __future__ import annotations

import hashlib
import json
import uuid
from collections import deque
from datetime import datetime, timezone
from typing import Annotated, Any, Dict, Literal, Optional, Protocol, Union, runtime_checkable

from pydantic import model_validator, AwareDatetime, BaseModel, ConfigDict, Field, field_validator

__all__ = [
    "WaitClaimOutcome",
    "WaitDeliveryCommit",
    "WaitCoordinator",
    "WaitRegistrationAbortOutcome",
    "WaitRegistrationSettlementError",
    "InMemoryWaitCoordinator",
    "WAIT_STATUSES",
    "FAILURE_KINDS",
    "RESOLUTION_KINDS",
    "LocalWaitPolicy",
    "DurableWaitPolicy",
    "WaitPolicy",
    "WaitEvent",
    "WaitRecord",
    "WaitRecoveryPolicyAmendment",
    "WaitRecoveryPolicyChange",
    "WaitReceipt",
    "WaitClaim",
    "WaitHandle",
    "WaitHealth",
    "wait_policy_from",
]

from ai_workflow_engine.wait_contract import WAIT_STATUSES, WaitHandle, WaitStatus, TimeExhaustionRecovery  # noqa: F401

# W3R.3/R0: closed terminal-failure vocabulary — persisted on WaitRecord and VALIDATED
# at the store boundary (an unlisted kind would make the record unloadable on reconnect).
FAILURE_KINDS = ("digest_mismatch", "snapshot_missing", "attempts_exhausted", "resume_failed", "cancelled")
# (re-exported: the contract leaf is the one shared source for the run-result surface)

RESOLUTION_KINDS = ("signal", "timeout")
ResolutionKind = Literal["signal", "timeout"]


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _stored_model_data(value: Any) -> Any:
    """Project persisted model objects to their complete raw representation.

    Pydantic trusts nested model instances by default. A store containing a
    ``model_copy(update=...)`` forgery must therefore be converted recursively before the
    current contract is revalidated, including hidden extra mappings at every model depth.
    """

    if isinstance(value, BaseModel):
        raw = dict(vars(value))
        extra = getattr(value, "__pydantic_extra__", None)
        if isinstance(extra, dict):
            raw.update(extra)
        return {key: _stored_model_data(item) for key, item in raw.items()}
    if isinstance(value, dict):
        return {key: _stored_model_data(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_stored_model_data(item) for item in value]
    if isinstance(value, tuple):
        return tuple(_stored_model_data(item) for item in value)
    return value


class LocalWaitPolicy(BaseModel):
    """Explicitly local/in-process wait: snapshot exposed, product resumes directly."""

    model_config = ConfigDict(extra="forbid")

    mode: Literal["local"] = "local"


_AttemptLimit = Annotated[int, Field(strict=True, ge=1)] | None


class DurableWaitPolicy(BaseModel):
    """Registered durable wait: finite timeout + declared timeout route are MANDATORY."""

    model_config = ConfigDict(extra="forbid")

    mode: Literal["durable"] = "durable"
    timeout_s: float
    max_resume_attempts: _AttemptLimit = 3
    # correlation keys the product's signal ingress must echo (values are product-owned)
    signal_correlation: Dict[str, str] = Field(default_factory=dict)

    @field_validator("timeout_s")
    @classmethod
    def _finite_positive(cls, value: float) -> float:
        import math

        if not math.isfinite(value) or value <= 0:
            raise ValueError(f"durable wait timeout_s must be a finite positive number, got {value}")
        return value


class WaitRecoveryPolicyAmendment(BaseModel):
    """Explicit widening of one registration's recovery policy, never a retry command."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    command_id: str = Field(min_length=1)
    expected_version: int = Field(strict=True, ge=1)
    expected_max_resume_attempts: _AttemptLimit
    new_max_resume_attempts: _AttemptLimit
    reason: str = Field(min_length=1, max_length=500)

    @field_validator("command_id", "reason")
    @classmethod
    def _nonblank(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("policy amendment command_id/reason must not be blank")
        return value

    @model_validator(mode="after")
    def _widens_only(self):
        old, new = self.expected_max_resume_attempts, self.new_max_resume_attempts
        if old is None or new is not None and new <= old:
            raise ValueError("recovery policy amendment must widen a finite attempt limit")
        return self


class WaitRecoveryPolicyChange(BaseModel):
    """Accepted policy command and its retained application facts."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    amendment: WaitRecoveryPolicyAmendment
    applied_at: AwareDatetime
    resume_attempts_at_change: int = Field(strict=True, ge=0)


def _require_recovery_policy_support(coordinator: Any) -> Any:
    import inspect

    method = getattr(coordinator, "amend_recovery_policy", None)
    if method is None or not inspect.iscoroutinefunction(inspect.unwrap(method)):
        raise TypeError("unbounded recovery requires async coordinator.amend_recovery_policy")
    return method


WaitPolicy = Union[LocalWaitPolicy, DurableWaitPolicy]


def wait_policy_from(value: Any) -> "LocalWaitPolicy | DurableWaitPolicy":
    """Normalize a policy declaration (model or dict) — loud on anything else."""

    if isinstance(value, (LocalWaitPolicy, DurableWaitPolicy)):
        return value
    if isinstance(value, dict):
        mode = value.get("mode")
        if mode == "local":
            return LocalWaitPolicy.model_validate(value)
        if mode == "durable":
            return DurableWaitPolicy.model_validate(value)
        raise ValueError(f"wait policy dict requires mode 'local' or 'durable', got {mode!r}")
    raise TypeError(f"unsupported wait policy declaration: {type(value).__name__}")


class WaitEvent(BaseModel):
    """One delivered outcome for a wait — signal or timeout; event_id deduplicates."""

    model_config = ConfigDict(extra="forbid")

    kind: ResolutionKind
    event_id: str
    payload: Any = None

    @field_validator("payload")
    @classmethod
    def _payload_byte_safe(cls, value: Any) -> Any:
        # W1R.1: durable coordinators PERSIST this — raw bytes/media are unrepresentable,
        # enforced with the engine's canonical persisted-state rule.
        if value is not None:
            from ai_workflow_engine.byte_safety import assert_byte_safe  # dependency-light leaf

            assert_byte_safe(value, mode="persist", path="wait_event.payload")
        return value

    @field_validator("event_id")
    @classmethod
    def _non_empty(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("event_id must be non-empty — it is the deduplication key")
        return value


WAIT_RECORD_SCHEMA_VERSION = "wait-v2"


class WaitRecord(BaseModel):
    """The engine-owned wait state a coordinator persists (snapshot itself is store-owned).

    v0.11 clean contract (manifest row M12): the record is VERSIONED and closed — a
    coordinator returning any non-current record shape fails loudly at validation. The
    current line has no importer for old persisted waits (approved policy: pending old waits
    are settled or discarded under their historical tag).
    """

    model_config = ConfigDict(extra="forbid")

    record_schema_version: Literal["wait-v2"]
    wait_id: str
    run_id: str
    workflow_id: str
    suspended_node: str
    policy: DurableWaitPolicy
    # W2B.1/W2C.1: the machine identity is PERSISTED and MANDATORY — W3 compares this
    # against the currently registered definition before resuming; a blank digest would
    # silently disable changed-machine protection and is rejected at construction.
    definition_digest: str
    status: WaitStatus = "pending"
    resolution_kind: Optional[ResolutionKind] = None  # set only when an event WINS (C5)
    created_at: AwareDatetime = Field(default_factory=_utc_now)

    @model_validator(mode="before")
    @classmethod
    def _current_record_version_only(cls, data: Any) -> Any:
        if isinstance(data, dict):
            found = data.get("record_schema_version")
            if found != WAIT_RECORD_SCHEMA_VERSION:
                raise ValueError(
                    f"unsupported wait-record schema: expected {WAIT_RECORD_SCHEMA_VERSION!r}, "
                    f"got {found!r} — non-current waits are not readable by this line "
                    f"(discard them or inspect with the matching historical tag)"
                )
        return data
    deadline_at: AwareDatetime
    version: int = Field(default=1, ge=1)
    # v0.11.6 C2R: identifies the invocation that created this registration
    # incarnation. Exact retries carry a fresh attempted id, but the persisted record
    # retains the original creator. The adapter uses this with its attempt-participant
    # set to decide compensation atomically; it is lifecycle state, not authorization.
    registration_attempt_id: str
    # Non-null ONLY on an explicit terminal-time successor. Historical readers
    # fail closed rather than silently resuming the original entry snapshot.
    time_recovery: Optional[TimeExhaustionRecovery] = None
    recovery_policy_changes: list[WaitRecoveryPolicyChange] = Field(default_factory=list)

    @field_validator("definition_digest", "registration_attempt_id")
    @classmethod
    def _non_blank_identity(cls, value: str) -> str:
        if not value.strip():
            raise ValueError(
                "definition_digest and registration_attempt_id must be non-blank "
                "lifecycle identities"
            )
        return value
    resume_attempts: int = Field(default=0, ge=0)
    # W3R.3: terminal failure truth is PERSISTED, not just returned — a reconnected
    # product must be able to tell WHY a wait failed (closed vocabulary + bounded detail).
    failure_kind: Optional[
        Literal["digest_mismatch", "snapshot_missing", "attempts_exhausted", "resume_failed", "cancelled"]
    ] = None
    failure_detail: Optional[str] = Field(default=None, max_length=500)
    # W3R.3a/R1: immutable terminal-observation lineage, captured AT REGISTRATION. This is
    # the LOGICAL run position (segment index) of the suspending run-half — stable across
    # physical delivery attempts, so crash-retry re-registration of a chained wait stays
    # byte-identical. None = the suspension ran without observation (no on-disk group
    # exists that could misreport).
    origin_segment_index: Optional[int] = Field(default=None, ge=0)
    # Related-run id captured at REGISTRATION as immutable truth: terminal and abandoned
    # evidence writers project it without touching any live run context or registry.
    # Optional; never a storage/dedup/scheduling key.
    correlation_id: Optional[str] = None

    @field_validator("correlation_id")
    @classmethod
    def _non_blank_correlation(cls, value):
        from ai_workflow_engine.correlation import validate_optional_correlation

        return validate_optional_correlation(value)

    @model_validator(mode="after")
    def _policy_history(self):
        commands = set()
        previous = None
        for change in self.recovery_policy_changes:
            command = change.amendment
            if (command.command_id in commands or command.expected_version >= self.version
                    or change.resume_attempts_at_change > self.resume_attempts):
                raise ValueError("recovery policy history identity/version/attempts mismatch")
            if previous is not None and (
                command.expected_version <= previous.amendment.expected_version
                or command.expected_max_resume_attempts != previous.amendment.new_max_resume_attempts
                or change.resume_attempts_at_change < previous.resume_attempts_at_change
            ):
                raise ValueError("recovery policy history is not a monotonic contiguous limit chain")
            commands.add(command.command_id)
            previous = change
        if previous is not None and previous.amendment.new_max_resume_attempts != self.policy.max_resume_attempts:
            raise ValueError("recovery policy history differs from the effective limit")
        return self


class WaitReceipt(BaseModel):
    """Adapter ATTESTATION that wait state + timeout intent were accepted together (C2).

    This is a registration result, NOT proof — the engine validates its shape, fails loudly
    on mismatch, and otherwise trusts the configured adapter like any capability handler."""

    model_config = ConfigDict(extra="forbid")

    registration_id: str
    wait_id: str
    wait_version: int = Field(ge=1)
    accepted_deadline: AwareDatetime
    adapter_id: str


class WaitClaim(BaseModel):
    """Single-owner claim for event processing (C3): lease/version, not exactly-once magic."""

    model_config = ConfigDict(extra="forbid")

    wait_id: str
    wait_version: int = Field(ge=1)
    event_id: str
    claimed_at: AwareDatetime = Field(default_factory=_utc_now)
    lease_expires_at: Optional[AwareDatetime] = None


def wait_event_digest(event: WaitEvent) -> str:
    """Bind kind AND payload, not merely the caller's deduplication key."""
    event = WaitEvent.model_validate(_stored_model_data(event))
    encoded = json.dumps(event.model_dump(mode="json"), sort_keys=True,
                         separators=(",", ":"), allow_nan=False).encode()
    return hashlib.sha256(encoded).hexdigest()


def time_recovery_wait_id(source_wait_id: str, registration_id: str, version: int) -> str:
    key = json.dumps([source_wait_id, registration_id, version], separators=(",", ":"))
    return "wait-time-" + hashlib.sha256(key.encode()).hexdigest()[:32]


class WaitDeliveryCommit(BaseModel):
    """Executor-independent, byte-free public result bound to one accepted event.

    Adapters commit this envelope and the terminal transition in ONE transaction.
    It is not a trace cursor and cannot authorize another execution.
    """

    model_config = ConfigDict(extra="forbid")

    wait_id: str
    registration_id: str
    run_id: str
    workflow_id: str
    definition_digest: str
    event_id: str
    event_kind: ResolutionKind
    event_digest: str
    result: Dict[str, Any]

    @field_validator("result")
    @classmethod
    def _public_json_only(cls, value):
        from ai_workflow_engine.byte_safety import assert_byte_safe, _iter_strict_json_chunks

        assert_byte_safe(value, mode="persist", path="wait_outcome.result")
        # No fallback serializer, stringification, NaN conversion or dropped fields.
        # Validate the same JSON contract without concatenating a result-sized
        # string. The caller's full typed result remains live during this check.
        deque(_iter_strict_json_chunks(value), maxlen=0)
        return value

    def content_digest(self) -> str:
        from ai_workflow_engine.byte_safety import _iter_strict_json_chunks

        digest = hashlib.sha256()
        for chunk in _iter_strict_json_chunks(self.model_dump(mode="json")):
            digest.update(chunk.encode("utf-8"))
        return digest.hexdigest()


class WaitClaimOutcome(BaseModel):
    """W3.1: typed result of an atomic claim attempt — never an untyped error for losers.

    - ``claimed``: this caller owns processing (single active claimant; lease set).
    - ``duplicate``: the SAME event id was already accepted — idempotent, no execution.
    - ``already_processing``: a DIFFERENT event lost the race while a live claim exists.
    - ``not_accepted``: a DIFFERENT event arrived after acceptance (even with the lease
      expired) — accepted-event identity is FROZEN (W3R.2): lease recovery transfers
      execution ownership only to the SAME accepted event id; nothing ever replaces an
      accepted resolution. This is a TRANSIENT loser report (the wait is still alive) —
      deliberately distinct from the delivery-level terminal ``rejected`` (F10). Recovery
      of a lost accepted event is the product outbox's at-least-once redelivery duty.
    - ``terminal``: the wait already resolved — late events get the terminal state, never
      a re-execution.
    - ``attempts_exhausted``: bounded recovery ran out — the engine fails wait AND run.
    """

    model_config = ConfigDict(extra="forbid")

    kind: Literal[
        "claimed", "duplicate", "already_processing", "not_accepted", "terminal", "attempts_exhausted"
    ]
    record: WaitRecord
    claim: Optional[WaitClaim] = None
    committed_outcome: Optional[WaitDeliveryCommit] = None


class WaitTerminalOutcome(BaseModel):
    model_config = ConfigDict(extra="forbid")

    commit: WaitDeliveryCommit
    content_digest: str = Field(pattern=r"^[0-9a-f]{64}$")


class WaitRegistrationAbortOutcome(BaseModel):
    """v0.11.6 (C2): typed result of the atomic registration-abort operation.

    The engine calls ``abort_registration`` to settle a possibly-committed registration
    whose handle was NEVER exposed (observed caller cancellation, or a registration
    failure after the adapter may have committed). The vocabulary is closed:

    - ``absent``: nothing is committed under this wait id.
    - ``cancelled``: THIS call atomically moved the exact pending registration to
      ``cancelled``.
    - ``already_terminal``: the record is already settled — the caller inspects
      ``record.status`` (a previous compensation is idempotent; a completed/failed
      record means delivery or exhaustion won and execution truth is preserved).
    - ``not_creator``: this invocation reused a pre-existing registration and therefore
      owns no registration side effect to compensate.
    - ``refused_reused``: this invocation created the registration, but another
      invocation has since reused it; cancellation may not revoke a concurrently exposed
      handle.
    - ``refused_mismatch``: the stored receipt/machine does not match the expected
      registration incarnation — NOTHING was mutated.
    - ``refused_active_claim``: a live claimant owns the wait — NOTHING was mutated.
    """

    model_config = ConfigDict(extra="forbid")

    kind: Literal[
        "absent",
        "cancelled",
        "already_terminal",
        "not_creator",
        "refused_reused",
        "refused_mismatch",
        "refused_active_claim",
    ]
    record: Optional[WaitRecord] = None


class WaitRegistrationSettlementError(RuntimeError):
    """v0.11.6 (C2): an observed cancellation/registration failure could NOT be settled.

    Raised INSTEAD of a clean cancelled/failed report when compensation cannot prove the
    unexposed registration terminal or absent (cleanup raised, timed out, a delivery won
    the race, or the store is contested). Fail-loud: a caller must never be told a run
    cleanly cancelled or failed while an executable continuation may remain behind it."""


class WaitHealth(BaseModel):
    """Product-neutral coordinator health surface; ``overdue`` is DERIVED, never stored."""

    model_config = ConfigDict(extra="forbid")

    pending: int = Field(ge=0)
    claimed: int = Field(ge=0)
    overdue: int = Field(ge=0)
    # F9: claimed waits whose lease expired — invisible to due() (they are not pending),
    # unrecoverable by any other event (frozen acceptance), so they MUST be surfaced for
    # the product to redeliver the accepted event or cancel().
    stalled: int = Field(default=0, ge=0)
    # v0.11.5 (U1, SlackAzz AC-11): REQUIRED, deliberately no defaults — an adapter that has
    # not implemented the current health contract must fail loudly constructing this model,
    # never present a healthy-looking zero (latest-only line).
    # ``failed``: current count of records with status=="failed" (any failure_kind;
    # cancellations are a distinct status and never counted here).
    failed: int = Field(ge=0)
    # ``integrity_errors``: current count of persisted entries the adapter can enumerate but
    # cannot decode/validate as the current WaitRecord contract. Such entries are EXCLUDED
    # from every other count and counted here exactly once; the count clears when the entry
    # is repaired or removed. If the backend cannot be enumerated at all, ``health()`` must
    # RAISE — an outage must never be reported as integrity_errors=0.
    integrity_errors: int = Field(ge=0)
    oldest_pending_deadline: Optional[AwareDatetime] = None


# ====================================================================== W2: coordinator


@runtime_checkable
class WaitCoordinator(Protocol):
    """Product-owned durable-wait store/transport seam (W2). The engine calls REGISTER
    before exposing any durable suspension and trusts the attestation like it trusts a
    capability handler; delivery/claim mechanics land in W3. Implementations must persist
    wait state and timeout intent atomically IN THEIR OWN transactional domain (C2/C3)."""

    async def register(
        self, record: WaitRecord, snapshot_json: str, definition_json: str
    ) -> WaitReceipt: ...

    async def get(self, wait_id: str) -> Optional[WaitRecord]: ...

    async def load_receipt(self, wait_id: str) -> Optional[WaitReceipt]: ...

    async def load_snapshot(self, wait_id: str) -> Optional[str]: ...

    async def load_definition(self, wait_id: str) -> Optional[str]: ...

    async def claim_event(
        self, wait_id: str, event: WaitEvent, *, registration_id: str, lease_until: Any
    ) -> WaitClaimOutcome: ...

    async def abort_registration(
        self,
        wait_id: str,
        *,
        expected_registration_id: str,
        expected_registration_attempt_id: str,
        expected_definition_digest: str,
        reason: str,
    ) -> WaitRegistrationAbortOutcome: ...

    async def complete(self, wait_id: str, claim: WaitClaim, *, resolution_kind: str,
                       outcome: Optional[WaitDeliveryCommit] = None) -> WaitRecord: ...

    async def fail(
        self, wait_id: str, claim: WaitClaim, *, error: str, failure_kind: str = "resume_failed",
        outcome: Optional[WaitDeliveryCommit] = None,
    ) -> WaitRecord: ...


    async def due(self, now: Any) -> list: ...

    async def stalled(self, now: Any) -> list: ...

    async def cancel(self, wait_id: str, *, reason: str) -> WaitRecord: ...

    async def health(self) -> WaitHealth: ...


def _validated_recovery_parent(state: dict, record: WaitRecord):
    """Validate compact lineage without re-encoding a terminal result body."""
    from ai_workflow_engine.engine.checkpoints import NativeProgressError

    link = record.time_recovery
    parent_id = link.amendment.source_wait_id
    parent = state["records"].get(parent_id)
    receipt = state["receipts"].get(parent_id)
    binding = state.get("event_bindings", {}).get(parent_id) or {}
    outcome = state.get("outcomes", {}).get(parent_id)
    if (parent is None or receipt is None or parent.status != "failed" or parent.failure_kind != "resume_failed"
            or parent.run_id != record.run_id or parent.workflow_id != record.workflow_id
            or parent.definition_digest != record.definition_digest or parent.version != link.source_wait_version
            or receipt.registration_id != link.source_registration_id
            or state.get("accepted_events", {}).get(parent_id) != link.amendment.source_event_id
            or binding.get("event_digest") != link.source_event_digest
            or binding.get("outcome_digest") != link.source_outcome_digest
            or outcome is None
            or isinstance(outcome, dict) and (outcome.get("digest") != link.source_outcome_digest
                or outcome.get("wait_id") != parent_id or outcome.get("registration_id") != receipt.registration_id)):
        raise NativeProgressError("terminal recovery source binding changed", reason="ineligible_recovery")
    return parent


class InMemoryWaitCoordinator:
    """Deterministic reference implementation (W2.2): dict store + asyncio lock + INJECTED
    clock. It never fires anything itself — no task, thread, sleep, timer, or poll; timeouts
    are delivered explicitly by the caller/tests (`due(now)` merely reports)."""

    adapter_id = "in_memory"

    def __init__(
        self,
        *,
        clock: Any,
        shared_state: Optional[Dict[str, Dict]] = None,
        registration_id_factory: Optional[Any] = None,
    ) -> None:
        import asyncio

        if clock is None or not callable(clock):
            raise ValueError("InMemoryWaitCoordinator requires an injected clock callable")
        if registration_id_factory is not None and not callable(registration_id_factory):
            raise ValueError("registration_id_factory must be a callable returning a string")
        # v0.11.6 (C1): registration identity is OPAQUE and unique per newly accepted
        # incarnation — never derivable from the deterministic wait id, or a retired
        # incarnation's handle could claim its successor. The factory is injectable so
        # conformance tests assert with deterministic distinct ids instead of probability.
        self._registration_id_factory = registration_id_factory or (
            lambda: "reg-" + uuid.uuid4().hex
        )
        self._clock = clock
        self._lock = asyncio.Lock()
        # W2R.3: `shared_state` lets tests reconnect a SECOND coordinator over the same
        # backing store — the restart/reconnect story a durable adapter must support.
        state = shared_state if shared_state is not None else {}
        self._records: Dict[str, WaitRecord] = state.setdefault("records", {})
        self._snapshots: Dict[str, str] = state.setdefault("snapshots", {})
        self._definitions: Dict[str, str] = state.setdefault("definitions", {})
        self._receipts: Dict[str, WaitReceipt] = state.setdefault("receipts", {})
        self._registration_attempts: Dict[str, set[str]] = state.setdefault(
            "registration_attempts", {}
        )
        self._accepted_events: Dict[str, str] = state.setdefault("accepted_events", {})
        self._event_bindings: Dict[str, Dict] = state.setdefault("event_bindings", {})
        self._outcomes: Dict[str, WaitDeliveryCommit] = state.setdefault("outcomes", {})
        self._leases: Dict[str, Any] = state.setdefault("leases", {})
        self._claims: Dict[str, WaitClaim] = state.setdefault("claims", {})
        self._state = state

    async def register(
        self, record: WaitRecord, snapshot_json: str, definition_json: str
    ) -> WaitReceipt:
        async with self._lock:
            existing = self._records.get(record.wait_id)
            if existing is not None:
                existing_data = existing.model_dump()
                attempted_data = record.model_dump()
                existing_data.pop("registration_attempt_id", None)
                attempted_data.pop("registration_attempt_id", None)
                if (
                    existing_data == attempted_data
                    and self._snapshots.get(record.wait_id) == snapshot_json
                    and self._definitions.get(record.wait_id) == definition_json
                ):
                    self._registration_attempts.setdefault(
                        record.wait_id, {existing.registration_attempt_id}
                    ).add(record.registration_attempt_id)
                    # idempotent crash/retry re-register — DEFENSIVE result (W2C.2): the
                    # caller can never alias the stored receipt.
                    return self._receipts[record.wait_id].model_copy(deep=True)
                raise ValueError(
                    f"wait {record.wait_id!r} is already registered with DIFFERENT content — "
                    "duplicate registrations must be identical"
                )
            registration_id = str(self._registration_id_factory())
            if not registration_id.strip():
                raise ValueError("registration_id_factory produced a blank registration id")
            receipt = WaitReceipt(
                # v0.11.6 (C1): opaque per-incarnation identity — NEVER derived from the
                # deterministic wait id (a derivable id would let a retired incarnation's
                # handle claim a later registration of the same logical suspension).
                registration_id=registration_id,
                wait_id=record.wait_id,
                wait_version=record.version,
                accepted_deadline=record.deadline_at,
                adapter_id=self.adapter_id,
            )
            # W2B.3: defensive INPUT copies — a caller mutating its record/receipt objects
            # after registration cannot alias into the store.
            self._records[record.wait_id] = record.model_copy(deep=True)
            self._snapshots[record.wait_id] = snapshot_json
            self._definitions[record.wait_id] = definition_json
            self._receipts[record.wait_id] = receipt.model_copy(deep=True)
            self._registration_attempts[record.wait_id] = {
                record.registration_attempt_id
            }
            return receipt.model_copy(deep=True)

    async def get(self, wait_id: str) -> Optional[WaitRecord]:
        async with self._lock:
            record = self._records.get(wait_id)
            # defensive copy: callers cannot mutate stored state outside future claim ops
            return record.model_copy(deep=True) if record is not None else None

    async def load_receipt(self, wait_id: str) -> Optional[WaitReceipt]:
        """v0.11.6 (C1): the stored attestation for exact crash-retry reuse and
        acknowledgement-loss compensation — None for unknown ids, never fabricated."""

        async with self._lock:
            receipt = self._receipts.get(wait_id)
            return receipt.model_copy(deep=True) if receipt is not None else None

    async def load_snapshot(self, wait_id: str) -> Optional[str]:
        async with self._lock:
            return self._snapshots.get(wait_id)

    async def load_definition(self, wait_id: str) -> Optional[str]:
        async with self._lock:
            return self._definitions.get(wait_id)

    async def load_committed_outcome(self, wait_id: str, event_id: str) -> WaitTerminalOutcome:
        async with self._lock:
            record = self._records.get(wait_id)
            receipt = self._receipts.get(wait_id)
            binding = self._event_bindings.get(wait_id) or {}
            if (record is None or receipt is None or record.status not in {"failed", "completed"}
                    or self._accepted_events.get(wait_id) != event_id
                    or binding.get("event_id") != event_id or not binding.get("outcome_digest")):
                raise ValueError("matching committed terminal delivery is unavailable")
            body = WaitDeliveryCommit.model_validate(_stored_model_data(self._outcomes.get(wait_id)))
            self._validate_outcome(record, receipt, binding, body)
            if body.content_digest() != binding["outcome_digest"]:
                raise ValueError("committed delivery outcome digest mismatch")
            return WaitTerminalOutcome(commit=body, content_digest=binding["outcome_digest"])

    async def register_recovery(self, record: WaitRecord, *, checkpoint_store: Any) -> WaitReceipt:
        """ONE source incarnation -> ONE successor, under the existing claim lock."""
        from ai_workflow_engine.engine.checkpoints import CompiledProgressJournal, NativeProgressError

        record = WaitRecord.model_validate(_stored_model_data(record))
        link = record.time_recovery
        if link is None:
            raise ValueError("recovery registration requires its closed source binding")
        if record.wait_id != time_recovery_wait_id(link.amendment.source_wait_id, link.source_registration_id,
                                                  link.source_wait_version):
            raise ValueError("recovery id must name exactly one source incarnation")
        async with self._lock:
            parent_id = link.amendment.source_wait_id
            parent = _validated_recovery_parent(self._state, record)
            existing = self._records.get(record.wait_id)
            if existing is not None:
                if existing.time_recovery != link:
                    raise NativeProgressError("source already has a different recovery command", reason="ineligible_recovery")
                return self._receipts[record.wait_id].model_copy(deep=True)
            saved = checkpoint_store.latest(record.run_id)
            if (saved is None or saved.step_index != link.progress_revision
                    or saved.metadata.get("content_sha256") != link.progress_digest
                    or CompiledProgressJournal._digest(saved.data) != link.progress_digest):
                raise NativeProgressError("native progress changed before recovery registration", reason="stale_claim")
            if (record.status != "pending" or record.version != 1 or record.resume_attempts != 0
                    or record.policy != parent.policy
                    or record.suspended_node != saved.data["cursor"]["node_id"]):
                raise NativeProgressError("invalid recovery registration lifecycle/policy", reason="ineligible_recovery")
            registration_id = str(self._registration_id_factory())
            if not registration_id.strip():
                raise ValueError("registration_id_factory produced a blank registration id")
            child_receipt = WaitReceipt(
                registration_id=registration_id, wait_id=record.wait_id,
                wait_version=record.version, accepted_deadline=record.deadline_at, adapter_id=self.adapter_id,
            )
            self._records[record.wait_id] = record.model_copy(deep=True)
            self._receipts[record.wait_id] = child_receipt
            # Immutable source bodies are reused, not a serialized copy of accepted
            # native work. File storage retains and validates these bound refs.
            self._snapshots[record.wait_id] = self._snapshots[parent_id]
            self._definitions[record.wait_id] = self._definitions[parent_id]
            self._registration_attempts[record.wait_id] = {record.registration_attempt_id}
            return child_receipt.model_copy(deep=True)

    async def register_adoption(self, successor: WaitRecord, *, source_wait_id: str,
                                expected_registration_id: str, expected_version: int,
                                snapshot_json: str, definition_json: str, event_binding: Dict[str, Any],
                                checkpoint_store: Any, legacy_head: Dict[str, Any], committed: Any,
                                row_factory: Any) -> WaitReceipt:
        """G1: ONE source incarnation -> ONE adopted ordinary successor, in ONE control
        transaction: append the adoption commit (the first v3 row, carrying the successor
        registration minted here) and retire the source with the existing cancel semantics.

        ``committed`` is the already-appended adoption row when a crash separated the two
        writes; the exact retry then completes the control write with the row's registration.
        The checkpoint store is used RAW: this transaction already holds the control lock."""
        from ai_workflow_engine.engine.checkpoints import CompiledProgressJournal, NativeProgressError

        successor = WaitRecord.model_validate(_stored_model_data(successor))
        store = getattr(checkpoint_store, "store", checkpoint_store)
        async with self._lock:
            existing = self._records.get(successor.wait_id)
            if existing is not None:
                receipt = self._receipts[successor.wait_id]
                if committed is None or committed.data["adoption"]["target"]["registration_id"] != receipt.registration_id:
                    raise NativeProgressError("adopted successor has no matching adoption commit", reason="stale_claim")
                return receipt.model_copy(deep=True)
            source = self._records.get(source_wait_id)
            source_receipt = self._receipts.get(source_wait_id)
            if (source is None or source_receipt is None or source.run_id != successor.run_id
                    or source_receipt.registration_id != expected_registration_id
                    or source.version != expected_version or source.status not in {"pending", "claimed"}):
                raise NativeProgressError("adoption source changed after its observation", reason="stale_claim")
            lease = self._leases.get(source_wait_id)
            if source.status == "claimed" and lease is not None and lease > self._clock():
                raise NativeProgressError("adoption source has a LIVE claimant lease", reason="stale_claim")
            if committed is not None:
                registration_id = committed.data["adoption"]["target"]["registration_id"]
            else:
                head = store.latest(successor.run_id)
                if (head is None or head.step_index != legacy_head["step_index"]
                        or head.metadata.get("content_sha256") != legacy_head["content_sha256"]
                        or head.data.get("schema_version") == CompiledProgressJournal.schema):
                    raise NativeProgressError("adoption source head changed before commit", reason="stale_claim")
                registration_id = str(self._registration_id_factory())
                if not registration_id.strip():
                    raise ValueError("registration_id_factory produced a blank registration id")
                store.save(row_factory(registration_id))
            self._records[source_wait_id] = source.model_copy(update={
                "status": "cancelled", "version": source.version + 1, "failure_kind": "cancelled",
                "failure_detail": f"adopted:{successor.wait_id}"})
            self._leases.pop(source_wait_id, None)
            self._claims.pop(source_wait_id, None)
            receipt = WaitReceipt(
                registration_id=registration_id, wait_id=successor.wait_id, wait_version=successor.version,
                accepted_deadline=successor.deadline_at, adapter_id=self.adapter_id,
            )
            self._records[successor.wait_id] = successor.model_copy(deep=True)
            self._receipts[successor.wait_id] = receipt
            self._snapshots[successor.wait_id] = snapshot_json
            self._definitions[successor.wait_id] = definition_json
            self._registration_attempts[successor.wait_id] = {successor.registration_attempt_id}
            self._accepted_events[successor.wait_id] = event_binding["event_id"]
            self._event_bindings[successor.wait_id] = dict(event_binding)
            return receipt.model_copy(deep=True)

    async def registered_entry(self, wait_id: str) -> Dict[str, str]:
        """G1 C1: the registered snapshot body's IMMUTABLE owner, registration and outer-string
        digest, NEVER decoded. A recovery chain is walked through its compact links only: every
        hop's parent lineage is validated, a child must reuse exactly its parent's body, and a
        cycle refuses; the owner is the first non-recovery wait."""
        from ai_workflow_engine.engine.adoption import outer_string_digest
        from ai_workflow_engine.engine.checkpoints import NativeProgressError

        async with self._lock:
            owner, record, seen = wait_id, self._records.get(wait_id), set()
            while record is not None and record.time_recovery is not None:
                if owner in seen:
                    raise NativeProgressError("recovery entry chain is cyclic", reason="ineligible_recovery")
                seen.add(owner)
                parent = _validated_recovery_parent(self._state, record)
                if self._snapshots.get(owner) != self._snapshots.get(parent.wait_id):
                    raise NativeProgressError("recovery entry body differs from its bound parent",
                                              reason="ineligible_recovery")
                owner, record = parent.wait_id, parent
            body = self._snapshots.get(owner)
            receipt = self._receipts.get(owner)
            if record is None or not isinstance(body, str) or receipt is None:
                raise ValueError("registered wait entry body unavailable")
            return {"wait_id": owner, "registration_id": receipt.registration_id, "digest": outer_string_digest([body])}

    async def amend_recovery_policy(
        self, handle: WaitHandle, amendment: WaitRecoveryPolicyAmendment, *, current_digest: str
    ) -> WaitRecord:
        """Amend only a settled claimant's policy; expiry alone does not prove process death."""
        handle = WaitHandle.model_validate(_stored_model_data(handle))
        amendment = WaitRecoveryPolicyAmendment.model_validate(_stored_model_data(amendment))
        async with self._lock:
            stored = self._records.get(handle.wait_id)
            if stored is None:
                raise ValueError("unknown recovery policy target")
            record = WaitRecord.model_validate(_stored_model_data(stored))
            receipt = WaitReceipt.model_validate(_stored_model_data(self._receipts.get(handle.wait_id)))
            if (receipt.wait_id != record.wait_id or receipt.registration_id != handle.registration_id
                    or receipt.accepted_deadline != record.deadline_at
                    or receipt.wait_version > record.version
                    or any(getattr(handle, key) != getattr(record, key)
                           for key in ("wait_id", "run_id", "workflow_id", "suspended_node", "deadline_at"))
                    or current_digest != record.definition_digest):
                raise ValueError("recovery policy target registration/definition binding mismatch")
            if record.time_recovery is not None:
                _validated_recovery_parent(self._state, record)
            for change in record.recovery_policy_changes:
                if change.amendment.command_id == amendment.command_id:
                    if change.amendment != amendment:
                        raise ValueError("recovery policy command id reused with different content")
                    return record.model_copy(deep=True)
            if record.status not in {"pending", "claimed"}:
                raise ValueError("terminal recovery policy cannot be amended")
            if record.status == "claimed":
                lease = self._leases.get(record.wait_id)
                if lease is None or lease > self._clock():
                    raise ValueError("recovery policy requires a known expired lease and no live claimant process")
            if (record.version != amendment.expected_version
                    or record.policy.max_resume_attempts != amendment.expected_max_resume_attempts):
                raise ValueError("recovery policy expected version/limit changed")
            candidate = WaitRecord.model_validate({
                **_stored_model_data(record),
                "version": record.version + 1,
                "policy": {**record.policy.model_dump(), "max_resume_attempts": amendment.new_max_resume_attempts},
                "recovery_policy_changes": [
                    *[_stored_model_data(item) for item in record.recovery_policy_changes],
                    dict(amendment=_stored_model_data(amendment), applied_at=self._clock(),
                         resume_attempts_at_change=record.resume_attempts),
                ],
            })
            self._records[record.wait_id] = candidate
            return candidate.model_copy(deep=True)

    async def claim_event(
        self, wait_id: str, event: WaitEvent, *, registration_id: str, lease_until: Any
    ) -> WaitClaimOutcome:
        async with self._lock:
            record = self._records.get(wait_id)
            if record is None:
                raise KeyError(f"unknown wait id {wait_id!r}")
            # v0.11.6 (C1): registration possession is verified INSIDE the adapter's
            # transaction domain, BEFORE any record/event/attempt/lease mutation — a
            # handle from a never-exposed or retired incarnation must change nothing.
            receipt = self._receipts.get(wait_id)
            if receipt is None:
                raise ValueError(
                    f"wait {wait_id!r} has a record but no stored receipt — adapter "
                    "integrity failure; refusing to claim"
                )
            if registration_id != receipt.registration_id:
                raise ValueError(
                    f"registration identity mismatch for wait {wait_id!r}: the presented "
                    "handle does not name the accepted registration incarnation — delivery "
                    "requires the complete exposed WaitHandle"
                )
            accepted = self._accepted_events.get(wait_id)
            digest = wait_event_digest(event)
            if record.time_recovery is not None:
                _validated_recovery_parent(self._state, record)
                command = record.time_recovery.amendment
                expected = WaitEvent(kind="signal", event_id=command.event_id, payload=command.model_dump(mode="json"))
                if digest != wait_event_digest(expected):
                    raise ValueError("recovery registration accepts only its exact explicit command")
            binding = self._event_bindings.get(wait_id)
            if accepted is not None and (not isinstance(binding, dict)
                    or set(binding) != {"event_id", "event_kind", "event_digest", "outcome_digest"}
                    or binding.get("event_id") != accepted
                    or (binding.get("outcome_digest") is None and wait_id in self._outcomes)):
                raise ValueError("accepted wait event binding missing or corrupt")
            if accepted == event.event_id and digest != binding.get("event_digest"):
                raise ValueError("accepted event id reused with changed kind or payload")
            if record.status in ("completed", "failed", "cancelled"):
                kind = "duplicate" if accepted == event.event_id else "terminal"
                committed = None
                if kind == "duplicate" and binding.get("outcome_digest") is not None:
                    committed = WaitDeliveryCommit.model_validate(
                        _stored_model_data(self._outcomes.get(wait_id)))
                    self._validate_outcome(record, receipt, binding, committed)
                    if committed.content_digest() != binding["outcome_digest"]:
                        raise ValueError("committed delivery outcome digest mismatch")
                return WaitClaimOutcome(kind=kind, record=record.model_copy(deep=True),
                                        committed_outcome=committed)
            if record.status == "claimed":
                lease = self._leases.get(wait_id)
                now = self._clock()
                if accepted == event.event_id and (lease is None or lease > now):
                    return WaitClaimOutcome(kind="duplicate", record=record.model_copy(deep=True))
                if lease is not None and lease > now:
                    return WaitClaimOutcome(
                        kind="already_processing", record=record.model_copy(deep=True)
                    )
                # W3R.2: accepted-event identity is FROZEN. An expired lease permits
                # crash recovery ONLY for the same accepted event; a different event
                # (e.g. a timeout racing a slow accepted signal) is rejected and never
                # overwrites the acceptance.
                if accepted is not None and accepted != event.event_id:
                    return WaitClaimOutcome(kind="not_accepted", record=record.model_copy(deep=True))
                # lease expired, same accepted event: reclaim (crash recovery) — bounded below
            if (record.policy.max_resume_attempts is not None
                    and record.resume_attempts >= record.policy.max_resume_attempts):
                failed = WaitRecord.model_validate(
                    {
                        **_stored_model_data(record),
                        "status": "failed",
                        "version": record.version + 1,
                        "failure_kind": "attempts_exhausted",
                        "failure_detail": (
                            f"bounded recovery exhausted after {record.resume_attempts} "
                            f"of {record.policy.max_resume_attempts} attempts"
                        ),
                    }
                )
                result = WaitClaimOutcome(
                    kind="attempts_exhausted", record=failed.model_copy(deep=True)
                )
                self._records[wait_id] = failed
                self._leases.pop(wait_id, None)
                self._claims.pop(wait_id, None)
                return result
            claimed = WaitRecord.model_validate(
                {
                    **_stored_model_data(record),
                    "status": "claimed",
                    "version": record.version + 1,
                    "resume_attempts": record.resume_attempts + 1,
                }
            )
            claim = WaitClaim(
                wait_id=wait_id,
                wait_version=claimed.version,
                event_id=event.event_id,
                claimed_at=self._clock(),
                lease_expires_at=lease_until,
            )
            result = WaitClaimOutcome(
                kind="claimed",
                record=claimed.model_copy(deep=True),
                claim=claim.model_copy(deep=True),
            )
            # All candidate objects above are validated before the transaction commits any
            # map. Invalid lease/record/outcome construction therefore leaves every map at
            # the exact pre-call state.
            self._records[wait_id] = claimed
            self._accepted_events[wait_id] = event.event_id
            self._event_bindings[wait_id] = {
                "event_id": event.event_id, "event_kind": event.kind,
                "event_digest": digest, "outcome_digest": None,
            }
            self._leases[wait_id] = lease_until
            self._claims[wait_id] = claim.model_copy(deep=True)
            return result

    async def abort_registration(
        self,
        wait_id: str,
        *,
        expected_registration_id: str,
        expected_registration_attempt_id: str,
        expected_definition_digest: str,
        reason: str,
    ) -> WaitRegistrationAbortOutcome:
        """v0.11.6 (C2): atomically settle a possibly-committed, NEVER-EXPOSED
        registration. Validation precedes every mutation; refusals change nothing."""

        async with self._lock:
            record = self._records.get(wait_id)
            if record is None:
                return WaitRegistrationAbortOutcome(kind="absent")
            receipt = self._receipts.get(wait_id)
            if (
                receipt is None
                or receipt.registration_id != expected_registration_id
                or record.definition_digest != expected_definition_digest
            ):
                return WaitRegistrationAbortOutcome(
                    kind="refused_mismatch", record=record.model_copy(deep=True)
                )
            if record.registration_attempt_id != expected_registration_attempt_id:
                return WaitRegistrationAbortOutcome(
                    kind="not_creator", record=record.model_copy(deep=True)
                )
            if record.status in ("completed", "failed", "cancelled"):
                return WaitRegistrationAbortOutcome(
                    kind="already_terminal", record=record.model_copy(deep=True)
                )
            if record.status == "claimed":
                # live OR stalled claim: a claimant exists, so this is delivery territory —
                # compensation never preempts it (stalled claims stay operator-owned).
                return WaitRegistrationAbortOutcome(
                    kind="refused_active_claim", record=record.model_copy(deep=True)
                )
            participants = self._registration_attempts.get(
                wait_id, {record.registration_attempt_id}
            )
            if participants != {expected_registration_attempt_id}:
                return WaitRegistrationAbortOutcome(
                    kind="refused_reused", record=record.model_copy(deep=True)
                )
            cancelled = record.model_copy(
                update={
                    "status": "cancelled",
                    "version": record.version + 1,
                    "failure_kind": "cancelled",
                    "failure_detail": str(reason)[:500] if reason else None,
                }
            )
            self._records[wait_id] = cancelled
            self._leases.pop(wait_id, None)
            self._claims.pop(wait_id, None)
            return WaitRegistrationAbortOutcome(
                kind="cancelled", record=cancelled.model_copy(deep=True)
            )

    async def complete(self, wait_id: str, claim: WaitClaim, *, resolution_kind: str,
                       outcome: Optional[WaitDeliveryCommit] = None) -> WaitRecord:
        return await self._terminalize(wait_id, claim, status="completed",
                                      resolution_kind=resolution_kind, outcome=outcome)

    async def fail(
        self, wait_id: str, claim: WaitClaim, *, error: str, failure_kind: str = "resume_failed",
        outcome: Optional[WaitDeliveryCommit] = None,
    ) -> WaitRecord:
        return await self._terminalize(
            wait_id,
            claim,
            status="failed",
            resolution_kind=None,
            failure_kind=failure_kind,
            failure_detail=str(error)[:500] if error else None,
            outcome=outcome,
        )

    @staticmethod
    def _validate_outcome(record, receipt, binding, outcome):
        from ai_workflow_engine.result_binding import committed_compact

        if any((outcome.wait_id != record.wait_id,
                outcome.registration_id != receipt.registration_id,
                outcome.run_id != record.run_id,
                outcome.workflow_id != record.workflow_id,
                outcome.definition_digest != record.definition_digest,
                outcome.event_id != binding["event_id"],
                outcome.event_kind != binding["event_kind"],
                outcome.event_digest != binding["event_digest"],
                committed_compact(outcome.result).get("workflow_id") != record.workflow_id)):
            raise ValueError("committed delivery outcome identity mismatch")

    def _store_outcome(self, outcome: WaitDeliveryCommit) -> tuple[Any, str]:
        """Own a fully normalized/validated body before any terminal mutation.

        File storage specializes only this publication step under its existing
        transaction lock. The standalone reference retains defensive isolation.
        """
        digest = outcome.content_digest()
        return outcome.model_copy(deep=True), digest

    async def _terminalize(
        self,
        wait_id: str,
        claim: WaitClaim,
        *,
        status: str,
        resolution_kind: Optional[str],
        failure_kind: Optional[str] = None,
        failure_detail: Optional[str] = None,
        outcome: Optional[WaitDeliveryCommit] = None,
    ) -> WaitRecord:
        # F11: model_copy(update=...) skips pydantic validation — enforce the closed
        # vocabulary HERE so no adapter/subclass can persist an unloadable record.
        if failure_kind is not None and failure_kind not in FAILURE_KINDS:
            raise ValueError(
                f"failure_kind {failure_kind!r} is not in the closed vocabulary {FAILURE_KINDS}"
            )
        if failure_detail is not None:
            failure_detail = str(failure_detail)[:500]
        async with self._lock:
            record = self._records.get(wait_id)
            if record is None:
                raise KeyError(f"unknown wait id {wait_id!r}")
            stored_claim = self._claims.get(wait_id)
            if (
                record.status != "claimed"
                or stored_claim is None
                or stored_claim.event_id != claim.event_id
                or stored_claim.wait_version != claim.wait_version
                or stored_claim.wait_version != record.version
            ):
                raise ValueError(
                    f"stale claimant: claim token does not own wait {wait_id!r} (CAS "
                    "mismatch) — a terminalized or reclaimed wait is never overwritten"
                )
            committed = None
            if outcome is not None:
                committed = WaitDeliveryCommit.model_validate(_stored_model_data(outcome))
                self._validate_outcome(record, self._receipts[wait_id],
                                       self._event_bindings[wait_id], committed)
                stored_outcome, outcome_digest = self._store_outcome(committed)
            terminal = record.model_copy(
                update={
                    "status": status,
                    "version": record.version + 1,
                    "resolution_kind": resolution_kind,
                    "failure_kind": failure_kind,
                    "failure_detail": failure_detail,
                }
            )
            if committed is not None:
                self._outcomes[wait_id] = stored_outcome
                self._event_bindings[wait_id] = {
                    **self._event_bindings[wait_id], "outcome_digest": outcome_digest}
            self._records[wait_id] = terminal
            self._leases.pop(wait_id, None)
            self._claims.pop(wait_id, None)
            return terminal.model_copy(deep=True)

    async def due(self, now: Any) -> list:
        async with self._lock:
            return [
                record.model_copy(deep=True)
                for record in self._records.values()
                if record.status == "pending" and record.deadline_at <= now
            ]

    async def stalled(self, now: Any) -> list:
        """F9/R2: claimed waits whose lease expired — the ONLY records frozen acceptance
        makes unrecoverable by any other event. Products redeliver the accepted event
        (their outbox knows it) or cancel(); the engine still never self-fires."""

        async with self._lock:
            return [
                record.model_copy(deep=True)
                for wait_id, record in self._records.items()
                if record.status == "claimed"
                and (lease := self._leases.get(wait_id)) is not None
                and lease <= now
            ]

    async def cancel(self, wait_id: str, *, reason: str) -> WaitRecord:
        """F9/R2: product-driven terminal escape hatch. Legal ONLY for a pending wait or
        a claimed wait whose lease has expired — an ACTIVE claimant owns its wait, and a
        terminal wait is already settled (idempotent report)."""

        async with self._lock:
            record = self._records.get(wait_id)
            if record is None:
                raise KeyError(f"unknown wait id {wait_id!r}")
            if record.status in ("completed", "failed", "cancelled"):
                return record.model_copy(deep=True)  # idempotent terminal report
            if record.status == "claimed":
                lease = self._leases.get(wait_id)
                if lease is not None and lease > self._clock():
                    raise ValueError(
                        f"wait {wait_id!r} has an ACTIVE claimant (lease live) — cancel is "
                        "an escape hatch for stalled/pending waits, never a preemption"
                    )
            cancelled = record.model_copy(
                update={
                    "status": "cancelled",
                    "version": record.version + 1,
                    "failure_kind": "cancelled",
                    "failure_detail": str(reason)[:500] if reason else None,
                }
            )
            self._records[wait_id] = cancelled
            self._leases.pop(wait_id, None)
            self._claims.pop(wait_id, None)
            return cancelled.model_copy(deep=True)

    async def health(self) -> WaitHealth:
        async with self._lock:  # W2C.2: consistent read under the coordinator lock
            return self._health_locked()

    def _health_locked(self) -> WaitHealth:
        # v0.11.5 (H3): integrity-aware, REPRESENTATION-INDEPENDENT enumeration — every
        # stored entry (raw data OR typed object) is normalized to raw model data and
        # revalidated against the CURRENT WaitRecord contract, and its backing key must
        # equal the validated wait_id. A validator-bypassing model_copy or a mis-keyed
        # entry is corrupt identity: excluded from every status count, counted once as
        # integrity_errors. The dict itself is the backend; if it were unreadable this
        # method would raise, never report zeros.
        valid: Dict[str, WaitRecord] = {}
        integrity_errors = 0
        for wait_id, entry in self._records.items():
            # ``model_copy(update=...)`` can forge undeclared keys directly into a Pydantic
            # model's stored representation. ``model_dump()`` omits those keys, while
            # validating an existing nested model trusts it. Normalize the complete stored
            # tree before extra="forbid" and field validators see it.
            raw = _stored_model_data(entry)
            try:
                record = WaitRecord.model_validate(raw)
            except Exception:
                integrity_errors += 1
                continue
            if record.wait_id != wait_id:
                integrity_errors += 1
                continue
            valid[wait_id] = record
        pending = [r for r in valid.values() if r.status == "pending"]
        claimed = [r for r in valid.values() if r.status == "claimed"]
        failed = [r for r in valid.values() if r.status == "failed"]
        now = self._clock()
        overdue = [r for r in pending if r.deadline_at <= now]
        stalled = [
            wait_id
            for wait_id, record in valid.items()
            if record.status == "claimed"
            and (lease := self._leases.get(wait_id)) is not None
            and lease <= now
        ]
        oldest = min((r.deadline_at for r in pending), default=None)
        return WaitHealth(
            pending=len(pending),
            claimed=len(claimed),
            overdue=len(overdue),
            stalled=len(stalled),
            failed=len(failed),
            integrity_errors=integrity_errors,
            oldest_pending_deadline=oldest,
        )
