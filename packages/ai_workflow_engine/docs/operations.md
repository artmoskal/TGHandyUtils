# Runtime And Release Operations

This guide covers the lifecycle after a product has declared and registered a workflow. It assumes
the ownership model in [`concepts.md`](concepts.md).

## Normal Run Lifecycle

1. Product maps an external request to a typed payload and `WorkflowGoal`.
2. `engine.run(workflow_id, payload, goal=goal)` resolves one registered definition and profile.
3. The engine validates capabilities, model bindings, side effects, budgets, and machine structure.
4. A run session assigns a logical `run_id`, initializes cumulative usage, and opens an observation
   bundle when configured.
5. Nodes execute through `CapabilityRuntime`; transitions and retries remain engine-owned.
6. The result becomes `completed`, `partial`, `failed`, or `requires_user_input`.
7. Observation finalization records the true terminal/suspended state even when post-processing
   fails.

Consumers should persist product facts only from a result shape they explicitly accept. A partial
result is not a completed result with fewer fields.

## Execution Window Lifecycle

`RuntimeLimits.timeout_s` is the run's finite work budget. For each capability the engine
intersects the task request, capability limit, remaining run time, and parent soft deadline into one
persisted `ExecutionWindowDecision`.

- Async in-process handlers are cooperatively cancelled at the soft deadline. A clean stop is
  `partial`; cancellation suppression is `failed` and marked
  `cancellation_containment_failed`.
- Synchronous inline handlers cannot be killed. Under any finite task/capability/run/parent window,
  they are rejected before invocation. Make bounded code async or process-backed.
- Process-backed handlers use soft time for work and reserve time inside hard for terminate/kill,
  reap, stream settlement, artifact salvage, and result construction. The process bound is recorded
  in trace and shown by the viewer. The engine process owner includes stdin delivery in work and,
  on POSIX, isolates and terminates the full spawned process group; CLI adapters must use that owner
  rather than opening their own subprocess path.
- A child workflow with a finite `RuntimeLimits.timeout_s` gets one breaker around the complete
  child graph through either child-workflow door. Retries share that breaker; nested capabilities
  see its shrinking published remainder. The child owner acts only when its configured limit is
  strictly tighter than the parent/run bounds, so an ancestor deadline is never double-reserved or
  relabeled. A clean child expiry is `partial`; an unsettled descendant is a loud containment
  failure. `child:window` trace events separate configured hard limit, effective work/cleanup
  intervals, limiting source, elapsed time, and terminal reason.
- The graph fail-safe covers hangs outside capability invocation. It returns after a separate,
  recorded cancellation allowance. If in-process graph code suppresses cancellation, Python cannot
  kill it; the run fails loudly and operators should recycle the worker. Side-effectful or untrusted
  hard-bounded code belongs in a subprocess.

An explicit worker timeout may narrow the engine window, never widen it. A process call outside an
engine run must declare its own timeout; no hidden default is selected.

## Caller Cancellation Lifecycle

Cancelling the task that awaits `engine.run(...)` or `engine.resume(...)` is different from an
engine execution-window timeout:

1. capability supervision stops and settles owned async/process work;
2. the run session finalizes its observation segment with status `cancelled`;
3. trace, detail, usage, and artifacts from capability invocations completed before cancellation
   remain in that segment;
4. the original `asyncio.CancelledError` is re-raised to the caller.

Artifacts are retained at the normalized capability-result boundary, before fan-out, child-
workflow, or graph-state aggregation can be interrupted. A resumed segment starts with the
snapshot's artifacts and adds newly completed artifacts in first-publication order. Identical
`artifact_id` records deduplicate; conflicting evidence under one id fails loudly.

If observation finalization itself fails, that storage error is raised with the cancellation as
its cause. The engine never reports ordinary cancellation while silently leaving an incomplete
archive. With observation disabled no bundle is created; process cleanup and cancellation
propagation are unchanged.

## Local Wait Lifecycle

Use a local wait only when the caller can retain the returned snapshot:

```python
.human("approve", wait_policy=LocalWaitPolicy())
```

The first run returns `requires_user_input` and `result.snapshot`. Resume with
`engine.resume(snapshot, event_payload)`. If the caller loses the snapshot, the
engine cannot reconstruct it from an observation bundle.

## Durable Wait Lifecycle

Durable waits separate machine mechanics from product infrastructure:

```text
engine suspension
  -> coordinator.register(wait record + snapshot + definition)
  -> public WaitHandle
  -> product persists the complete handle
  -> product clock/event ingress
  -> engine.deliver_wait_event(WaitHandle, WaitEvent)
  -> coordinator claim/lease
  -> engine resume
  -> coordinator complete/fail
  -> observation segment committed
```

### Product responsibilities

- Use the supported `FileWaitCoordinator` below, or implement persistent `WaitCoordinator` storage and pass the distinct-instance conformance kit
  plus process-isolated transaction races against the real store. An in-process PASS cannot prove
  that participant state survives separate workers.
- Persist the complete `WaitHandle`, including `registration_id`; `wait_id` is an index, not
  authority to resume a registration incarnation.
- Run the external clock/ingress that calls `due(now)` and `stalled(now)`.
- Redeliver the same accepted `event_id`, kind and payload after a crashed claimant or lost caller save.
- Cancel dead work explicitly with `engine.cancel_wait`.
- Make external effects idempotent using `wait_idempotency`.
- Alert on coordinator integrity errors, failed waits, stalled leases, and scheduler silence.

### Engine responsibilities

- Register before exposing a handle.
- On observed cancellation or a handled registration error before exposure, atomically settle only
  the registration attempt the engine owns. If settlement cannot be proved, fail loudly rather
  than report clean cancellation/failure.
- Seal the durable snapshot against direct `resume` bypass.
- Deduplicate accepted event identity and enforce one active lease claimant.
- Enforce the declared finite or explicitly unbounded recovery policy and validate the stored machine digest.
- Atomically record the full public delivery result with the terminal transition; recover it and repair observation markers on redelivery.

The guarantee is deduplicated acceptance plus one active claimant plus at-least-once recovery. It is
not exactly-once business execution.

### Explicit recovery-attempt policy

`DurableWaitPolicy(timeout_s=600)` keeps the default three attempts. Declare
`max_resume_attempts=None` to permit an unbounded number of explicit recovery claims;
this does not start retries, extend time/spend limits or acknowledge unknown usage.
Finite limits and command versions are strict positive integers: booleans, numeric
strings and floats now refuse. Attempt counts continue increasing under either policy.

An existing pending wait, or a claimed wait with a known expired lease, can have its
finite limit raised or removed through the public engine door. First establish that
the old claimant process has settled: lease expiry alone is not process-death proof.
Use the actual saved full handle and current public coordinator status:

```python
from ai_workflow_engine import WaitRecoveryPolicyAmendment

record = await coordinator.get(saved_handle.wait_id)
changed = await engine.amend_wait_recovery_policy(
    saved_handle,
    amendment=WaitRecoveryPolicyAmendment(
        command_id="operator-policy-change-1", expected_version=record.version,
        expected_max_resume_attempts=record.policy.max_resume_attempts,
        new_max_resume_attempts=None, reason="Explicitly remove the attempt ceiling",
    ),
)
```

For an internal time-recovery child whose handle was never exposed, pass the exact
original `TimeExhaustionAmendment` as the target plus `workflow_id`. Find its current
version/limit through `coordinator.stalled(now)`, matching that exact time command and
run/workflow. Never construct a child handle, calculate its private ID or read/edit
coordinator JSON. The policy door requires an existing child; it does not create,
claim, restore or run one. An exposed chained wait uses its real full handle.

