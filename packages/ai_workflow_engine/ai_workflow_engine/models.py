"""Shared workflow execution models.

These models are intentionally product-agnostic. Product-specific graphs keep their own state,
but use these goal/trace/artifact records so workflow execution is observable and debuggable.
"""

import math
import uuid
from datetime import datetime, timezone
from typing import Annotated, Any, Dict, List, Literal, Optional, Union

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StrictFloat,
    field_validator,
    model_validator,
)

from ai_workflow_engine.observation_contract import (
    ObservationDetailKind as _ObservationDetailKind,
)
from ai_workflow_engine.wait_contract import AccountingUncertainty, TerminalUsageUncertainty
from ai_workflow_engine.usage_contract import (
    NormalizedTokenUsage,
    NotionalPricingResult,
    ProviderInvocationId,
    UsageError,
    calculate_notional_amount,
)


CapabilityKind = Literal[
    "workflow",
    "llm",
    "tool",
    "deterministic",
    "media",
    "voice",
    "agent",
    "external",
    "human",
]
CapabilityStatus = Literal["accepted", "failed", "partial", "rejected"]
FailMode = Literal["fallback", "fail_closed", "fail_open", "ask_user"]
PrivacyLevel = Literal["public", "internal", "confidential", "secret"]
WorkflowResultStatus = Literal[
    "accepted",
    "completed",
    "failed",
    "unknown",
    "uncertain",
    "partial",
    "low_confidence",
    "insufficient_evidence",
    "requires_user_input",
    "external_tool_unavailable",
]
WorkflowTraceSeverity = Literal["debug", "info", "warning", "error"]
DetailCaptureState = Literal[
    "captured",
    "capture_mode_off",
    "detail_sink_unavailable",
    "projection_failed",
]
EvaluationAction = Literal[
    "accept",
    "repair",
    "retry_capability",
    "retrace_to",
    "replan",
    "fallback",
    "fail",
    "ask_user",
]
WorkflowStepAction = Literal["invoke", "finish", "fail", "ask_user"]
ClarificationStatus = Literal["answered", "pending", "provisional"]
AgentStepAction = Literal["tool", "finish", "fail"]


def _utc_timestamp() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


class WorkflowGoal(BaseModel):
    """Normalized user objective passed through workflow orchestration.

    A goal is not a product-specific config object. Product workflows may read the objective and
    constraints, but they still own their own typed state, prompts, validators, and side effects.
    """

    workflow_type: str
    objective: str
    constraints: Dict[str, Any] = Field(default_factory=dict)
    delivery_target: Optional[str] = None
    user_id: Optional[int] = None
    metadata: Dict[str, Any] = Field(default_factory=dict)
    goal_id: str = Field(default_factory=lambda: str(uuid.uuid4()))
    # Related-run id: OPTIONAL caller-supplied grouping key shared by SEPARATE runs that
    # belong to one case/audit/batch/investigation. The engine projects it automatically
    # into run context, every engine-written event's metadata, and bundle meta; it
    # survives snapshots with the goal. It never controls storage, deduplication,
    # scheduling, or execution — run_id remains the identity of one logical execution
    # (including its suspension/resume segments). Products copy it into their
    # ExternalWriteRequest.metadata from context.run_context.correlation_id.
    correlation_id: Optional[str] = None

    @field_validator("correlation_id")
    @classmethod
    def _non_blank_correlation(cls, value: Optional[str]) -> Optional[str]:
        from ai_workflow_engine.correlation import validate_optional_correlation

        return validate_optional_correlation(value)


class WorkflowInstrumentSpec(BaseModel):
    """Product-agnostic description of a callable workflow capability."""

    name: str
    kind: CapabilityKind
    description: str = ""


class WorkflowDecision(BaseModel):
    """Supervisor decision for which instrument should handle a goal."""

    instrument_name: str
    rationale: str = ""
    confidence: float = 1.0


class WorkflowSupervisorResult(BaseModel):
    """Result envelope returned by a supervisor-owned instrument run."""

    decision: WorkflowDecision
    result: Any


