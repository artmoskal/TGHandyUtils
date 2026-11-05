"""Planner-node artifacts for executable workflows.

These models are product-neutral. A planner capability may be an LLM, deterministic function, or
external adapter, but once it emits a ``PlanArtifact`` the engine owns validation, bounded
execution, status mutation, trace emission, and optional context injection for downstream nodes.
"""

from __future__ import annotations

from typing import Any, Literal, Optional

from ai_workflow_engine.execution_window import TaskExecutionRequest

from pydantic import BaseModel, ConfigDict, Field, model_validator


PlanTaskStatus = Literal["pending", "in_progress", "done", "partial", "failed", "skipped"]


class PlanTask(BaseModel):
    """One executable task inside a planner-produced plan."""

    task_id: str
    description: str
    capability: str
    payload: Any = None
    status: PlanTaskStatus = "pending"
    error: Optional[str] = None
    output_ref: Optional[str] = None
    # v0.10 truthful terminal evidence: stable artifact ids and byte-safe result metadata
    # ride the task for partial/done outcomes; raw bytes and whole outputs never do —
    # ``output_ref`` keeps pointing into the plan's task-output map.
    artifact_refs: list[str] = Field(default_factory=list)
    result_metadata: dict[str, Any] = Field(default_factory=dict)
    # v0.10: optional per-task execution request (timeout/reserve/source). Absent -> the task
    # inherits only capability + run + parent bounds; simple plans set nothing.
    execution: Optional["TaskExecutionRequest"] = None


class PlanArtifact(BaseModel):
    """Checkpoint-safe execution plan and current task statuses."""

    plan_version: int = 1
    goal: str
    tasks: list[PlanTask]
    revision: int = 0
    metadata: dict[str, Any] = Field(default_factory=dict)


class PlanProgressSummary(BaseModel):
    """G2: compact task-status counts of the plan ONE planner visit committed.

    Display/progress data only, never recovery authority (native acceptance owns reuse). It is
    derived in memory from the exact plan by :meth:`of`, which establishes
    ``total == len(plan.tasks)``; a restored summary relies on its authenticated row
    association, never on decoding the plan to recount. An empty plan has ``total == 0``; a
    visit that committed no valid plan carries an explicit ``None`` summary instead.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    plan_version: int
    revision: int
    total: int = Field(ge=0)
    pending: int = Field(ge=0)
    in_progress: int = Field(ge=0)
    done: int = Field(ge=0)
    partial: int = Field(ge=0)
    failed: int = Field(ge=0)
    skipped: int = Field(ge=0)

    @model_validator(mode="after")
    def _counts_add_up(self) -> "PlanProgressSummary":
        if self.total != (self.pending + self.in_progress + self.done + self.partial
                          + self.failed + self.skipped):
            raise ValueError("plan summary total must equal the sum of its six status counts")
        return self

    @classmethod
    def of(cls, plan: PlanArtifact) -> "PlanProgressSummary":
        counts = {status: 0 for status in ("pending", "in_progress", "done", "partial", "failed", "skipped")}
        for task in plan.tasks:
            counts[task.status] += 1
        return cls(plan_version=plan.plan_version, revision=plan.revision, total=len(plan.tasks), **counts)


def render_plan(plan: PlanArtifact) -> str:
    """Render a compact, stable plan summary for opt-in LLM context injection."""

    lines = [f"Goal: {plan.goal}", f"Revision: {plan.revision}"]
    for task in plan.tasks:
        line = f"- [{task.status}] {task.task_id}: {task.description} -> {task.capability}"
        if task.output_ref:
            line += f" (output: {task.output_ref})"
        if task.error:
            line += f" (error: {task.error})"
        lines.append(line)
    return "\n".join(lines)
