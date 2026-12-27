# SlackAzzCovered Engine Adoption Guide

Status: **`engine-v0.15.15` is the published release (27 December 2026); pin `0.15.15 / 0.7.35 / 0.4.35`.**
**0.13.0+ change the public result contract (S1 reference-backed state; 0.14.0 adds S2 per-element planner/fanout references; 0.15.0 adds the G2 planner summary and G1 saved-run adoption; 0.15.1 re-enters an adopted child's never-registered pause; 0.15.2 sizes the graph step guard from declared loop budgets; 0.15.2, 0.15.3 and 0.15.4 never shipped, so 0.15.5 carries it; 0.15.6 and 0.15.7 never shipped, and 0.15.8 changes behaviour in many places: read its [release delta](../README.md) first; 0.15.9 never shipped, and 0.15.10 adds only the opt-in subscription allowance check and token sign-in for locked runs in tools; 0.15.11 adds the opt-in paid API-key choice for them; 0.15.12 counts every Claude model call, so reported tokens can rise; 0.15.13 stops the allowance check from refusing on another model's limit; 0.15.14 reports a stopped capability as partial on every Python version and names the cause of Codex errors sent as JSON; 0.15.15 lets a locked Claude run take photos inside its question):** results read through `read()`/`read_output()`/`read_item()`/`export_full()` and rebind with `engine.bind_result()`; typed capabilities declare `input_model=`; snapshot `v0.15` and progress `compiled-progress-v3` are current-only. It is not a drop-in re-pin: adopt it only with this product's own migration and canaries.
Native accepted-work continuation is opt-in; ordinary approvals remain simple. See
the [explicit terminal-time recovery contract](operations.md#explicit-recovery-after-terminal-run-time-exhaustion)
before using that separate door. A time amendment does not grant cost or answer an approval.
All readers of that profile must be upgraded first; a linked registration makes old0.12.14
refuse its entire shared coordinator, even when accounting preflight leaves it pending. Ordinary
wait composition remains unchanged. See also
[persistent wiring and upgrade effects](operations.md#native-accepted-work-continuation-source-candidate).
All durable waits bind their effective model/provider/effort settings without requiring a progress
store; changing a bound profile requires restoring its settings or draining the original wait.
Wrong-release delivery leaves old approval waits pending for their matching historical matrix;
do not import them implicitly or turn a retryable version refusal into cancellation.
This release keeps the `wait-v2` coordinator and strict bundle-v4 contracts, and adds bounded,
causal Codex CLI failure diagnostics in the optional tools wheel. It retains the generic
OpenAI-compatible provider and adds no compatibility path.
`engine-v0.11.5` has a confirmed registration-exposure race. Do not start or update the Redis
adapter against v0.11.5. Implement the v0.11.6 protocol and pass its conformance kit plus product
transaction tests before enabling live effects.
Start a new empty observation root when adopting v0.15.15; inspect bundle v3 with
`engine-v0.11.19` and bundle v2 with `engine-v0.11.9`.

`engine-v0.15.15` carries forward v0.12.1's bounded bulk reader, v0.12.0's bundle-v4 contract,
and v0.11.18's complete-child
execution breaker when a
SlackAzz workflow delegates bounded classification or drafting to a registered/declarative child;
durable-wait protocol and records are unchanged. Verify the release directory and run product
transaction canaries before changing the deployed pin.

This answers the consumer request in
`SlackAzzCovered/docs/_discussion/2026-07-10-engine-developer-request.md`. Shared mechanics live in
[concepts](concepts.md), [getting started](getting-started.md), [operations](operations.md), and
[misuse risks](misuse-risks.md).

## Product Outcome

SlackAzzCovered maps Slack/Redmine/email/code events into source-neutral cases, lets the engine run
classification and decision workflows, waits durably for answers/deadlines, and emits action intents.
The existing product outbox executes approved effects.

First machine:

```text
client event
  -> deterministic case state
  -> bounded classifier retry
  -> branch actionable/non-actionable/provider-outage
  -> draft/evaluate
  -> durable answer-or-SLA wait
  -> answer/ack | soft escalation | hard escalation | cancel
  -> final product state + idempotent action intents
```

## Package Choice

| Package | SlackAzzCovered use |
|---|---|
| `ai-workflow-engine==0.15.15` | Workflow/wait runtime with bundle-v4 reading/writing and complete-child ceilings |
| `ai-workflow-tools==0.7.35` | Companion for provider clients, CLI agents, or tool catalog |
| `ai-workflow-viewer==0.4.35` | Bundle-v4 diagnostics companion |

> **Current matrix:** `engine-v0.15.15` + `ai-workflow-tools==0.7.35` +
> `ai-workflow-viewer==0.4.35`.
>
> Verify the release directory before you install this matrix.


Verify the complete published directory for the immutable tag and record commit/hash. Never copy
engine source, rebuild as verification, or track the branch.

## Ownership Boundary

### Engine owns

- workflow execution, branching, evaluate/retrace/fallback, parse/repair, and budgets;
- capability side-effect policy, trace, usage, details, and observation bundles;
- durable wait identity, registration, claim/lease, bounded recovery, terminalization, and evidence;
- public delivery/cancellation doors.

### SlackAzzCovered owns

- Slack/Redmine/email/codebase adapters, credentials, product state, and source-neutral schemas;
- Redis implementation of `WaitCoordinator`;
- Celery/beat clock and external event ingress;
- Redis outbox and final Slack/Redmine/email side effects;
- Weaviate/product memory and business escalation policy.

The engine never imports Slack, Redis, Celery, or 1Password clients.

## Public Wait Contract

```python
from ai_workflow_engine import (
    DurableWaitPolicy,
    LocalWaitPolicy,
    WaitCoordinator,
    WaitDeliveryOutcome,
    WaitEvent,
    WaitRecord,
    WorkflowBuilder,
    WorkflowEngineBuilder,
    WorkflowGoal,
)
from ai_workflow_engine.testing import run_wait_registration_conformance
```

The 13 async coordinator members are:

- `register(record, snapshot_json, definition_json)`
- `get(wait_id)`
- `load_receipt(wait_id)` — v0.11.6: returns the stored `WaitReceipt` (or `None`); exact
  crash-retry reuse and registration compensation both reload it
- `load_snapshot(wait_id)`
- `load_definition(wait_id)`
- `claim_event(wait_id, event, registration_id=..., lease_until=...)` — v0.11.6: the
  adapter must verify `registration_id` against its stored receipt BEFORE mutating any
  record/event/attempt/lease state; a mismatch is a loud error, never a claim
- `abort_registration(wait_id, expected_registration_id=...,
  expected_registration_attempt_id=..., expected_definition_digest=..., reason=...)`
  — v0.11.6: atomic compensation for a possibly-committed, never-exposed registration.
  Closed `WaitRegistrationAbortOutcome` kinds: `absent`, `cancelled` (exact pending
  registration atomically cancelled), `already_terminal` (idempotent report),
  `not_creator` (an exact retry reused an existing registration), `refused_reused` (another
  retry may already hold the exposed handle), `refused_mismatch`, and
  `refused_active_claim`. Validate BEFORE mutating; refusals must change nothing
  - a live `not_creator`/`refused_reused` result is not clean cancellation: the engine raises
    `WaitRegistrationSettlementError` because it cannot revoke a handle another caller may hold
- `complete(wait_id, claim, resolution_kind=..., outcome=None)`
- `fail(wait_id, claim, error=..., failure_kind=..., outcome=None)`
- `due(now)`
- `stalled(now)`
- `cancel(wait_id, reason=...)`
- `health()`

`builder.with_wait_coordinator(coordinator, clock=...)` rejects missing or synchronous members.

Public engine doors (v0.11.6: delivery is HANDLE-BOUND — persist the complete `WaitHandle`
you were exposed, including its required `registration_id`; a bare wait id cannot resume
durable work):

```python
outcome: WaitDeliveryOutcome = await engine.deliver_wait_event(handle, event)
record, observation = await engine.cancel_wait(wait_id, reason="case closed")
```

Delivery kinds are closed: `executed`, `duplicate`, `already_processing`, `not_accepted`, `terminal`,
`rejected`, and `attempts_exhausted`.
Current adapters atomically persist `outcome=WaitDeliveryCommit` with the terminal claim;
the engine always supplies it after a resumed result. The same committed event returns
that full result/next handle as a duplicate, without executing again. In-flight duplicates
have no result. Bind kind/payload as well as event ID; use the updated conformance kit and
[lost-response recovery contract](operations.md#lost-delivery-response-or-application-save).

## Clock Driver

The engine never self-fires. Celery/beat calls the public door:

```python
async def deliver_due(coordinator, engine, now, handle_store):
    for record in await coordinator.due(now):
        # v0.11.6: timeout delivery needs the COMPLETE WaitHandle the product persisted
        # when the run exposed it — a due() record alone cannot resume durable work.
        handle = handle_store.load(record.wait_id)
        event = WaitEvent(
            kind="timeout",
            event_id=f"timeout:{record.wait_id}:{record.deadline_at.isoformat()}",
        )
        await engine.deliver_wait_event(handle, event)

    # A delivery owns its wait for 300 s unless with_wait_coordinator(..., lease_seconds=...) says
    # otherwise; set it above your longest continuation, or a run still working is listed here.
    for record in await coordinator.stalled(now):
        # Redeliver the SAME accepted event (with the persisted handle) from product
        # ingress/outbox history, or cancel a case that is deliberately abandoned.
        ...
```

Monitor your scheduler heartbeat (product-owned: the engine never schedules or self-fires)
and engine `WaitHealth` — including `failed` and `integrity_errors`, both required
current-state counts. A broken Celery loop must become an alert, not an
infinite collection of invisible pending waits.

## Outbox And Atomicity

Capabilities return source-neutral action intents. SlackAzzCovered persists them in its outbox using
`context.metadata["wait_idempotency"]` as the deduplication key for effects derived from an accepted
wait event.

### What is atomic

- Coordinator registration atomically stores wait record, snapshot bytes, definition bytes, and
  accepted deadline in the adapter's transaction domain.
- Claim is a CAS plus lease write.
- The product outbox atomically stores an intent and its product-state update in the product's own
  transaction domain. In other words: never claim coordinator/outbox atomicity.

### What is NOT atomic

The generic `WaitCoordinator.complete()` call does not receive a product action intent, so the engine
does not co-commit coordinator terminalization and product outbox delivery. Recovery relies on
at-least-once event delivery and an idempotent product outbox. **Never claim coordinator/outbox
atomicity** and never advertise exactly-once execution.

## Source-Neutral Mapping

| Product concept | Engine mapping |
|---|---|
| `EngineEventInput` | Typed payload to `engine.run` |
| `case_id` / `work_item_id` | `WorkflowGoal.correlation_id` (Related-run ID) |
| `source_event_id` | `WaitEvent.event_id` for wait signals; product event metadata otherwise |
| `WorkItemSnapshot` | Product capability input/output state |
| `ActionRequest` | Data-only capability output persisted by product outbox |
| `HumanApprovalRequest` | Top-level `.human(..., wait_policy=...)` node |
| `EngineDecisionOutput` | `WorkflowRunResult` plus product projection |

Example goal:

```python
goal = WorkflowGoal(
    workflow_type="client_message_triage",
    objective="classify the message and propose the next safe action",
    correlation_id=case_id,
    metadata={"source_event_id": source_event_id},
)
result = await engine.run("client_message_triage", event_input, goal=goal)
```

`correlation_id` groups separate runs for one case in the viewer. It never deduplicates events,
chooses transitions, or merges run outputs.

## Data And Approval Rules

- Dynamic schemas are product-owned mappings from data-defined specs to pre-registered strict
  Pydantic models. Never execute request-provided Python/model source.
- Destructive actions remain data intents until an explicit top-level approval gate and product
  outbox policy accept them.
- Nested human suspension is rejected; keep approvals at top-level workflow nodes.
- Weaviate may implement `MemoryStore`, but memory is prompt input and never control state.
- Hand-declared workflows are the iteration-one path. Authored flow is available but unnecessary.

## One Provider Door

All model/CLI clients are constructed in one SlackAzzCovered composition module and injected into
capabilities. No event handler or workflow module creates providers directly.

## Redis Adapter Gate

```python
async def test_redis_coordinator_contract():
    await run_wait_registration_conformance(
        make_coordinator=lambda: RedisWaitCoordinator(TEST_REDIS_URL),
        reconnect=lambda: RedisWaitCoordinator(TEST_REDIS_URL),
    )
```

Add product tests proving real Redis transaction boundaries, scheduler restart, outbox idempotency,
reconnect after process loss, and creator-attempt compensation racing exact retry/delivery. Use
the kit from the accepted v0.11.6 tag; v0.11.5 does not define this protocol. The generic kit cannot
inspect Redis `MULTI/EXEC` internals or prove process isolation: run creator and reuser in separate
OS processes against the real store, force both transaction winner orders, and prove a
process-local/class-level cache implementation fails the product gate.

## SlackAzz-Specific Misuse Risks

- Do not turn Celery into a second workflow executor; it only discovers/delivers events.
- Do not use `max_resume_attempts` as the classifier's business retry budget.
- Do not generate a new timeout event ID on every scheduler pass.
- Do not execute Slack writes inside a read-only/proposal capability.
- Do not let dashboard/product status invent a wider run vocabulary.
- Do not treat an acknowledgement and timeout race as two business actions; terminal/duplicate
  delivery outcomes are typed no-ops.

## Adopter Contract AC

1. **Pin integrity:** wheel version, tag commit, and hash match the consumer pin.
2. **One provider door:** no provider construction in workflow/event modules.
3. **No product orchestration loop:** Celery delivers events but never chooses nodes/retries workers.
4. **Coordinator conformance:** generic kit plus real Redis atomicity/reconnect tests pass.
5. **Fresh suspension:** abrupt process death plus exact retry returns the identical wait, receipt,
   snapshot, and definition; observed cancellation without handle exposure leaves no executable
   registration.
6. **Timeout:** due event follows the declared transition once per accepted event.
7. **Crash recovery:** expired lease permits same-event reclaim with bounded attempts.
8. **Outbox idempotency:** duplicate/redelivered events create one action intent.
9. **Cancellation:** answer/ack closes future escalation; late timeout is terminal/no-op.
10. **Provider outage:** bounded fast retry routes to recoverable cooldown and alert proposal.
11. **Health:** engine `WaitHealth` exposes required current-state `pending`, `overdue`,
    `claimed`, `stalled`, `failed`, and `integrity_errors` (plus `oldest_pending_deadline`);
    the Redis adapter passes BOTH conformance kits (`run_wait_registration_conformance` and
    `run_wait_integrity_conformance` with adapter-supplied corruption inject/repair). If the
    backend cannot be enumerated, `health()` raises — never `integrity_errors=0`. Scheduler
    heartbeat is product-monitored per Operations (the engine never schedules or self-fires).
12. **Safety:** external Slack action is denied before spawn in shadow/read-only mode.
13. **Observation:** suspension and resume render as one logical run with honest costs.
14. **Execution window:** provider/CLI work inherits the engine bound; cancellation suppression is a
    visible failure, and synchronous handlers are not registered under finite profiles.
15. **CLI economics:** Claude provider-reported totals and Codex normalized usage/catalog pricing
    remain separate from metered spend through suspension/resume and the grouped viewer. Unknown
    rate/usage is explicit; call/token/worker/window limits, not notional dollars, prevent runaway
    subscription work.

Follow [`operations.md`](operations.md) for production recovery. File missing mechanics through
[`extension-lifecycle.md`](extension-lifecycle.md), keeping Slack policy in product capabilities.


## v0.12 Release Contract

`engine-v0.15.15` is the next **latest-only** contract. It uses strict versioned persisted contracts
(snapshot `v0.15`, progress `compiled-progress-v3`, bundle meta v4, wait records `wait-v2`), one strict viewer loader, and NO
migration layer. Old persisted data is rejected loudly naming its historical tag. After publication,
adopt by re-pinning fresh (verify the published `release-manifest-v2` directory, then install the
required package subset from that exact directory) and
re-run your canaries before changing any deployed pin. The release makes node-context binding
explicit for every node kind. v0.11.6 deliberately changes the latest-only wait contract:
delivery requires the complete exposed handle and registration compensation is creator-attempt
bound. `wait-v1` records written by v0.11.5 are non-current: settle or discard them under v0.11.5
and start a new coordinator namespace before v0.11.6 writes `wait-v2`. The exact cache
artifact set is the complete release directory: all three wheels, the closed
`release-manifest.json`, `SHA256SUMS`, the two tagged verifier scripts, and command-derived
two-build/test/smoke evidence records and logs. Verify that directory with the independently trusted
tagged verifier BEFORE `pip install`; never rebuild as consumer verification. Product-owned gates before
changing the deployed pin: real-Redis outage behavior (`health()` must raise, never report
zeros), Celery scheduler heartbeat monitoring, both engine conformance kits against the real
adapter, and the trace-only + allowlisted manager-ping canaries.