The atomic operation authenticates registration and current definition, compares
version/old limit, records the exact command/reason and increments version once.
Counts, accepted event, lease, history, bodies, accounting and time limits stay intact.
An identical command is idempotent even after completion; reuse with different content
refuses. New amendments to terminal waits refuse. Old claims cannot publish progress
or complete after amendment. An old uncertainty acknowledgement is also stale: obtain
the fresh exact scope before separately consenting; refusal spends no attempt.
A later time-recovery child inherits the parent's effective limit with its own empty
policy-change history. Ordinary new wait declarations retain their own policy.

Both built-in coordinators implement the optional async `amend_recovery_policy` port.
Custom adapters opt in explicitly and run `run_wait_recovery_policy_conformance` in
addition to ordinary conformance, including separate-process transaction tests.
Without that port, an explicit `None` declaration refuses before registration or
abort; finite waits still work. The base coordinator protocol is unchanged.

Upgrade all readers/writers of the bound profile before amendment. File storage omits
empty policy history, but engine0.12.17 refuses a history-bearing shared coordinator,
including unrelated waits. Custom adapters persisting an empty history field can make
old readers refuse even before amendment. There is no old-binary compatibility shim or
manual reset. Qualify on an independent COPY namespace before changing a saved original.

### Explicit recovery after terminal run-time exhaustion

Ordinary delivery never reopens a failed wait or raises a persisted time limit. For a
**contained engine run-window failure**, use the dedicated same-run command:

```python
from ai_workflow_engine import TimeExhaustionAmendment

outcome = await engine.continue_time_exhausted(
    workflow_id, original_payload, goal=original_goal, execution=original_execution,
    amendment=TimeExhaustionAmendment(
        event_id=stable_new_command_id,
        source_wait_id=last_delivery_wait_id,
        source_event_id=last_delivery_event_id,
        expected_timeout_s=previous_total_active_timeout_s,
        new_total_timeout_s=explicitly_approved_total_active_timeout_s,
        reason=operator_reason,
    ),
)
```

Retain the complete command before scheduling it. The original immutable input, goal and
execution selection are binding inputs, not a caller-supplied snapshot or recovery cursor.
The new timeout is a finite **total cumulative active duration**, greater than the old total
and consumed duration. Elapsed time, accepted items, frozen plans, usage events and worker
counts are not reset. A larger plain config is not an amendment. Other limits stay intersected.
The amended total survives crash recovery and subsequent ordinary waits. A further extension
requires a newly proven terminal time failure and a new command, not editing an accepted one.

The engine verifies the original registration/event/outcome identities and immutable body
digest, structured contained run-window proof, current native revision, input/goal/definition
and provider/model/effort bindings. An error message containing “timeout”, a failed app flag,
or zero time alone is insufficient. Completed, cancelled, arbitrary-failed, containment-failed
and attempt-exhausted waits remain terminal. Unknown dispatched effects with `recovery="never"`
still refuse; never-dispatched units are not retries. This is **binding verification, not caller
authorization**: the host's ownership/access controls on private coordinator and journal storage
remain the trust boundary.

One linked registration is created atomically through the existing coordinator lock. It uses
the same logical run and delegates to normal claimed delivery. The original failed record,
committed result and observation segment stay unchanged and readable; the continuation appends
a segment and result history. Rejected unfinished work re-enters using native accepted caches;
an already completed boundary is fast-forwarded. Later nodes and `run_result.node(id)` see the
latest completed output, while prior result entries remain in history. Redelivering the exact
command recovers its pending claim or full committed result without another root or accepted
effect replay. Keep source records, registered bodies, native values and lineage together.
The time command is not forwarded as a domain answer: an unanswered human gate remains
pending and returns its normal full handle for an actual answer.

Unknown terminal accounting remains unknown, bound to the failed outcome. A difference between
pre-call worker counts and recorded usage events does not identify missing invocations or
certify cost. `usage.terminal_uncertainties` carries these neutral `TerminalUsageUncertainty`
facts separately from actual `usage.events`; they add no chat/image/tool/worker call or token/
dollar count. Their stable uncertainty IDs are included in exact consent receipts.
Known exhausted ceilings refuse before registration. Otherwise the command may
prepare **one pending successor before accounting preflight**. A strict `accounting_unknown`
refusal leaves that registration pending with zero attempts, preserving its real opaque receipt
for the same command; it does not claim, execute, change native progress or modify the old failure.
Only explicitly passing the returned exact `AccountingUncertainty` as
`acknowledge_uncertainty=` can use the existing optional consent mechanism. Availability is not
consent, prior audit acknowledgements are not future permission, and no ceiling is increased.
Unknown facts survive later revisions and amendments. Products own informed consent, actual
time/spend admission and runtime fit before any real activation.

Native-selected accounting preflight reads authenticated compact lineage and usage facts
before materializing accepted-state graphs. Registered snapshot text and saved definition
integrity are still checked first. A strict refusal is not permission to execute: every
passing request still validates the complete registered snapshot, its run/input/goal/
definition bindings and a fresh current revision, both before and after claim. The typed
registered entry and its old wire text are released before latest-state restoration in both
preflight and claimed delivery. A fresh wait authenticates and validates committed values one
at a time instead of constructing a second complete machine to discard. Executor recovery
restores only required progress bodies. Independent mutable slots and full public results
are unchanged; these checks do not cache execution authority across claim.

Durable registration uses the exact committed ordered text, including its captured active
duration. It does not construct a discarded live snapshot or a second result snapshot after
registration succeeds. Stored values cross the existing snapshot validators and Pydantic
serializer one slot at a time; every referenced body, including accepted fanout outputs, is
still authenticated. The file adapter writes a registered string in bounded escaped chunks
and verifies an existing identical value by its bytes, without decoding an unused body.

This removes avoidable overlaps, not the full-state memory requirement. The assembled wire
and its fragments briefly coexist; Python string width depends on its widest character.
The largest value, latest state, accepted fanout outputs, caller input and complete result
normalization still consume memory. Re-registering an existing wait can also hold several
copies of its text for exact comparison. Synthetic producer measurements do not prove a
particular retained application's memory fit; qualify its complete recovery, result save,
cold readback and next Continue on the intended installed release and execution envelope.

**Rollout: upgrade every reader/writer of a shared profile before the first recovery request.**
The descriptor-bearing registration is intentionally refused by engine 0.12.14. That old file
reader refuses the **whole shared coordinator**, including unrelated waits, even if the new
successor is only pending after an accounting refusal. Once created, do not roll that profile
back to 0.12.14. The new reader handles existing current-format source/neighbor waits; this is
not an importer or old-reader patch. Use the existing bound namespace for this same-run command,
not a fresh root/namespace. Ordinary wait composition is unchanged. Custom coordinators
offering this opt-in native recovery door additionally provide asynchronous
`load_committed_outcome` and `register_recovery`; the latter's source/one-successor/native-revision
CAS must share the actual claim/progress transaction fence, not a process-local imitation.

Cold proof/result and accepted-state reads remain proportional to stored state. The terminal
proof body is released before restoring accepted state; this does not promise constant memory
or qualify an application's real workload. Test the installed release on its retained-state
copy and check actual resources, output and history before real work.

### Saved-run adoption (G1)