class WorkflowStepDecision(BaseModel):
    """One supervisor-loop decision over registered capabilities."""

    action: WorkflowStepAction
    capability_name: Optional[str] = None
    payload: Any = None
    rationale: str = ""
    confidence: float = 1.0


class WorkflowLoopResult(BaseModel):
    """Result of a bounded supervisor loop."""

    status: Literal["completed", "failed", "waiting"] = "completed"
    output: Any = None
    decisions: List[WorkflowStepDecision] = Field(default_factory=list)
    capability_results: List["CapabilityResult"] = Field(default_factory=list)
    error: Optional[str] = None


class WorkflowResult(BaseModel):
    """Product-neutral workflow output envelope with explicit uncertainty states."""

    status: WorkflowResultStatus = "completed"
    output: Any = None
    confidence: Optional[float] = None
    uncertainty_reason: Optional[str] = None
    evidence_refs: List["EvidenceRef"] = Field(default_factory=list)
    metadata: Dict[str, Any] = Field(default_factory=dict)


class WorkflowArtifact(BaseModel):
    """Product-agnostic side-effect artifact owned by a workflow run."""

    path: str
    kind: Literal["file", "media", "package", "reference", "other"] = "file"
    source: Optional[str] = None
    owner_node: Optional[str] = None
    cleanup_on_failure: bool = True
    metadata: Dict[str, Any] = Field(default_factory=dict)
    artifact_id: str = Field(default_factory=lambda: str(uuid.uuid4()))


class ClarificationOption(BaseModel):
    """One selectable human answer for a clarification request."""

    label: str
    value: str
    description: str = ""


class HumanClarificationRequest(BaseModel):
    """Product-neutral request to ask a human for workflow direction."""

    question: str
    clarification_id: str = Field(default_factory=lambda: str(uuid.uuid4()))
    options: List[ClarificationOption] = Field(default_factory=list)
    allow_free_text: bool = True
    default_value: Optional[str] = None
    continue_without_answer: bool = False
    timeout_s: Optional[float] = None
    metadata: Dict[str, Any] = Field(default_factory=dict)


class HumanClarificationResponse(BaseModel):
    """Answer or pause record for a human clarification request."""

    clarification_id: str
    status: ClarificationStatus
    value: Optional[str] = None
    answer_text: Optional[str] = None
    provisional: bool = False
    metadata: Dict[str, Any] = Field(default_factory=dict)


class AgentToolCall(BaseModel):
    """One tool/capability call requested by an agent controller."""

    tool_name: str
    payload: Dict[str, Any] = Field(default_factory=dict)
    rationale: str = ""


class AgentStepDecision(BaseModel):
    """One bounded agent episode decision."""

    action: AgentStepAction
    tool_name: Optional[str] = None
    payload: Dict[str, Any] = Field(default_factory=dict)
    output: Any = None
    rationale: str = ""


class AgentToolStep(BaseModel):
    """Recorded result of one tool call inside an agent episode."""

    call: AgentToolCall
    status: CapabilityStatus
    output: Any = None
    error: Optional[str] = None


class AgentRunRequest(BaseModel):
    """Request to run one bounded agent episode."""

    prompt: str
    allowed_tools: List[str] = Field(default_factory=list)
    max_steps: Optional[int] = None
    max_tool_calls: Optional[int] = None
    output_schema_name: Optional[str] = None
    subscription_mode: bool = False
    metadata: Dict[str, Any] = Field(default_factory=dict)


class AgentRunResult(BaseModel):
    """Structured output of one bounded agent episode."""

    status: Literal["completed", "failed", "truncated"] = "completed"
    steps: List[AgentToolStep] = Field(default_factory=list)
    output: Any = None
    subscription_call: bool = False
    estimated_metered_usd: Optional[float] = None
    notional_cost_usd: Optional[float] = None
    metadata: Dict[str, Any] = Field(default_factory=dict)


