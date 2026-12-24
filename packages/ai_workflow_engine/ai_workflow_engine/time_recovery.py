"""Time-exhausted admission at the existing wait/journal ports, not an executor.

The private store is the caller-access boundary. This module verifies saved
run bindings and prepares one linked registration; normal claimed delivery is
the only code which can execute it.
"""

from __future__ import annotations

from datetime import timedelta

from ai_workflow_engine.engine.checkpoints import CompiledProgressJournal, NativeProgressError
from ai_workflow_engine.models import WorkflowGoal, WorkflowUsageSummary
from ai_workflow_engine.wait_contract import AccountingUncertainty, TerminalUsageUncertainty, TimeExhaustionAmendment, TimeExhaustionRecovery, WaitDeliveryOutcome, WaitHandle
from ai_workflow_engine.waits import WAIT_RECORD_SCHEMA_VERSION, WaitEvent, WaitRecord, WaitReceipt, _stored_model_data, time_recovery_wait_id, _require_recovery_policy_support


async def _existing_recovery_target(coordinator, source, command):
    """Compact lookup shared by execution admission and policy-only amendment.

    Execution's original request binding remains before this lookup.
    """
    source = WaitRecord.model_validate(_stored_model_data(source))
    receipt = await coordinator.load_receipt(source.wait_id)
    if receipt is None or source.status != "failed" or source.failure_kind != "resume_failed":
        raise NativeProgressError("only proven terminal time exhaustion is recoverable", reason="ineligible_recovery")
    receipt = WaitReceipt.model_validate(_stored_model_data(receipt))
    if (receipt.wait_id != source.wait_id or receipt.accepted_deadline != source.deadline_at
            or receipt.wait_version > source.version):
        raise NativeProgressError("recovery source receipt binding changed", reason="ineligible_recovery")
    target_id = time_recovery_wait_id(source.wait_id, receipt.registration_id, source.version)
    child = await coordinator.get(target_id)
    if child is not None:
        child = WaitRecord.model_validate(_stored_model_data(child))
        link = child.time_recovery
        if (link is None or link.amendment != command
                or link.source_registration_id != receipt.registration_id
                or link.source_wait_version != source.version
                or child.wait_id != target_id or child.run_id != source.run_id
                or child.workflow_id != source.workflow_id or child.definition_digest != source.definition_digest):
            raise NativeProgressError("source already has a different recovery command or lineage", reason="ineligible_recovery")
    return receipt, target_id, child


async def _policy_target_handle(coordinator, workflow_id, command, checkpoint_store=None):
    source = await coordinator.get(command.source_wait_id)
    if source is None:
        raise NativeProgressError("unknown terminal source wait", reason="ineligible_recovery")
    source = WaitRecord.model_validate(_stored_model_data(source))
    if source.workflow_id != workflow_id:
        raise NativeProgressError("recovery policy target workflow differs", reason="ineligible_recovery")
    _source_receipt, _target_id, child = await _existing_recovery_target(coordinator, source, command)
    if child is None:
        raise NativeProgressError("recovery policy target child does not exist", reason="ineligible_recovery")
    if child.status == "cancelled" and checkpoint_store is not None:  # G1/A2b: same authenticated mapping
        from types import SimpleNamespace

        from ai_workflow_engine.engine.adoption import adopted_successor

        adopted = await adopted_successor(SimpleNamespace(checkpoint_store=checkpoint_store,
                                                          wait_coordinator=coordinator), child, command)
        if adopted is not None:
            return adopted
    receipt = WaitReceipt.model_validate(_stored_model_data(await coordinator.load_receipt(child.wait_id)))
    if (receipt.wait_id != child.wait_id or receipt.accepted_deadline != child.deadline_at
            or receipt.wait_version > child.version):
        raise NativeProgressError("recovery child receipt binding changed", reason="ineligible_recovery")
    return WaitHandle(wait_id=child.wait_id, run_id=child.run_id, workflow_id=child.workflow_id,
                      suspended_node=child.suspended_node, deadline_at=child.deadline_at,
                      registration_id=receipt.registration_id, status=child.status)