`engine.saved_run_adoption_source(...)` and `engine.adopt_saved_run(...)` adopt ONE saved
time-recovery run written by `engine-v0.12.16` or `engine-v0.12.18` into current state, using its
saved workflow id, original request, goal, definition and exact `TimeExhaustionAmendment`. Closed
qualification and limits:

- **Scope.** Only those writers' closed shapes (snapshot `v0.11`, `compiled-progress-v2`) are
  converted; anything else, including an unfinished native plan round, refuses before any commit.
  Supported sources: a recovery child that committed progress; one that died before committing
  progress (its unfinished node re-enters); one that committed its own pause but died before
  registering it (that pause re-enters once and asks again under its own ordinary wait identity);
  a command whose source is itself a recovery child
  (the entry resolves through the validated chain to the original registration); and human gates
  (the adopted command is control, never an answer: an unfinished gate asks again, a completed
  gate stays completed).
- **Caller-owned precondition.** No old-engine process may serve the run from the first call until
  the receipt is durably saved and read back.
- **Idempotency.** A lost reply, a lost save or a crash between the two writes is completed by the
  SAME call with the original request, goal, definition, amendment and observed source pair, and
  returns the same receipt. A changed request, goal or definition refuses, also after the commit;
  each committed retry re-hashes the caller's request once (measured transient 3-4x its JSON size).
- **Memory and time (synthetic measurements, not an admission bound).** Conversion holds about 4x
  the largest decoded value (decode, encode and hash workspace; measured 4.0003-4.0018x) above the
  caller's own baseline, which already holds the original request. Item BODIES are decoded one value
  at a time, so their number does not multiply body memory; count-scaled metadata (references,
  progress, usage and trace records) still grows with the number of items (measured +0.8 to +4.7 MiB
  from 32 to 128 items). The first continuation in a fresh process adds about 30 MiB of high-water
  growth for the cold graph import and compile. The registered entry is hash-streamed, never decoded
  whole. These figures were measured on this release's conversion code BEFORE its cancellation
  checkpoints were added; the checkpoints add no extra value-body copies and are proven
  functionally, but their memory and the large-value cancellation latency were not re-measured.
  Two predeclared experiment bars were missed and stay recorded as missed: the first
  continuation exceeded a 20 MiB bar (REFUSE; about 34-36 MiB, dominated by the cold compile), and
  the largest-value slope exceeded a 4x bar by 40-213 KB (UNPROVEN).
- **Cancellation.** Entry validation is synchronous. Conversion observes a cancellation at the next
  value boundary, before the commit; one value's decode/encode is not preemptible. A cancellation
  before the commit leaves the journal and the control file exactly as they were; immutable
  content-addressed values written before it may remain unreferenced, and the retry reuses them.
  The commit itself is not preemptible by cancellation, but it is NOT crash-atomic across its two
  writes (journal append, then control write): a crash between them is completed by repeating the
  same call (see Idempotency).
- **Before adopting real saved state.** Synthetic forecasts admit nothing. Measure your caller and
  co-resident baseline, the reachable largest decoded value and its shape, and a fresh whole-host
  fit; then prove adoption, the next Continue and the result readback on an authentic COPY before
  touching the original.

### Lost delivery response or application save

Persist the full original handle and event in the product outbox. If delivery completed but the
caller lost the response or its database save, call the SAME public door with those exact values:

```python
delivery = await engine.deliver_wait_event(saved_full_handle, saved_event)
if delivery.run_result is not None:
    result = delivery.run_result  # executed OR authentic committed duplicate
    # Save result.status/output, or result.wait_handle in FULL when waiting again.
```

A committed duplicate returns the original `WorkflowRunResult`'s public JSON meaning, including
trace/node results and the full successor handle (registration identity included). It does not run
capabilities, models or publication effects to discover that result. A duplicate whose claim is
still in flight has `run_result=None`; a different late event gets a terminal report with no result.
Old `wait_status="completed"` alone does not mean the workflow completed: its result may instead
require user input at another wait. Inspect `run_result.status`. Keep the original event ID/kind/
payload; reusing its ID with changed content refuses before mutation. The matching definition,
model bindings and registration remain required even for result readback.

Custom coordinators implement `complete(..., outcome=WaitDeliveryCommit)` and
`fail(..., outcome=WaitDeliveryCommit)` in their existing claim/version transaction, and return it
as `WaitClaimOutcome.committed_outcome` ONLY for the authentic committed duplicate. The envelope
binds wait/registration/run/workflow/definition/event kind/payload and contains byte-free public
result JSON. Administrative transitions without a resumed result remain terminal reports, not
fabricated workflow results. Run the updated distinct-instance conformance kit.

Raw bytes or unsupported result values return a typed retryable `outcome_unpersistable` refusal
before terminal completion; accepted output is never silently dropped/stringified. The original
claim remains visible until its normal lease expires. Correct the capability's byte-free result
contract, then use ordinary same-event fenced recovery within original attempt/accounting limits;
retryable does not grant a fresh cap, permission to replay unsafe effects, or an immediate reclaim.
Missing/corrupt committed outcome values refuse, never fall back to a trace or re-execution.
The file adapter publishes the fully normalized result from its private transaction once,
binding terminal state to the digest of the exact written bytes. It avoids a temporary deep
copy and repeated full-body projections only for proven exact finite builtin JSON trees;
other values retain Pydantic's complete conversion. Runtime projection and defensive
normalization still scale with the full result, and cold duplicate decoding is unchanged.
Small or isolated return tests do not prove whole-run fit with additional live machine state.
An outbox retains the same event on typed `progress_unavailable` and waits for operator repair;
identity/payload `ValueError` stops automatic retries for diagnosis, never mints a replacement event.

An abrupt process death before handle exposure is not an observed cancellation. The committed
registration remains pending and visible, and an exact retry of the same machine recovers the same
stored receipt. By contrast, once a caller observes cancellation/failure without receiving a
handle, that attempt's unexposed registration is terminal or the caller receives a
`WaitRegistrationSettlementError`. In particular, cancellation during an exact retry is loud when
the store cannot prove whether another caller already received the reused handle; the engine
preserves the registration instead of revoking possibly exposed work. These paths must not be
collapsed into one cleanup rule.

### Scheduler health

The product should publish at least:

- last successful scheduler pass;
- pending, claimed, overdue, stalled, failed, and cancelled wait counts;
- oldest pending deadline;
- event-delivery failures and recovery-attempt exhaustion.

A timeout callback is machine data (`timeout_to`), but the product clock must actually deliver it.
The engine does not hide a timer thread or scheduling service.

## Native Accepted-Work Continuation (Source Candidate)

This opt-in path preserves validated work and the native machine position across interruption or
worker loss. It does not reconstruct a run from traces or expose a second product resume loop.
Unchanged simple workflows need no coordinator, checkpoint store or item gate.

### Supported persistent composition

```python
from datetime import datetime, timezone
from ai_workflow_engine import FileWaitCoordinator, JsonlCheckpointStore, WorkflowEngineBuilder

clock = lambda: datetime.now(timezone.utc)
coordinator = FileWaitCoordinator("/persistent/private/workflow-waits", clock=clock)
progress = coordinator.checkpoint_store(
    JsonlCheckpointStore("/persistent/private/workflow-waits/progress.jsonl")
)
builder = (WorkflowEngineBuilder()
    .with_wait_coordinator(coordinator, clock=clock)
    .with_checkpoint_store(progress))
```