class WorkflowTraceEvent(BaseModel):
    node: str
    timestamp: str = Field(default_factory=_utc_timestamp)
    sequence: Optional[int] = None
    attempt: int = 1
    decision: Optional[str] = None
    # QRF.5: TYPED terminal lifecycle of the node execution this event records — the viewer
    # reads THIS, never a stringly decision encoding; None on non-terminal events.
    node_status: Optional[
        Literal["accepted", "completed", "partial", "failed", "rejected", "requires_user_input"]
    ] = None
    error: Optional[str] = None
    artifacts: List[str] = Field(default_factory=list)
    elapsed_ms: Optional[int] = None
    invocation_id: Optional[ProviderInvocationId] = None
    detail_capture: Optional[DetailCaptureState] = None
    metadata: Dict[str, Any] = Field(default_factory=dict)
    event_id: str = Field(default_factory=lambda: str(uuid.uuid4()))
    detail_refs: List[str] = Field(default_factory=list)
    phase: Optional[str] = None
    severity: WorkflowTraceSeverity = "info"
    run_id: Optional[str] = None


class ObservationJsonBody(BaseModel):
    """One logical structured observation body before persistence chooses its layout."""

    model_config = ConfigDict(extra="forbid")

    kind: Literal["json"] = "json"
    value: Any

    @model_validator(mode="after")
    def _canonical_json(self) -> "ObservationJsonBody":
        from ai_workflow_engine.observation_values import canonical_json_bytes

        if _contains_raw_bytes(self.value):
            raise ValueError("ObservationJsonBody value must not contain raw bytes")
        canonical_json_bytes(self.value)
        return self


class ObservationTextBody(BaseModel):
    """One logical exact UTF-8 text observation body."""

    model_config = ConfigDict(extra="forbid")

    kind: Literal["text"] = "text"
    value: str


ObservationBody = Annotated[
    Union[ObservationJsonBody, ObservationTextBody],
    Field(discriminator="kind"),
]


class ObservationDetail(BaseModel):
    """Logical observation detail with exactly one source body."""

    model_config = ConfigDict(extra="forbid")

    detail_id: str = Field(default_factory=lambda: str(uuid.uuid4()))
    event_id: str
    run_id: Optional[str] = None
    sequence: Optional[int] = None
    invocation_id: Optional[ProviderInvocationId] = None
    kind: _ObservationDetailKind
    content_type: str = "text/plain"
    body: ObservationBody
    artifact_id: Optional[str] = None
    digest: str
    # engine-written enrichment (e.g. related-run id) — same rule as trace/usage events
    metadata: Dict[str, Any] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _validate_body_digest(self) -> "ObservationDetail":
        from ai_workflow_engine.observation_values import body_sha256

        actual = body_sha256(self.body)
        if self.digest != actual:
            raise ValueError(
                "ObservationDetail digest must equal canonical body SHA-256: "
                f"expected {actual!r}, got {self.digest!r}"
            )
        return self