def _request_binding(journal, definition, source, payload, goal):
    from ai_workflow_engine.byte_safety import assert_byte_safe

    assert_byte_safe(payload, mode="persist", path="time_recovery.original_payload")
    from ai_workflow_engine.run_values import admit_value, canonical_value_digest

    saved = journal._manifest(source.run_id)
    # The run-input identity is the ``__input__`` reference digest: the value port's canonical,
    # ORDER-PRESERVING encoding of the admitted request (as registration recovery computes it),
    # never a key-sorted re-encoding.
    input_digest, _size = canonical_value_digest(admit_value(payload, node="__input__", slot="input"))
    expected = {
        "definition_digest": definition.definition_digest(),
        "input_digest": input_digest,
        "goal_id": goal.goal_id,
        "goal_digest": journal._digest(goal.model_dump(mode="json")),
    }
    if (saved is None or source.workflow_id != definition.workflow_id
            or source.definition_digest != expected["definition_digest"]
            or any(saved.data.get(key) != value for key, value in expected.items())):
        raise NativeProgressError("original run/input/goal/definition/execution binding differs", reason="ineligible_recovery")
    return saved


def _time_failure(result: dict, run_id: str) -> bool:
    if result.get("status") != "failed":
        return False
    for event in result.get("trace", []):
        if event.get("run_id") not in {None, run_id}:
            continue
        metadata = event.get("metadata") or {}
        if (event.get("phase") == "run:failsafe"
                and (metadata.get("graph_failsafe") or {}).get("containment_failed") is False):
            return True
        if metadata.get("timeout_reason") == "execution_window_exceeded":
            from ai_workflow_engine.execution_window import ExecutionWindowDecision

            window = ExecutionWindowDecision.model_validate(metadata.get("execution_window"))
            if window.run_remaining_s == 0 and window.hard_timeout_s == 0 and "run_limit" in window.limiting_sources:
                return True
    return False


def merged_usage(journal, saved, link, native_usage=None):
    """Stable-ID union; a conflicting recorded event is never silently preferred."""
    terminal = WorkflowUsageSummary.model_validate(journal._get(saved.workflow_id, link.terminal_usage_ref))
    if native_usage is None:
        packed = saved.data["machine"]["usage"]
        native_usage = {**{key: value for key, value in packed.items() if key != "event_refs"},
                        "events": [journal._get(saved.workflow_id, digest) for digest in packed["event_refs"]]}
    native = WorkflowUsageSummary.model_validate(native_usage)
    events = {}
    for item in [*native.events, *terminal.events]:
        previous = events.get(item.event_id)
        if previous is not None and previous.model_dump(mode="json") != item.model_dump(mode="json"):
            raise NativeProgressError("same usage event id has conflicting recorded content", reason="accounting_unknown")
        events[item.event_id] = item
    acknowledgements = list(native.accounting_acknowledgements)
    for receipt in terminal.accounting_acknowledgements:
        if receipt not in acknowledgements:
            acknowledgements.append(receipt)
    facts = {}
    candidates = [*native.terminal_uncertainties, *terminal.terminal_uncertainties]
    if link.terminal_usage_unknown:
        candidates.append(TerminalUsageUncertainty(
            source_outcome_digest=link.source_outcome_digest,
            worker_call_count=terminal.worker_call_count, recorded_event_count=len(terminal.events),
        ))
    for fact in candidates:
        previous = facts.get(fact.uncertainty_id)
        if previous is not None and previous != fact:
            raise NativeProgressError("terminal uncertainty binding differs", reason="accounting_unknown")
        facts[fact.uncertainty_id] = fact
    return WorkflowUsageSummary(
        events=list(events.values()), worker_call_count=max(native.worker_call_count, terminal.worker_call_count),
        accounting_acknowledgements=acknowledgements, terminal_uncertainties=list(facts.values()),
    )


def amended_limits(link, current):
    """Only the explicitly bound TIME total changes; all other ceilings survive."""
    link = TimeExhaustionRecovery.model_validate(_stored_model_data(link))
    return current.model_copy(update={"timeout_s": link.amendment.new_total_timeout_s})


def validate_recovery_source(saved, delivery, link):
    """Authenticate the same compact parent/child edge before any body loads."""
    owner = saved.data.get("delivery") or {}
    fresh_edge = owner.get("wait_id") == link.amendment.source_wait_id
    if fresh_edge:
        if (owner.get("event_id") != link.amendment.source_event_id
                or saved.step_index != link.progress_revision
                or saved.metadata["content_sha256"] != link.progress_digest):
            raise NativeProgressError("terminal recovery progress/source changed", reason="stale_claim")
    elif (owner.get("wait_id") != delivery["wait_id"] or owner.get("event_id") != delivery["event_id"]
          or saved.data.get("time_recovery") != link.model_dump(mode="json")):
        raise NativeProgressError("native progress belongs to another recovery delivery", reason="stale_claim")
    return fresh_edge