All processes serving these runs must use the same durable, private POSIX filesystem directory.
It must support `flock`, atomic replacement and `fsync`; this adapter is single-host, not a
distributed lease service. Wait registration/snapshot/definition/receipt and claim transitions
commit atomically under one file lock. Native progress writes use that **same** lock to validate
the current claim/version before appending a cursor. Lease expiry permits atomic reclaim; it is
not an extra execution timeout. Once reclaimed, the old version cannot write.

One delivery owns its wait for 300 seconds and the lease is not renewed. If a continuation can work
longer, pass `with_wait_coordinator(coordinator, clock=clock, lease_seconds=...)` with more than its
longest run. Otherwise `stalled()` lists a run that is still working, and redelivering it does the
work twice (with a fenced store most second runs are refused). A crashed run waits that long too.

Do not wire an unfenced raw store beside it for durable recovery. Other stores remain available through the existing ports, but
must supply equivalent claim-transaction fencing; separate process-local locks are not sufficient.

The JSON coordinator rewrites compact wait-control metadata; registered bodies and committed
outcomes remain bound immutable values. The supported native composition appends value-reference
manifests and usage-only revisions, not repeated full snapshots. The uncomposed raw
`JsonlCheckpointStore.save()` still appends full checkpoint records.
`JsonlCheckpointStore.latest()` searches complete rows backward from the file tail, validating
each newer row encountered until it finds the requested run. Corrupt/torn newer data is refused,
never skipped for an older prefix. It does not audit unrelated older history: `list()` still
reads and validates the complete history. Fresh/reopened processes need no cache or index;
an older/missing run can still require scanning a long interleaved suffix. Use bounded run
retention and a suitable storage adapter for larger installations; no constant-memory,
cross-host or unlimited-history performance claim is made here. Retain an active run's
complete private state until its lifecycle is terminal; deleting its current cursor cannot be
repaired from public logs. Checkpoints contain validated structured outputs or integrity-bound
references, not raw media, credentials or provider prose. Products own domain/ref validation before
acceptance and storage access/retention. The engine checks its cursor, identities and content hash.

### Declare acceptance and recovery, not a consumer scheduler

For reusable fanout, declare `.fanout(..., item_gate="accept_item")`. Register `accept_item` as a
deterministic capability: its input is `{index, input, result}` and its output is `"accept"`,
`"interrupt"` or `"reject"`. It must validate domain quality and reference associations before
accepting an `accepted` capability result. Partial/failed results are never reusable accepted items.
An interruption stops queued dispatch; active siblings settle and commit independently. Continue
restores accepted items in original input order and dispatches only unfinished items.
`reject` is fail-fast too: it stops further dispatch, not just reuse of that item. To record an
item-level domain failure and continue other items, return typed failure data in an `accepted`
capability result and have the gate validate/accept that data; failed/partial capability results
cannot be accepted by the gate.

For a heterogeneous collection, use the same gate on the existing planner door:

```python
workflow.plan(
    "collect", capability="compile_round", item_gate="accept_task",
    execution="fanout", max_tasks=64, max_total_planned_tasks=128,
)
```

`compile_round` returns the existing `PlanArtifact` of stable `PlanTask` IDs, selected
registered capabilities, payloads and optional `TaskExecutionRequest`s. One shared
`RuntimeLimits.max_parallel_children` bounds the mixed round (sequential execution uses one).
The deterministic gate receives `{index, input, result, task}`; `task` is the frozen descriptor,
not a mutable scheduling cursor. Validate reference associations and domain evidence before
returning `accept`. A definitive unsuccessful domain outcome may be an accepted observation;
an ambiguous or technical interruption is not successful evidence.

The engine validates and commits the ordered round once through the existing `CheckpointStore`
immutable-value port, then commits each invocation and acceptance through native progress. Only
the bound round reference, selected contracts and acceptance controls authorize recovery. Cold
Continue loads that exact round without invoking its compiler again; changed inputs, tasks,
selected contracts or execution requests refuse retryably. An evaluator's `Retrace` or `Replan` is
not Continue: it ends the unfinished round. The compiler is asked again and keeps accepted tasks; a
fan-out whose items changed starts a new round, and one with the same items runs only the rest. Completed gap rounds retain original
task IDs, `output_ref`, artifact IDs, result metadata and `metadata.task_outputs` associations.
Only genuine native acceptance may seed retained `done` history; caller-supplied status is not
proof. A new completed round has a new effect identity even when its task bytes are identical.
Gated plans require a checkpoint store and flat registered tasks; ordinary ungated `.plan` keeps
its existing terminal-task behavior. New workflow declarations change definition bindings;
existing waits stay on their matching installed release, with no migration bridge.

Per-task durability has a real cost: a full round adds one admission plus two progress records
per dispatched task over the old end-only plan. Record count, CPU/wall and collection-state size
must be assessed together; small fixtures do not establish a full audit's time or memory fit.
Typed compiler outputs and task results must remain byte-safe. Claims, numeric caps, accounting
uncertainty and privacy rules below apply unchanged; declaring this port grants no consent.

Express quota/capacity handling as a declared branch to a durable wait. Persist the whole handle,
then explicitly call `engine.deliver_wait_event(handle, WaitEvent(...))`; no quota reset is guessed
and no background retry is started. Publication failure can use a separate declared wait/branch
back to publication, without repeating accepted review/validation/final stages.

For recovery during the **first** work segment, declare an initial durable admission wait and
persist its handle before dispatch. Recovery redelivers the same accepted event after its lease
expires; the engine owns cursor selection and registration reuse, including loss just after the
next wait was committed. Merely capturing an unclaimed initial run does not create a recovery claim.

`CapabilitySpec.recovery` defaults to `"never"`. An unfinished invocation after process loss is
unknown, not failed-with-no-effects. Declare `"safe_retry"` or `"idempotent"` before dispatch when
that promise is true. Idempotent handlers receive stable `context.metadata["work_idempotency"]`.
This does not make external effects exactly-once; the external system must honor the key.

Ordinary Continue retains the same run, input, goal, resolved provider/model/effort, declared
capability contracts and accepted results. It intersects persisted/current numeric limits and
subtracts measured active duration from the effective total timeout; suspended hours are excluded.
Known usage/cost/tokens and explicit missing/unknown usage survive recovery. Uncommitted duration
is not charged as a full capability timeout or silently treated as zero. If unknown history makes
the original time/USD remainder unprovable, Continue refuses retryably before claiming/dispatch;
it does not terminalize accepted work or grant a fresh allowance.

An `accounting_unknown` refusal exposes a typed `AccountingUncertainty` description: exact
unknown event IDs, run/wait/registration/event identity, progress revision/digest and next claim
version, plus whether active time and/or cost is unknown. **Ordinary Continue is never consent.**
Only after an explicit caller decision accepting that exact uncertainty may the caller pass the
description (model or JSON dict) to the SAME public door:

```python
# accepted_description comes from a separate, explicit consent step. Do not
# automatically copy a refusal into this argument or retry in a loop.
outcome = await engine.deliver_wait_event(
    handle, event, acknowledge_uncertainty=accepted_description,
)
```

The engine checks the complete scope before claim and again against native progress after claim.
A stale/wrong description refuses retryably; a post-claim race leaves the wait claimed, not failed.
After lease expiry obtain a fresh description, rather than replaying the stale acknowledgement.
Duplicate/concurrent deliveries still have one execution owner. Unknown rows remain unchanged;
`result.usage.accounting_acknowledgements` retains accepted descriptions as **audit only**, with
`historical_totals_uncertain=True`. This is neither reconciliation nor proof of the historical
total, zero usage, a new allowance, or permission to repeat unsafe effects. Known cumulative cost,
calls and measured active time still enforce the original persisted/current minimum ceilings.
Only the exact acknowledged unknown IDs are allowed through the current delivery's accounting
guard; newly unknown usage is refused. A later delivery requires fresh explicit consent even when
an earlier receipt is present. Feature availability does not activate it for any consumer or
settle the user's real-use accounting policy.

