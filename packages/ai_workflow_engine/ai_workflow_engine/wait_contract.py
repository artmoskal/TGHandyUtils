"""Wait PUBLIC contract leaf (W1R.2b): the tiny DTO surface shared by the executor's run
result and the full wait subsystem. Deliberately minimal — the executor (simple tier) may
load THIS; the full ``waits`` module (policies, records, coordinator vocabulary) stays
excluded from no-wait consumers and re-exports these names."""

from __future__ import annotations

from typing import Any, Literal, Optional

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, field_validator, model_validator

__all__ = ["WAIT_STATUSES", "WaitStatus", "WaitDeliveryOutcome", "WaitHandle", "AccountingUncertainty", "TerminalUsageUncertainty", "TimeExhaustionAmendment"]

# C5: closed processing lifecycle — no "expired"/"overdue" terminal states.
WAIT_STATUSES = ("pending", "claimed", "completed", "failed", "cancelled")
WaitStatus = Literal["pending", "claimed", "completed", "failed", "cancelled"]


class TerminalUsageUncertainty(BaseModel):
    """An outcome-bound accounting gap, NOT a provider/tool invocation."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    source_outcome_digest: str = Field(pattern=r"^[0-9a-f]{64}$")
    worker_call_count: int = Field(strict=True, ge=0)
    recorded_event_count: int = Field(strict=True, ge=0)

    @property
    def uncertainty_id(self) -> str:
        return "terminal-usage-unknown-" + self.source_outcome_digest


class TimeExhaustionAmendment(BaseModel):
    """Explicit time-only command, never an accounting or caller-access grant."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    event_id: str = Field(min_length=1)
    source_wait_id: str = Field(min_length=1)
    source_event_id: str = Field(min_length=1)
    expected_timeout_s: float = Field(strict=True, gt=0, allow_inf_nan=False)
    new_total_timeout_s: float = Field(strict=True, gt=0, allow_inf_nan=False)
    reason: str = Field(min_length=1, max_length=500)

    @field_validator("event_id", "source_wait_id", "source_event_id", "reason")
    @classmethod
    def _nonblank(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("time amendment identities/reason must not be blank")
        return value

    @model_validator(mode="after")
    def _increases_total(self):
        if self.new_total_timeout_s <= self.expected_timeout_s:
            raise ValueError("explicit total active time must increase the previous total")
        if self.event_id == self.source_event_id:
            raise ValueError("a time amendment requires a new command event id")
        return self


class TimeExhaustionRecovery(BaseModel):
    """Private linked-registration authority. Only a verified live claim consumes it.

    Immutable value references use the existing native run namespace; no accepted
    machine or duplicate usage ledger is embedded in coordinator control state.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    amendment: TimeExhaustionAmendment
    source_registration_id: str = Field(min_length=1)
    source_wait_version: int = Field(strict=True, ge=1)
    source_event_digest: str = Field(pattern=r"^[0-9a-f]{64}$")
    source_outcome_digest: str = Field(pattern=r"^[0-9a-f]{64}$")
    progress_revision: int = Field(strict=True, ge=0)
    progress_digest: str = Field(pattern=r"^[0-9a-f]{64}$")
    terminal_usage_ref: str = Field(pattern=r"^[0-9a-f]{64}$")
    terminal_usage_unknown: bool = Field(strict=True)


class WaitHandle(BaseModel):
    """What a product receives for a REGISTERED wait — never the raw snapshot (C1).

    v0.11.6: the handle is the continuation CAPABILITY. ``registration_id`` is the
    adapter's receipt identity for the exact accepted registration incarnation — delivery
    requires the complete handle, and the coordinator refuses a registration id that does
    not match its stored receipt. Persist the whole handle; a bare deterministic wait id
    can no longer resume durable work."""

    model_config = ConfigDict(extra="forbid")

    wait_id: str
    run_id: str
    workflow_id: str
    suspended_node: str
    deadline_at: AwareDatetime
    registration_id: str
    status: WaitStatus = "pending"

    @field_validator("registration_id", "wait_id")
    @classmethod
    def _non_blank(cls, value: str) -> str:
        if not value.strip():
            raise ValueError(
                "wait handles require non-blank identity — a blank registration_id or "
                "wait_id cannot name an accepted registration"
            )
        return value


class AccountingUncertainty(BaseModel):
    """Exact loss description, not a budget grant or reconciliation.

    Passing this explicitly to delivery acknowledges ONLY these unknown events
    at this progress/claim revision. Persisted receipts are audit, never authority
    for a later delivery. Historical totals remain uncertain after acceptance.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    run_id: str = Field(min_length=1)
    wait_id: str = Field(min_length=1)
    registration_id: str = Field(min_length=1)
    event_id: str = Field(min_length=1)
    claim_version: int = Field(strict=True, ge=1)
    progress_revision: int = Field(strict=True, ge=0)
    progress_digest: str = Field(pattern=r"^[0-9a-f]{64}$")
    unknown_event_ids: tuple[str, ...] = Field(min_length=1)
    unknown_active_time: bool
    unknown_cost: bool
    historical_totals_uncertain: Literal[True] = True

    @field_validator("unknown_event_ids")
    @classmethod
    def _exact_event_set(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        if any(not item.strip() for item in value) or tuple(sorted(set(value))) != value:
            raise ValueError("unknown event identities must be nonblank, unique and sorted")
        return value


class WaitDeliveryOutcome(BaseModel):
    """Typed result of the public durable-wait delivery door.

    This DTO lives in the small wait contract leaf so API introspection never needs to
    import the durable runtime implementation. ``run_result`` is a WorkflowRunResult for
    executed deliveries and authentic committed duplicates. In-flight duplicates have no
    result. Kept as ``Any`` to preserve the leaf dependency direction.
    """

    model_config = ConfigDict(arbitrary_types_allowed=True, extra="forbid")

    kind: Literal[
        "executed",
        "duplicate",
        "already_processing",
        "not_accepted",
        "terminal",
        "rejected",
        "attempts_exhausted",
    ]
    wait_id: str
    resolution_kind: Optional[Literal["signal", "timeout"]] = None
    wait_status: str
    detail: str = ""
    refusal_reason: Optional[Literal[
        "definition_mismatch", "progress_unavailable", "accounting_unknown",
        "unsafe_recovery", "stale_claim",
        "outcome_unpersistable",
        "ineligible_recovery",
    ]] = None
    retryable: bool = False
    accounting_uncertainty: Optional[AccountingUncertainty] = None
    run_result: Optional[Any] = None
    terminal_observation: Optional[Literal["recorded", "failed", "skipped"]] = None
    attempt: Optional[int] = None
