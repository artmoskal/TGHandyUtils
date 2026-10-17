"""Wait PUBLIC contract leaf (W1R.2b): the tiny DTO surface shared by the executor's run
result and the full wait subsystem. Deliberately minimal — the executor (simple tier) may
load THIS; the full ``waits`` module (policies, records, coordinator vocabulary) stays
excluded from no-wait consumers and re-exports these names."""

from __future__ import annotations

from typing import Any, Literal, Optional

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, field_validator

__all__ = ["WAIT_STATUSES", "WaitStatus", "WaitDeliveryOutcome", "WaitHandle", "AccountingUncertainty"]

# C5: closed processing lifecycle — no "expired"/"overdue" terminal states.
WAIT_STATUSES = ("pending", "claimed", "completed", "failed", "cancelled")
WaitStatus = Literal["pending", "claimed", "completed", "failed", "cancelled"]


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
    ]] = None
    retryable: bool = False
    accounting_uncertainty: Optional[AccountingUncertainty] = None
    run_result: Optional[Any] = None
    terminal_observation: Optional[Literal["recorded", "failed", "skipped"]] = None
    attempt: Optional[int] = None