Opaque nested-child suspension/recovery remains unsupported and fails explicitly: a committed
parent result can be reused, but a crash inside its unfinished child cannot silently replay unknown
descendant effects. Declare the required
sub-units at top level (sequential nodes or gated fanout), followed by reconciliation/aggregation,
independent validation, finalization and publication. The complete flat expression—not capture
counts—must preserve every sub-unit and reference association in ordinary and recovered results.

### Upgrade and refusal effects

This candidate adds fields to serialized definitions, including empty `execution_bindings` and
node `item_gate`. Consequently **all pre-upgrade wait definition digests change**, even ordinary
human/approval waits without model bindings. Wrong/missing-release delivery returns a typed
`refusal_reason="definition_mismatch"`, `retryable=True` **before claiming**. The old record,
receipt, accepted event and attempt count remain intact. Drain those waits with their matching
historical installed matrix, or keep that matrix assigned to them; use the new release for new runs.
If a live lease expires between that advisory check and atomic reclaim, the claimed record is
checked again before resume. A mismatch still refuses retryably without failing the wait; this
race consumes a claim attempt and matching code can reclaim the same event after the lease lapses.
There is no implicit state importer or compatibility bridge. Other retryable native-progress
refusals distinguish unavailable/corrupt progress, unknown accounting and unsafe/stale recovery.

Effective model/provider/effort profile bindings apply to **all durable waits**, even without a
progress store. Changing a bound profile while waiting refuses delivery until matching settings
are restored or the wait is drained on its original configuration. Opt-in native progress does
not make this durable-wait identity rule optional.

Before enabling a progress store for an existing deployment, drain saved local suspensions or
keep them assigned to an engine without a store. Store-backed local resume requires its committed
journal row; a pre-store local snapshot has none and is refused, not implicitly imported.

Public snapshots are `v0.15`, wait records `wait-v2`; private compiled progress is
`compiled-progress-v3`, checksummed and bound to the run/input/goal/definition. A missing, corrupt,
torn or conflicting latest cursor refuses loudly; it never falls back to an older accepted prefix.
The public local-resume door accepts a genuine committed local suspension, not an ordinary-work
cursor read from the private store. Storage access alone is not authority to bypass a durable claim.

Native progress stores unchanged structured values and individual usage events once under each
logical run, then appends compact, complete machine manifests. Public snapshots still materialize
the same complete values, including JSON object order. Usage-only acceptance does not re-encode
accepted structured work. The locked file adapter checks both predecessor revision and digest,
plus the existing claim/event/version; writer-local reuse is not permission to commit. Values and
their directories are fsynced before a manifest can acknowledge them. Keep the `.jsonl.values`
directory together with its journal. Custom checkpoint adapters used for native progress must
implement the existing port's `put_value(run_id, value)` and `load_value(run_id, digest)` methods
with immutable, lossless, byte-free, per-run values and verified digest reads.
`put_value` is idempotent/content-addressed, not a reference-count increment:
the native writer may publish matching content once per run, reusing its returned
digest only after successful publication. Differently encoding custom stores
continue receiving every put. Reuse never replaces a claim fence or verified read.

`FileWaitCoordinator` now stores `file-waits-v3` control metadata and immutable wait snapshot/
definition/outcome bodies under `wait-values`, scoped to their registration incarnation. Claims, fences,
enumeration and health read control metadata only; explicit loads and delivery validate exact body
bytes. Later transitions do not rewrite bodies. Missing, corrupt or foreign bodies refuse before
claim without failing the wait. Keep the complete private directory, including orphan values left
by interrupted writes: those are retained disk, not accepted work. There is no automatic pruning.
New adapters refuse pre-v3 file storage and pre-v2 native journals before claiming; use their
matching historical installed engine and adapter to finish existing waits. There is no importer,
on-read conversion or compatibility bridge. A storage-format refusal may raise an actionable
`ValueError` before a delivery outcome is produced; no record/receipt/attempt is changed.

Producer proof: `tests/test_durable_continuation.py` drives public run/claimed-delivery doors in
fresh OS processes through the supported adapter. It includes real process loss, stale writers,
registration/outcome commit boundaries, order/identity/quality/accounting and final publication.
This deterministic proof does not claim actual provider savings or consumer live acceptance.
Products still qualify their complete installed-wheel workflow. Domain prompts, rubrics, item
schemas, quality/reference validation and publication adapters stay product-owned; retire only
the old product scheduler/resume/accepted-work replay mechanics once that qualification passes.

## Observation Lifecycle

With config-first observation enabled, one logical run may span multiple physical segment
directories:

- initial segment;
- one segment per local/durable resume attempt;
- terminal evidence segment when execution cannot resume;
- non-canonical abandoned/superseded attempts retained for honest cost and diagnosis.

Use `FileEventSource.read_group(run_id)` or the served viewer. Do not concatenate JSONL files or sum
segment summaries manually; the group reader selects canonical history and reports actual spend
including abandoned attempts.

`correlation_id` filters multiple independent run groups belonging to one case. It never merges their
state or results.

**Bundle schema is versioned.** Each segment's `meta.json` carries `bundle_schema_version` (currently
`4` in the source candidate, from `ai_workflow_engine.observation_bundle.BUNDLE_SCHEMA_VERSION`)
and a required provider-evidence integrity fact. Consumers use `ObservationReader` for compact
records and explicitly bounded detail-body access; they do not parse physical JSONL/value files.
`load_bundle_meta_v4` is the strict metadata door. The v4 reader rejects v3 and older data with no
compatibility bridge; use the matching historical release when old evidence must be inspected and
start v4 on a fresh observation root.
Resolve a run's disposition through the group reader
(`read_group(...).status`) rather than re-deriving it from raw events, and project result/segment
status into product state through an exhaustive closed mapping (partial vs failed vs rejected vs
requires_user_input vs completed) so a new status can never fall through silently.

See [`observability-levels-feedback.md`](observability-levels-feedback.md) for capture and viewer
details.

## Backend Scheduling And Raw-Media Consent

Two per-node runtime mechanics exist so products do NOT reimplement concurrency control or media
consent around the engine:

- **Backend scheduling / backpressure** — `WorkflowNode.scheduling = SchedulingPolicy(...)` gates a
  node's capability through the engine scheduler. Modes: `run_immediately`, `queue`,
  `single_flight_cancel`, `live_latest_only`, `run_latest`, `drop_stale`, `drop_not_queue`,
  `coalesce`, `fan_out_gather`, `replay_process_all`. When `backend_key` is set the engine serialises
  that lane (`max_backend_concurrency` bounds it) and **holds the backend slot until the worker
  actually completes** — the correct tool for a single-flight local GPU/VLM lane. A queued run
  waits for its turn inside its own run time limit; when `run_latest`, `live_latest_only` or
  `coalesce` replaces it with newer work, it fails as superseded. A queued step must not start, from
  inside its own handler, another queued step on the same lane: that one would wait for it. Do not build a
  second scheduler in product code around the engine.