class WorkflowUsageEvent(BaseModel):
    """One metered paid-provider call inside a workflow run."""

    provider: str = "openai"
    operation: Literal["chat", "image", "tool"] = "chat"
    cost_class: Literal["metered", "subscription_notional"] = "metered"
    node: str
    run_id: Optional[str] = None
    sequence: Optional[int] = None
    invocation_id: Optional[ProviderInvocationId] = None
    model: str = ""
    attempt: int = 1
    input_tokens: int = 0
    output_tokens: int = 0
    total_tokens: int = 0
    input_token_details: Dict[str, Any] = Field(default_factory=dict)
    output_token_details: Dict[str, Any] = Field(default_factory=dict)
    normalized_usage: Optional["NormalizedTokenUsage"] = None
    usage_error: Optional["UsageError"] = None
    usage_diagnostic: Optional[str] = Field(default=None, max_length=500)
    provider_reported_notional_usd: Optional[StrictFloat] = Field(
        default=None, ge=0, allow_inf_nan=False
    )
    notional_pricing: Optional["NotionalPricingResult"] = None
    estimated_usd: Optional[float] = None
    notional_usd: Optional[float] = None
    request_id: Optional[str] = None
    elapsed_ms: Optional[int] = None
    success: bool = True
    error: Optional[str] = None
    metadata: Dict[str, Any] = Field(default_factory=dict)
    event_id: str = Field(default_factory=lambda: str(uuid.uuid4()))

    @model_validator(mode="after")
    def _normalized_counters_match_scalar_projection(self) -> "WorkflowUsageEvent":
        if self.cost_class == "subscription_notional" and self.estimated_usd is not None:
            raise ValueError(
                "subscription_notional usage cannot carry metered estimated_usd"
            )
        if self.cost_class == "metered" and (
            self.notional_usd is not None
            or self.provider_reported_notional_usd is not None
            or self.notional_pricing is not None
        ):
            raise ValueError(
                "metered usage cannot carry subscription notional pricing"
            )
        pricing = self.notional_pricing
        if self.cost_class == "subscription_notional":
            if pricing is None:
                if self.notional_usd is not None:
                    raise ValueError(
                        "subscription notional_usd requires typed notional_pricing provenance"
                    )
            else:
                if pricing.amount_usd is None:
                    if self.notional_usd is not None:
                        raise ValueError(
                            "unknown subscription pricing cannot carry notional_usd"
                        )
                elif (
                    self.notional_usd is None
                    or not math.isclose(
                        self.notional_usd,
                        pricing.amount_usd,
                        rel_tol=1e-12,
                        abs_tol=1e-15,
                    )
                ):
                    raise ValueError(
                        "subscription notional_usd must match notional_pricing amount"
                    )
                if pricing.source == "provider_reported":
                    if (
                        self.provider_reported_notional_usd is None
                        or pricing.amount_usd is None
                        or not math.isclose(
                            self.provider_reported_notional_usd,
                            pricing.amount_usd,
                            rel_tol=1e-12,
                            abs_tol=1e-15,
                        )
                    ):
                        raise ValueError(
                            "provider-reported pricing must match the provider-reported amount"
                        )
                elif self.provider_reported_notional_usd is not None:
                    raise ValueError(
                        "provider-reported amount requires provider-reported pricing"
                    )
                if pricing.rate is not None:
                    if self.normalized_usage is None:
                        raise ValueError(
                            "configured pricing requires normalized token usage"
                        )
                    if (
                        pricing.rate.provider != self.provider
                        or not self.model.startswith(pricing.rate.model_prefix)
                    ):
                        raise ValueError(
                            "configured pricing rate must match the event provider and model"
                        )
                    expected = calculate_notional_amount(
                        self.normalized_usage,
                        pricing.rate,
                    )
                    if (
                        pricing.amount_usd is None
                        or not math.isclose(
                            pricing.amount_usd,
                            expected,
                            rel_tol=1e-12,
                            abs_tol=1e-15,
                        )
                    ):
                        raise ValueError(
                            "configured pricing amount must match its token/rate basis"
                        )
        usage = self.normalized_usage
        if usage is None:
            return self
        if self.usage_error is not None:
            raise ValueError("valid normalized_usage cannot carry usage_error")
        expected_total = usage.raw_input_tokens + usage.raw_output_tokens
        if (
            self.input_tokens != usage.raw_input_tokens
            or self.output_tokens != usage.raw_output_tokens
            or self.total_tokens != expected_total
        ):
            raise ValueError(
                "usage event scalar token totals must match normalized_usage"
            )
        return self


def _contains_raw_bytes(value: Any) -> bool:
    if isinstance(value, (bytes, bytearray, memoryview)):
        return True
    if isinstance(value, dict):
        return any(_contains_raw_bytes(item) for item in value.values())
    if isinstance(value, (list, tuple, set)):
        return any(_contains_raw_bytes(item) for item in value)
    return False