def recovery_snapshot(journal, saved, recovered, delivery, link):
    """Authorize exactly one parent->successor edge, or its normal crash retry."""
    if validate_recovery_source(saved, delivery, link):
        phase = saved.data.get("fanout_progress", {}).get(recovered.suspended_node, {}).get("phase")
        unfinished = (saved.data["cursor"]["position"] == "before"
                      or recovered.node_status.get(recovered.suspended_node) not in {"accepted", "completed"}
                      or phase is not None and phase != "completed")
        if unfinished:
            statuses, routes = dict(recovered.node_status), dict(recovered.routes)
            statuses.pop(recovered.suspended_node, None)
            routes.pop(recovered.suspended_node, None)
            recovered = recovered.model_copy(update={
                "node_status": statuses, "routes": routes,
                # Saved before the step ran: the running payload is still this visit's input, and
                # node_inputs may hold an earlier visit's. Saved after it: the payload is its output.
                "payload": (recovered.payload if saved.data["cursor"]["position"] == "before" else
                            recovered.node_inputs.get(recovered.suspended_node, recovered.payload)),
                "reason": "time_exhaustion_reentry",
            })
    return recovered.model_copy(update={
        "durable_wait_id": delivery["wait_id"],
        "run_timeout_s": link.amendment.new_total_timeout_s,
        "usage": merged_usage(journal, saved, link, recovered.usage).model_dump(mode="json"),
    })