- **Raw-media export double consent** — exporting raw media requires BOTH the profile/ceiling
  permission AND the per-node opt-in `WorkflowNode.allow_raw_media_export=True`, for every node kind that runs a
  capability (fanout items, planned tasks, gates and evaluator fallbacks included). Neither alone exports
  raw bytes; this is a deliberate privacy gate, not a default.

## Retention

- Finalized groups follow `ObservationConfig.retention_limit`.
- Suspended groups are retained indefinitely by default.
- Suspended observation runs are never retention candidates. Their run-scoped value store remains
  resumable from coordinator storage; a local wait remains resumable only if the caller retained its
  snapshot.
- Archived artifacts are pruned with their bundle.
- Product databases, outboxes, and memory stores have separate retention policies.

## Failure Handling

| Failure | Expected action |
|---|---|
| Invalid workflow/config/capability | Fix declaration; do not retry runtime blindly |
| Provider output malformed | Engine repair/retry under configured bound, then typed failure |
| Provider unavailable | Product workflow may route to declared cooldown/wait/fallback |
| Budget exceeded | Stop; inspect usage and raise limits only after proving the workload needs it |
| Side effect denied | Fix policy/spec mismatch or keep the effect prohibited |
| Wait definition digest changed | Deploy compatible machine or deliberately migrate/cancel pending waits |
| Coordinator integrity/conformance failure | Stop delivery and repair adapter/storage; never fabricate state |
| Registration settlement failure | Treat as an operational incident: the engine could not prove an unexposed continuation terminal/absent; do not retry delivery by bare wait id |
| Observation write failed | Execution outcome remains visible; repair storage and use typed observation status |
| Viewer says group corrupt | Preserve files, inspect duplicate/drifting segment identity, do not delete evidence first |

## Subscription Usage And Notional Pricing

Provider adapters own structured CLI parsing; the engine owns normalization, rate selection, and
the one persisted pricing result on `WorkflowUsageEvent`.

- Codex runs with structured JSONL enabled while `--output-last-message` remains response-text
  authority. The final `turn.completed.usage` is cumulative and is selected, never summed.
- Codex input/cache and output/reasoning counters are inclusive subsets. Impossible relationships
  fail normalization; they are never clamped into a plausible amount.
- Claude's provider-reported `total_cost_usd` is retained as `provider_reported` notional. It wins
  over configured calculation.
- Configured pricing persists the exact catalog version, rate version, provider/model prefix, token
  quantities, rates, source, and amount used. The engine rechecks that provenance and arithmetic
  before summary or bundle persistence.
- Missing/malformed usage, a missing model, or an unmatched rate produces typed `unknown` pricing
  while preserving the response/failure and safe diagnostics.
- Failure, timeout, and caller cancellation retain the latest complete usage event once. Cancellation
  still kills/reaps the process and re-raises the original `CancelledError`.
- Notional is API-equivalent plan value, not subscription billing. It never debits
  `max_estimated_usd`; enforce runaway protection with call/token/worker/window limits.

Operators should update a public/proxy catalog deliberately, give it a new version, run the pricing
contract tests and a representative bundle/viewer check, then deploy the complete package matrix.
Do not silently change a rate under an existing catalog/rate version.

## Upgrade Lifecycle

1. Read the current release guide and binding spec status table.
2. Build wheels from the new immutable tag in a clean source checkout.
3. Record source commit and wheel hashes.
4. Run engine contract tests and consumer adapter/canary tests.
5. Validate pending snapshots/waits against changed machine definitions.
6. Run one representative real workflow with observation enabled.
7. Inspect result, costs, artifacts, and viewer lifecycle.
8. Deploy with the previous image/wheel available for rollback.
9. Update the consumer handoff status and close the framework request that triggered the upgrade.

Never silently re-cut a tag already consumed by another repository.

## Normative Contract AC

These are the operational promises covered by the engine evidence registry. Product scheduling,
databases, outboxes, provider credentials, and deployment remain consumer-owned obligations.

1. **Execution-window truth.** A finite run/task/capability/parent window is intersected once,
   recorded, and enforced according to declared interruptibility; timeout and cancellation
   containment cannot be reported as successful completion.
2. **Process settlement.** Process-backed work is stopped and reaped inside its represented hard
   boundary; stream/result settlement is bounded, unsafe result paths fail loudly, and salvage plus
   truncation remain observable.
3. **Durable-wait mechanics.** Registration precedes handle exposure; accepted events are
   deduplicated and leased; crash recovery is bounded; `due()` and `health()` expose timeout and
   scheduler-health truth. The engine never self-fires the product clock.
4. **Observation truth.** A logical run's canonical segments, abandoned spend, terminal status,
   artifacts, and related-run identity are read through the strict current-schema group reader;
   corrupt or historical shapes fail loudly rather than rendering a plausible page.
5. **Release identity.** A consumable release has one coherent engine/tools/viewer matrix, exact
   source/tag identity, wheel hashes, clean installed-wheel smoke, consumer-shaped qualification,
   and counterpart review. Consumer adoption is a separate pin-and-canary gate.
6. **Caller-cancellation truth.** Cancelling a fresh or resumed engine run finalizes its segment as
   `cancelled`, preserves evidence from completed direct/fan-out/child invocations, settles owned
   processes, and re-raises the original `CancelledError`; archive failure remains loud.

## Release Qualification

An engine release is ready only when:

- version metadata and tag agree;
- clean wheels install without repository access;
- core, tools, and viewer contract suites pass through approved wrappers;
- named consumer scenarios pass hermetically;
- any approved paid/live qualification stays within recorded caps;
- a human inspects the observation UI when the release changes user-visible viewer behavior;
- permanent docs describe tagged truth and consumer handoffs identify re-adoption risk (the line is latest-only — no migration layer exists);
- **latest-only cutover procedure** (moving a deployment to a new line): stop writers; archive the
  old observation bundle root and START A NEW EMPTY bundle root (mixed roots expose historical
  bundles as corrupt by design; the current reader interprets only bundle v4);
  use a NEW wait-coordinator namespace, and explicitly settle or discard pending waits/snapshots
  under the OLD tag first (the current engine rejects them); keep the historical viewer/tag around
  only for reading historical data;
- a counterpart review checks code, docs, examples, and evidence from primary sources.

Framework requests and post-adoption feedback close through
[`extension-lifecycle.md`](extension-lifecycle.md).

## Release Artifacts And Verification (v0.12.12)

The native completed-result return successor streams strict JSON validation, content hashing and
immutable publication for exact builtin JSON trees. The written chunks are the hashed chunks;
publication remains private, fsynced and atomic with its existing claim-bound control transition.
Custom Python types use the former stdlib C encoding path, preserving numeric-subtype acceptance
and refusal instead of silently changing operators or dropping data. That exceptional path retains
its old full-buffer cost. Model projections, defensive ownership copies, cold decoding and each
individual giant string still scale; this is not constant-memory serialization.
No public result, ordering, digest, persisted shape, raw-byte refusal or claim fence changes.
Synthetic cost/recovery evidence does not prove whole-product memory fit; the installed consumer
return path must qualify separately. Tools/viewer bumps are release identity only: the tagged
source epoch changes rebuilt wheel bytes, so old versions must not be reused.

Two roles, two identities. A consumer NEVER rebuilds as verification: the **annotated tag identifies
source**, while the **published release directory identifies artifact bytes**. A release tag
annotation records source identity only and must not repeat wheel hashes; the published release
directory and its `SHA256SUMS` are the sole byte authority. Consumers pin artifact bytes from the
manifest and must never treat the annotation as the delivery. The bundle verifier detects
incomplete, malformed, unsafe, or byte-drifted deliveries; channel authenticity still comes from
the approved private cache or an independently pinned manifest/wheel hash.