class WorkflowUsageSummary(BaseModel):
    """Aggregated usage/cost view for one workflow run."""

    events: List[WorkflowUsageEvent] = Field(default_factory=list)
    # Neutral facts must not inflate actual chat/image/tool event counters.
    terminal_uncertainties: List[TerminalUsageUncertainty] = Field(default_factory=list)
    # Audit only: a subsequent delivery must obtain fresh explicit consent.
    accounting_acknowledgements: List[AccountingUncertainty] = Field(default_factory=list)
    # Pre-call worker-op counter (chat/agent/external under a max_worker_calls cap). Lives on
    # the SERIALIZED summary — not on the transient usage context — so suspend/resume keeps the
    # cumulative-budget promise instead of silently regranting the whole allowance.
    worker_call_count: int = 0

    def add_event(self, event: WorkflowUsageEvent) -> None:
        self.events.append(event)

    @property
    def text_call_count(self) -> int:
        return sum(1 for event in self.events if event.operation == "chat")

    @property
    def image_call_count(self) -> int:
        return sum(1 for event in self.events if event.operation == "image")

    @property
    def tool_call_count(self) -> int:
        return sum(1 for event in self.events if event.operation == "tool")

    @property
    def tool_character_count(self) -> int:
        total = 0
        for event in self.events:
            if event.operation != "tool":
                continue
            details = event.input_token_details or {}
            metadata = event.metadata or {}
            total += int(details.get("characters", 0) or metadata.get("character_count", 0) or 0)
        return total

    @property
    def input_tokens(self) -> int:
        return sum(event.input_tokens for event in self.events)

    @property
    def output_tokens(self) -> int:
        return sum(event.output_tokens for event in self.events)

    @property
    def total_tokens(self) -> int:
        return sum(event.total_tokens for event in self.events)

    @property
    def cached_input_tokens(self) -> int:
        total = 0
        for event in self.events:
            details = event.input_token_details or {}
            typed_cached = int(details.get("text_cached_tokens", 0) or details.get("cached_text_tokens", 0) or 0)
            typed_cached += int(details.get("image_cached_tokens", 0) or details.get("cached_image_tokens", 0) or 0)
            generic_cached = int(details.get("cache_read", 0) or details.get("cached_tokens", 0) or 0)
            total += typed_cached if typed_cached else generic_cached
        return total

    @property
    def metered_usd(self) -> Optional[float]:
        costs = [
            event.estimated_usd
            for event in self.events
            if event.cost_class == "metered" and event.estimated_usd is not None
        ]
        return round(sum(costs), 6) if costs else None

    @property
    def notional_usd(self) -> Optional[float]:
        costs = [event.notional_usd for event in self.events if event.notional_usd is not None]
        return round(sum(costs), 6) if costs else None

    @property
    def estimated_usd(self) -> Optional[float]:
        return self.metered_usd


class WorkflowRunContext(BaseModel):
    workflow_id: str
    workflow_type: str
    goal_id: Optional[str] = None
    delivery_target: Optional[str] = None
    user_id: Optional[int] = None
    metadata: Dict[str, Any] = Field(default_factory=dict)
    correlation_id: Optional[str] = None  # related-run id, mirrors goal.correlation_id

    @field_validator("correlation_id")
    @classmethod
    def _non_blank_correlation(cls, value: Optional[str]) -> Optional[str]:
        from ai_workflow_engine.correlation import validate_optional_correlation

        return validate_optional_correlation(value)


class WorkflowInput(BaseModel):
    """Product-neutral input envelope for compiling or starting a workflow."""

    goal: WorkflowGoal
    payload: Dict[str, Any] = Field(default_factory=dict)
    evidence: List["EvidenceRef"] = Field(default_factory=list)


class WorkflowTrigger(BaseModel):
    """How a workflow was started without naming a product transport."""

    kind: Literal["command", "auto", "schedule", "api", "human", "system"] = "api"
    source: str = ""
    metadata: Dict[str, Any] = Field(default_factory=dict)