async def continue_time_exhausted(engine, workflow_id, payload, *, goal, execution=None, amendment,
                                  acknowledge_uncertainty=None):
    if not isinstance(workflow_id, str):
        raise TypeError("time recovery requires the registered workflow id")
    if execution is not None:
        from ai_workflow_engine.execution_window import RunExecutionRequest

        execution = RunExecutionRequest.model_validate(_stored_model_data(execution))
    command = TimeExhaustionAmendment.model_validate(_stored_model_data(amendment))
    goal = WorkflowGoal.model_validate(_stored_model_data(goal))
    if acknowledge_uncertainty is not None:
        acknowledge_uncertainty = AccountingUncertainty.model_validate(_stored_model_data(acknowledge_uncertainty))
    runtime = getattr(engine.executor, "wait_runtime", None)
    if runtime is None or engine.checkpoint_store is None:
        raise ValueError("time recovery requires native progress and a wait coordinator")
    import inspect

    # Ordinary waits retain their ordinary port. Only this opt-in native door
    # requires the two additional operations at that SAME coordinator owner.
    for name in ("load_committed_outcome", "register_recovery"):
        method = getattr(runtime.coordinator, name, None)
        if method is None or not inspect.iscoroutinefunction(inspect.unwrap(method)):
            raise TypeError(f"time recovery requires async coordinator.{name}")
    source = None
    target_id = command.source_wait_id
    try:
        source = await runtime.coordinator.get(command.source_wait_id)
        if source is None:
            raise NativeProgressError("unknown terminal source wait", reason="ineligible_recovery")
        definition = engine._resolve(workflow_id)
        # Conflicting explicit run ids refuse; an original goal without an explicit
        # id is bound through the source's saved native identity, not a new uuid.
        context = engine._run_context_for(definition, goal=goal, execution=execution,
                                          explicit_bundle_run_id=source.run_id)
        journal = CompiledProgressJournal(engine.checkpoint_store)
        saved = _request_binding(journal, definition, source, payload, goal)
        receipt, target_id, child = await _existing_recovery_target(runtime.coordinator, source, command)
        # G1/A2b: an ADOPTED child continues as its authenticated ordinary successor through the
        # same final delivery door below — no recovery re-registration, no null link.
        from ai_workflow_engine.engine.adoption import adopted_successor

        adopted = await adopted_successor(engine, child, command)
        if adopted is not None:
            handle = adopted
        else:
            if source.policy.max_resume_attempts is None:
                _require_recovery_policy_support(runtime.coordinator)
            if child is not None:
                link = child.time_recovery
            else:
                timeout = saved.data["limits"].get("timeout_s")
                elapsed = saved.data["machine"]["active_elapsed_s"]
                if timeout != command.expected_timeout_s or command.new_total_timeout_s <= elapsed:
                    raise NativeProgressError("active time/expected total does not prove the requested exhaustion", reason="ineligible_recovery")
                owner = saved.data.get("delivery") or {}
                if owner.get("wait_id") != source.wait_id or owner.get("event_id") != command.source_event_id:
                    raise NativeProgressError("latest native cursor belongs to another delivery", reason="stale_claim")
                if any(item["recovery"] == "never" for item in saved.data["pending_invocations"].values()):
                    raise NativeProgressError("unsettled effects have no safe retry disposition", reason="unsafe_recovery")
                terminal = await runtime.coordinator.load_committed_outcome(source.wait_id, command.source_event_id)
                from ai_workflow_engine.result_binding import committed_compact

                committed = committed_compact(terminal.commit.result)
                if not _time_failure(committed, source.run_id):
                    raise NativeProgressError("committed outcome does not prove contained run time exhaustion", reason="ineligible_recovery")
                usage = WorkflowUsageSummary.model_validate(committed.get("usage", {}))
                terminal_digest, event_digest = terminal.content_digest, terminal.commit.event_digest
                del terminal, committed  # Release the large result BEFORE accepted-state materialization.
                usage_ref = engine.checkpoint_store.put_value(source.run_id, usage.model_dump(mode="json"))
                link = TimeExhaustionRecovery(
                    amendment=command, source_registration_id=receipt.registration_id, source_wait_version=source.version,
                    source_event_digest=event_digest, source_outcome_digest=terminal_digest,
                    progress_revision=saved.step_index, progress_digest=saved.metadata["content_sha256"],
                    terminal_usage_ref=usage_ref, terminal_usage_unknown=usage.worker_call_count > len(usage.events),
                )
                now = runtime.now()
                child = WaitRecord(
                    record_schema_version=WAIT_RECORD_SCHEMA_VERSION, wait_id=target_id, run_id=source.run_id,
                    workflow_id=source.workflow_id, suspended_node=saved.data["cursor"]["node_id"],
                    definition_digest=source.definition_digest, policy=source.policy,
                    created_at=now, deadline_at=now + timedelta(seconds=source.policy.timeout_s),
                    registration_attempt_id="time-" + command.event_id, time_recovery=link,
                    origin_segment_index=saved.data["machine"].get("segment_index"), correlation_id=source.correlation_id,
                )
            if child.status == "pending":
                # Also check a previously prepared accounting-refused successor:
                # valid consent cannot consume a now-exhausted call/spend ceiling.
                summary = merged_usage(journal, saved, link)
                limits = journal.remaining_limits(source.run_id, context.limits)
                exhausted = any(limit is not None and total >= limit for limit, total in (
                    (limits.max_worker_calls, summary.worker_call_count),
                    (limits.max_text_calls, summary.text_call_count),
                    (limits.max_image_calls, summary.image_call_count),
                    (limits.max_estimated_usd, summary.metered_usd),
                ) if total is not None)
                if exhausted:
                    raise NativeProgressError("original known spend/call ceiling exhausted", reason="ineligible_recovery")
            if child.policy.max_resume_attempts is None:
                _require_recovery_policy_support(runtime.coordinator)
            receipt = await runtime.coordinator.register_recovery(child, checkpoint_store=engine.checkpoint_store)
            # An identical concurrent command may have won with its own creation
            # timestamp/deadline. Deliver the ACCEPTED record, not our losing proposal.
            child = await runtime.coordinator.get(target_id)
            if child is None or child.time_recovery.amendment != command:
                raise NativeProgressError("accepted recovery registration unavailable", reason="stale_claim")
            handle = WaitHandle(wait_id=child.wait_id, run_id=child.run_id, workflow_id=child.workflow_id,
                                suspended_node=child.suspended_node, deadline_at=child.deadline_at,
                                registration_id=receipt.registration_id, status=child.status)
    except NativeProgressError as error:
        return WaitDeliveryOutcome(kind="rejected", wait_id=target_id, wait_status=source.status if source else "unknown",
                                   refusal_reason=error.reason, retryable=True, detail=str(error)[:500],
                                   accounting_uncertainty=error.accounting_uncertainty)
    except (ValueError, KeyError, TypeError, OSError) as error:
        return WaitDeliveryOutcome(kind="rejected", wait_id=target_id, wait_status=source.status if source else "unknown",
                                   refusal_reason="progress_unavailable", retryable=True, detail=str(error)[:500])
    # Preserve the normal delivery's failure semantics; this admission owner
    # never hides an execution exception as a preparation/validation refusal.
    return await engine.deliver_wait_event(handle, WaitEvent(
        kind="signal", event_id=command.event_id, payload=command.model_dump(mode="json")),
        acknowledge_uncertainty=acknowledge_uncertainty)