`release-manifest.json` marks each artifact `published: true` to mean **declared for the published
channel**, not "already uploaded". A freshly assembled bundle is therefore **staged**: its `uri`
points at the approved-cache location it is destined for, which does not exist until the upload
step runs. Confirm the artifact is actually retrievable from that URI before repinning any consumer;
a staged bundle that verifies locally is not yet a delivery.

### Producer

The authorized release owner creates the immutable annotated tag only after code review. From that point, a failed
artifact gate requires a new fix-forward version; never move the tag. Use two independent detached,
clean checkouts for wheel reproducibility and a third checkout for test/smoke evidence. Keep all
outputs outside those checkouts.

The root `./test.sh` wrapper is clean-checkout-safe under the repository's existing Docker Compose
v2 contract (verified on v2.20.2). It passes the repository `.env` to Compose when that file exists;
otherwise it creates a permission-restricted, empty file under the system temporary directory,
reports that choice, and removes the file on exit. Hermetic tiers therefore need no
operator-created `.env`, no secrets, and no source-tree mutation. Credentialed/live suites retain
their own explicit enablement and skip or fail by name when their required deployment
configuration is absent. Do not create an empty `.env` inside a release checkout and do not raise
the Compose version floor merely to make `env_file` optional.

The wrapper also assigns a deterministic Compose project name from the canonical checkout root.
Repeated runs in one checkout therefore clean up their own containers, while independent build or
gate checkouts cannot tear each other down when runs overlap. Release evidence continues to bind to
the recorded checkout path; the Compose project name is local execution state and is never manifest
identity.

Create the annotated tag with the exact source-only format enforced by `tagged_source()`. Do not
copy test counts, smoke results, wheel hashes, or other dynamic evidence into the annotation:

```bash
TAG=engine-v0.12.12
SOURCE="$(git rev-parse HEAD)"
git tag -a "$TAG" \
  -m "$TAG" \
  -m "Source: $SOURCE" \
  -m "Matrix: ai-workflow-engine 0.12.12 / ai-workflow-tools 0.7.11 / ai-workflow-viewer 0.4.11" \
  -m "Artifact bytes and gate evidence are identified only by the verified release directory."
```

```bash
TAG=engine-v0.12.12
BUILD_A=/tmp/engine-build-a
BUILD_B=/tmp/engine-build-b
GATE=/tmp/engine-gate
OUT=/tmp/engine-release-work
TOOL="$BUILD_A/packages/ai_workflow_engine/scripts/release_artifacts.py"
IDENTITY="$BUILD_A/packages/ai_workflow_engine/scripts/release_identity.py"
RELEASE_PYTHON=/path/to/python3.14/bin/python  # 3.11 or newer
BUILDER="$OUT/release-builder"

"$RELEASE_PYTHON" -m venv "$BUILDER"
"$BUILDER/bin/python" -m pip install --disable-pip-version-check \
  pip==26.3.1 setuptools==84.2.1 wheel==0.48.0
BUILDER_PYTHON="$BUILDER/bin/python"

"$BUILDER_PYTHON" "$TOOL" run-build --repo "$BUILD_A" --tag "$TAG" \
  --wheel-dir "$OUT/wheels-a" --record "$OUT/build.json" --log "$OUT/build.log"
"$BUILDER_PYTHON" "$BUILD_B/packages/ai_workflow_engine/scripts/release_artifacts.py" run-build \
  --repo "$BUILD_B" --tag "$TAG" --wheel-dir "$OUT/wheels-b" \
  --record "$OUT/build-b.json" --log "$OUT/build-b.log"
"$BUILDER_PYTHON" "$TOOL" compare-builds --repo "$BUILD_A" --tag "$TAG" \
  --first "$OUT/wheels-a" --second "$OUT/wheels-b"

# Before assembly, load the verified predecessor manifest and inspected candidate wheels,
# then call release_identity.validate_wheel_identity_transition directly. The function is
# intentionally not re-exported from release_contract and is not an automatic assembly step.
PREDECESSOR_MANIFEST=/path/to/verified/engine-v0.12.1/release-manifest.json
PYTHONPATH="$(dirname "$IDENTITY")" "$BUILDER_PYTHON" -c \
  'import json,sys; from pathlib import Path; from release_contract import inspect_wheel; from release_identity import validate_wheel_identity_transition; old=json.loads(Path(sys.argv[1]).read_text())["artifacts"]; previous={item["package"]:{"version":item["version"],"sha256":item["sha256"]} for item in old}; wheels=[inspect_wheel(path) for path in Path(sys.argv[2]).glob("*.whl")]; current={item["package"]:{"version":item["version"],"sha256":item["sha256"]} for item in wheels}; validate_wheel_identity_transition(previous,current)' \
  "$PREDECESSOR_MANIFEST" "$OUT/wheels-a"

"$BUILDER_PYTHON" "$TOOL" run-gate --name test --record "$OUT/test.json" \
  --log "$OUT/test.log" --cwd "$GATE" --timeout-s 7200 -- ./test.sh unit
# The unit run above is on the bot's Python. This one runs the packages' own tests on the lowest
# version they promise. It must pass before assembly; its record stays beside the bundle.
"$BUILDER_PYTHON" "$TOOL" run-gate --name test --record "$OUT/test-packages.json" \
  --log "$OUT/test-packages.log" --cwd "$GATE" --timeout-s 1800 -- ./test.sh packages
"$BUILDER_PYTHON" "$TOOL" run-gate --name smoke --record "$OUT/smoke.json" \
  --log "$OUT/smoke.log" --cwd "$GATE" --timeout-s 900 -- \
  "$BUILDER_PYTHON" "$TOOL" smoke-installed --venv-dir "$OUT/smoke-venv" \
  --work-dir "$OUT/smoke-work" \
  --wheel "$OUT/wheels-a/ai_workflow_engine-0.12.12-py3-none-any.whl" \
  --wheel "$OUT/wheels-a/ai_workflow_tools-0.7.11-py3-none-any.whl" \
  --wheel "$OUT/wheels-a/ai_workflow_viewer-0.4.11-py3-none-any.whl"

"$BUILDER_PYTHON" "$TOOL" assemble --repo "$BUILD_A" --tag "$TAG" \
  --bundle-dir "$OUT/bundle" --uri-base "file:///approved-cache/$TAG/" \
  --build-evidence "$OUT/build.json" --second-build-evidence "$OUT/build-b.json" \
  --test-evidence "$OUT/test.json" \
  --smoke-evidence "$OUT/smoke.json" \
  --wheel "$OUT/wheels-a/ai_workflow_engine-0.12.12-py3-none-any.whl" \
  --wheel "$OUT/wheels-a/ai_workflow_tools-0.7.11-py3-none-any.whl" \
  --wheel "$OUT/wheels-a/ai_workflow_viewer-0.4.11-py3-none-any.whl" \
  --second-wheel "$OUT/wheels-b/ai_workflow_engine-0.12.12-py3-none-any.whl" \
  --second-wheel "$OUT/wheels-b/ai_workflow_tools-0.7.11-py3-none-any.whl" \
  --second-wheel "$OUT/wheels-b/ai_workflow_viewer-0.4.11-py3-none-any.whl"
"$BUILDER_PYTHON" "$TOOL" verify-bundle --dir "$OUT/bundle"
```