class EvidenceRef(BaseModel):
    """Reference to evidence/artifacts without storing raw bytes in workflow state."""

    ref_id: str = Field(default_factory=lambda: str(uuid.uuid4()))
    role: str
    uri: str
    media_type: Optional[str] = None
    summary: Optional[str] = None
    metadata: Dict[str, Any] = Field(default_factory=dict)


class ExternalWriteRequest(BaseModel):
    """Structured handoff to a product-owned external/domain system."""

    target: str
    operation: str = "upsert"
    idempotency_key: str
    payload: Dict[str, Any] = Field(default_factory=dict)
    evidence_refs: List[EvidenceRef] = Field(default_factory=list)
    privacy_level: PrivacyLevel = "internal"
    metadata: Dict[str, Any] = Field(default_factory=dict)


class ExternalWriteResult(BaseModel):
    """Result of an external/domain write without storing domain state in the engine."""

    status: Literal["created", "updated", "duplicate", "rejected"] = "created"
    target: str
    operation: str = "upsert"
    idempotency_key: str
    external_id: Optional[str] = None
    metadata: Dict[str, Any] = Field(default_factory=dict)


class SchedulingPolicy(BaseModel):
    """Generic run scheduling behavior for live or queued workflows."""

    mode: Literal[
        "run_immediately",
        "fan_out_gather",
        "queue",
        "replay_process_all",
        "run_latest",
        "live_latest_only",
        "drop_stale",
        "drop_not_queue",
        "single_flight_cancel",
        "coalesce",
    ] = "run_immediately"
    max_queue_size: int = 1
    stale_after_s: Optional[float] = None
    priority: int = 0
    backend_key: Optional[str] = None
    max_backend_concurrency: Optional[int] = None


class RuntimeLimits(BaseModel):
    """Per-run limits that bound loops, tool calls, and paid work.

    The ONE budget source (v0.9 clean contract): ceilings configured here enforce
    unconditionally. ``0`` is an honest hard-zero cap; "no cap" = leave the field None.
    Unknown keys are rejected — a typo'd ceiling must never silently mean "unlimited".
    """

    model_config = ConfigDict(extra="forbid")

    max_steps: int = 32
    max_retries: int = 1
    max_retrace: int = 1
    # Structural concurrency policy must be honest: zero/negative is a config error, never
    # silently rewritten to a default (R2 — same rule as max_authored_fanout_items).
    max_parallel_children: int = Field(default=4, ge=1)
    timeout_s: Optional[float] = None
    max_text_calls: Optional[int] = None
    max_image_calls: Optional[int] = None
    max_estimated_usd: Optional[float] = None
    max_worker_calls: Optional[int] = None
    max_input_tokens_per_call: Optional[int] = None
    max_output_tokens_per_call: Optional[int] = None
    max_images_per_call: Optional[int] = None
    max_estimated_usd_per_call: Optional[float] = None
    # Structural ceiling on the item count an AI-AUTHORED fanout may declare (settled decision 5:
    # configurable, default 100, engine absolute maximum 1000). Hand-written fanout is unaffected.
    max_authored_fanout_items: int = Field(default=100, ge=1, le=1000)


class SafetyPolicy(BaseModel):
    """Shared safety controls for capability execution."""

    fail_mode: FailMode = "fallback"
    require_registered_capabilities: bool = True
    require_trace: bool = True
    allowed_side_effects: List[str] = Field(default_factory=list)


class SessionState(BaseModel):
    """In-memory workflow session state with an explicit future checkpoint seam."""

    session_id: str = Field(default_factory=lambda: str(uuid.uuid4()))
    status: Literal["running", "waiting", "completed", "failed"] = "running"
    step_index: int = 0
    data: Dict[str, Any] = Field(default_factory=dict)


class WorkflowCheckpoint(BaseModel):
    """Durable snapshot of engine-owned session progress."""

    checkpoint_id: str = Field(default_factory=lambda: str(uuid.uuid4()))
    workflow_id: str
    workflow_type: str
    session_id: str
    step_index: int = 0
    status: Literal["running", "waiting", "completed", "failed"] = "running"
    data: Dict[str, Any] = Field(default_factory=dict)
    metadata: Dict[str, Any] = Field(default_factory=dict)