For any release that changes observation storage, readers, viewer delivery, or static export,
installed-wheel smoke alone is not the complete release gate. Run the repository-owned real-browser
RSS qualification against the smoke venv and retain its JSON record beside the other release work.
The qualifier creates small and large v4 runs with the installed engine, serves them with the installed
viewer, drives the bounded-preview control in a real Chrome process, and compares both server and
browser process-tree RSS. A manual screenshot or an in-source Python rendering test is not a substitute.
Do not declare the release complete until this command passes from the detached tagged source:

```bash
BROWSER_PYTHON=/path/to/python-with-playwright-and-psutil
CHROME=/Applications/Google\ Chrome.app/Contents/MacOS/Google\ Chrome
VIEWER_QUALIFIER="$BUILD_A/packages/ai_workflow_viewer/scripts/qualify_browser_rss.py"

"$BROWSER_PYTHON" "$VIEWER_QUALIFIER" \
  --installed-python "$OUT/smoke-venv/bin/python" \
  --chrome-executable "$CHROME" \
  --work-dir "$OUT/viewer-browser-rss-work" \
  --record "$OUT/viewer-browser-rss.json"
```

The default comparison is 2 MiB versus 64 MiB with 32 MiB RSS slack. Each trial first loads and
validates the lazy viewer index with zero detail requests, records settled server/browser baselines,
then measures process-tree growth from the explicit preview load only; comparing absolute RSS from
two independent Chrome launches is invalid because startup and index-render baselines vary. The
record is valid only when both packages report `site-packages` origins, the initial browser load
requests no detail, exactly one 64 KiB preview is fetched, no browser console error occurs, and
neither server nor browser RSS growth scales with retained body size beyond that fixed slack. This
evidence is release-gated for the affected surface; it is not implied by an ordinary unit-tier pass.

For bundle-v4 releases, also create the deterministic full-corpus engine/viewer fixture with the
installed candidate wheels. The qualifier writes the same generated corpus twice on fresh roots,
requires equal semantic bundle fingerprints, reads one large body through the bounded preview and
exact-body doors, renders the grouped viewer, and proves the static export survives deletion of the
source artifact. Retain the generated fixture and JSON record for the later consumer-adoption gate:

```bash
V4_QUALIFIER="$BUILD_A/packages/ai_workflow_engine/scripts/qualify_observation_v4.py"

"$OUT/smoke-venv/bin/python" -I "$V4_QUALIFIER" \
  --work-dir "$OUT/observation-v4-qualification-work" \
  --record "$OUT/observation-v4-qualification.json" \
  --engine-version 0.12.1 \
  --tools-version 0.7.0 \
  --viewer-version 0.4.0
```

Do not substitute an editable install, repository `PYTHONPATH`, reduced `--record-count`, or an old
consumer corpus for this release gate. The fixture qualifies the universal engine/viewer only; a
consumer adopts it separately after the release is published and verified.

For a release that changes Codex prompt transport, run the repository-owned qualification from the
same detached source tag with the exact installed-wheel smoke interpreter. The protected file is
only how the release operator supplies retained evidence to this harness; the tools runtime reads
it once and sends the verified text through stdin. It is not a product transport, fallback, or
size-dependent branch:

```bash
QUALIFIER="$BUILD_A/packages/ai_workflow_tools/scripts/qualify_codex_stdin.py"
PROMPT=/path/to/protected/retained-prompt.txt
PROMPT_LENGTH=<recorded-character-count>
PROMPT_SHA256=<recorded-sha256>
QUAL_WORK="$OUT/codex-qualification-work"
QUAL_BUNDLES="$OUT/codex-qualification-bundles"
QUAL_RECORD="$OUT/codex-qualification.json"

# QUAL_WORK must be a disposable Git repository so the qualification does not weaken the real
# Codex argv with --skip-git-repo-check.
"$OUT/smoke-venv/bin/python" -I "$QUALIFIER" \
  --prompt-file "$PROMPT" \
  --expected-length "$PROMPT_LENGTH" \
  --expected-sha256 "$PROMPT_SHA256" \
  --workspace-dir "$QUAL_WORK" \
  --bundle-dir "$QUAL_BUNDLES" \
  --record "$QUAL_RECORD" \
  --model gpt-5.4-codex \
  --timeout-s 180
```

The command fails unless engine/tools import from `site-packages`, assembled stdin equals the
length/hash-verified prompt, exactly one successful `codex_exec` usage event is recorded with
non-null notional pricing, capture-off retains no prompt, and the expected response marker is
present. The resulting JSON is sanitized evidence; it carries origins, CLI/model identity,
prompt length/hash, usage facts, and bundle location, never prompt content.

The manifest validator binds these gates, not merely their zero exit codes. Test evidence must
record exactly `./test.sh unit`; focused paths, batching, and extra pytest arguments cannot certify
a release. Smoke evidence must invoke `release_artifacts.py smoke-installed`, declare one work
directory and one venv directory, and name exactly the three wheel artifacts carried by the
manifest. Producer assembly and consumer verification enforce the same rule.

Live-provider evidence follows the changed implementation. A release that changes provider code
must record a fresh live qualification for the affected provider in its immutable release
directory. A metadata-only release may inherit the last live qualification only when the provider
subtree is byte-identical and the exact new wheel passes installed transport smoke; record that
inheritance explicitly instead of silently deselecting the live suite. Prewarm local models before
the bounded qualification request so model startup time is not misclassified as adapter failure.

All three package `build-system` tables require the same exact backend pair:
`setuptools==84.2.1` and `wheel==0.48.0`. `run-build` refuses any other installed backend pair
before creating an output directory and records the observed Python implementation, patch version,
and release-owned frontend as provenance. It then derives
`SOURCE_DATE_EPOCH` from the tagged commit, fixes the build umask, refuses a dirty/wrong checkout,
executes the pinned setuptools PEP 517 hook through `release_build.py`, verifies each wheel's
embedded `Generator`, and records the exact three wheel identities.
`run-gate` executes and records the real command, observed checkout commit, exit status,
timestamps, bounded log, and log hash. `assemble` requires both independent build records plus
both wheel matrices to be byte-identical, requires all gates to name the tagged source commit,
and accepts only passed records, genuine internally coherent wheels, and verifier sources that
byte-match the tag. The closed
`release-manifest-v2`, every evidence record/log, all three wheels, all four verifier scripts, and
`SHA256SUMS` form one indivisible release directory.

### Consumer

Download the complete release directory. Obtain `release_artifacts.py`, `release_contract.py`,
`release_identity.py`, and `release_toolchain.py` independently from the pinned annotated tag or
another previously trusted source, place them together, and use that trusted verifier before
invoking `pip`:

```bash
BUNDLE=/path/to/downloaded/engine-v0.12.12
TRUSTED=/path/to/trusted/engine-v0.12.12-verifier
python3 "$TRUSTED/release_artifacts.py" verify-bundle --dir "$BUNDLE"
python -m pip install "$BUNDLE/ai_workflow_engine-0.12.12-py3-none-any.whl"
```

The verifier requires the exact manifest inventory, safely refuses traversal/symlink/FIFO/device
shapes without opening them, validates every checksum and evidence record, and validates wheel
ZIP/METADATA/WHEEL/RECORD coherence. A consumer may install only the engine wheel, but it still
verifies the complete three-package release directory first. Any mismatch means stop: do not
install, rebuild, or substitute bytes; report the release defect to the engine owner.