class WorkflowProfile(BaseModel):
    """Reusable profile/configuration compiled before a workflow runs."""

    profile_id: str = "default"
    workflow_type: str
    constraints: Dict[str, Any] = Field(default_factory=dict)
    requested_capabilities: List[str] = Field(default_factory=list)
    fail_mode: FailMode = "fallback"
    scheduling: SchedulingPolicy = Field(default_factory=SchedulingPolicy)
    limits: RuntimeLimits = Field(default_factory=RuntimeLimits)
    safety: SafetyPolicy = Field(default_factory=SafetyPolicy)


class RuntimePlan(BaseModel):
    """Inspectable product-neutral plan produced from a profile and trigger."""

    workflow_type: str
    profile_id: str = "default"
    constraints: Dict[str, Any] = Field(default_factory=dict)
    capability_names: List[str] = Field(default_factory=list)
    fail_mode: FailMode = "fallback"
    scheduling: SchedulingPolicy = Field(default_factory=SchedulingPolicy)
    limits: RuntimeLimits = Field(default_factory=RuntimeLimits)
    safety: SafetyPolicy = Field(default_factory=SafetyPolicy)
    warnings: List[str] = Field(default_factory=list)


class ModelProfile(BaseModel):
    """Provider/model selection for a capability or node."""

    name: str
    provider: str = "openai"
    model: str
    temperature: float = 0.0
    timeout_s: Optional[float] = None
    max_retries: int = 1
    metadata: Dict[str, Any] = Field(default_factory=dict)


class CapabilitySpec(BaseModel):
    """Typed, traceable runtime capability available to a supervisor.

    Unknown fields are rejected (R3): a typo'd firewall marker (``is_planer=``) must fail
    loudly at registration, never silently vanish into an unmarked capability.
    """

    model_config = ConfigDict(arbitrary_types_allowed=True, extra="forbid")

    name: str
    kind: CapabilityKind
    description: str = ""
    input_model: Optional[type[BaseModel]] = Field(default=None, exclude=True)
    output_model: Optional[type[BaseModel]] = Field(default=None, exclude=True)
    input_schema_name: Optional[str] = None
    output_schema_name: Optional[str] = None
    side_effects: List[str] = Field(default_factory=list)
    metered: bool = False
    timeout_s: Optional[float] = None
    max_attempts: int = 1
    # Only used when an explicit claimed recovery encounters an invocation whose
    # completion was lost. This NEVER schedules a retry. "idempotent" promises
    # the handler honors context.metadata['work_idempotency'] across attempts.
    recovery: Literal["never", "safe_retry", "idempotent"] = "never"
    # Canonical recursion-firewall markers (v0.9): AI-writers may never be wired INSIDE an
    # authored flow, and planner-bound plan tasks are legal only within bounded depth. Typed
    # fields — not metadata, not handler attributes (R3 unified both halves of the firewall).
    is_flow_author: bool = False
    is_planner: bool = False
    # v0.10 interruptibility honesty: how the engine may enforce a hard execution window.
    #   process     — owns a killable subprocess tree; a hard stop is real (kill/reap).
    #   cooperative — an async handler cancelled at the hard boundary; must acknowledge it.
    #   none        — uninterruptible inline work; any finite window (task/spec/run/parent) is
    #                 rejected before the handler runs (the engine will not claim a hard stop
    #                 it cannot perform). None here = inferred at invoke from kind/awaitable.
    timeout_enforcement: Optional["TimeoutEnforcement"] = None
    metadata: Dict[str, Any] = Field(default_factory=dict)

    def model_post_init(self, __context: Any) -> None:
        if self.input_model and not self.input_schema_name:
            self.input_schema_name = self.input_model.__name__
        if self.output_model and not self.output_schema_name:
            self.output_schema_name = self.output_model.__name__

    def resolved_timeout_enforcement(self, *, is_async: bool) -> "TimeoutEnforcement":
        """The effective enforcement mode for THIS invocation: an EXPLICIT declaration wins;
        otherwise an async handler is cooperatively cancellable and a synchronous handler is
        uninterruptible (``none``). NOTE: ``kind == "external"`` does NOT imply process-backed —
        a database/write adapter is external but owns no killable subprocess; only a capability
        whose spec DECLARES ``timeout_enforcement="process"`` is process-backed
        (``ExternalProcessCapability.spec`` and ``CliAgentCapability.spec`` both do — register
        them WITH their published spec, e.g. ``register_capability(name, cap, spec=cap.spec)``)."""

        if self.timeout_enforcement is not None:
            return self.timeout_enforcement
        return "cooperative" if is_async else "none"


from ai_workflow_engine.execution_window import ExecutionWindowDecision, TaskExecutionRequest, TimeoutEnforcement


class CapabilityContext(BaseModel):
    """Context passed into a capability invocation."""

    model_config = ConfigDict(arbitrary_types_allowed=True)

    goal: WorkflowGoal
    run_context: WorkflowRunContext
    plan: Optional[RuntimePlan] = None
    usage_summary: WorkflowUsageSummary = Field(default_factory=WorkflowUsageSummary)
    limits: RuntimeLimits = Field(default_factory=RuntimeLimits)
    # Per-node declarative model binding, resolved by the executor for this invocation.
    model_profile: Optional[ModelProfile] = None
    metadata: Dict[str, Any] = Field(default_factory=dict)
    # v0.10: set for exactly the retraced invocation of a capability; None otherwise.
    retrace_provenance: Optional["RetraceProvenance"] = None
    # v0.10: the engine's resolved time-limit decision for this invocation (None = unbounded).
    execution_window: Optional["ExecutionWindowDecision"] = None
    # v0.10 INPUT: a per-invocation task execution request (timeout/reserve/source) the planner
    # attaches for a planned task; the runtime feeds it to the window resolver as request=.
    execution_request: Optional["TaskExecutionRequest"] = None


class CapabilityResult(BaseModel):
    """Result envelope for one capability invocation."""

    status: CapabilityStatus = "accepted"
    output: Any = None
    error: Optional[str] = None
    artifacts: List[WorkflowArtifact] = Field(default_factory=list)
    metadata: Dict[str, Any] = Field(default_factory=dict)


class CriticismEnvelope(BaseModel):
    """Evaluator criticism used for repair/retry/retrace prompts."""

    observed: str
    expected: str
    severity: Literal["low", "medium", "high", "blocking"] = "medium"
    target_capability: Optional[str] = None
    user_visible_effect: str = ""


class RetraceProvenance(BaseModel):
    """Typed retrace control state delivered to the retraced capability for ONE invocation.

    v0.10: the target learns it is being retraced as machine data — round, the evaluator
    node, the rejected source node, and the retrace target — instead of inferring control
    state from criticism prose. Retry/repair/replan do not produce this; only an actual
    retrace round does. The criticism rides as feedback, never as a control encoding.
    """

    model_config = ConfigDict(extra="forbid")

    round: int = Field(ge=1)
    evaluator_node: str
    source_node: str
    target_node: str
    criticism: Optional[CriticismEnvelope] = None


class EvaluationDecision(BaseModel):
    """Generic evaluator decision that controls retry/retrace/fallback."""

    action: EvaluationAction
    rationale: str = ""
    target_capability: Optional[str] = None
    retrace_to: Optional[str] = None
    criticism: Optional[CriticismEnvelope] = None
    user_visible_effect: str = ""
    confidence: float = 1.0


class RetryPolicy(BaseModel):
    max_attempts: int = 1
    retry_on_status: List[CapabilityStatus] = Field(default_factory=lambda: ["failed"])


class RetracePolicy(BaseModel):
    max_retrace: int = 1
    allowed_targets: List[str] = Field(default_factory=list)


WorkflowInput.model_rebuild()
WorkflowLoopResult.model_rebuild()
WorkflowResult.model_rebuild()
