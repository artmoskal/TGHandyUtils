# MageQA Engine Adoption Guide

Status: **`engine-v0.15.15` is published as soon as its release directory (see "Immutable release evidence") exists and verifies; then pin `0.15.15 / 0.7.35 / 0.4.35`.** This page is written before the tag, so "candidate" below means that release. MageQA's pin file owns deployed identity.
Published `engine-v0.12.18` removes avoidable memory overlap in native entry, durable registration and result assembly. Registered text stays exact; complete results, independent mutable values, accepted history, accounting and claim/revision checks remain. The full wire and its assembly buffers still have a size-dependent cost. Qualify recovery to a new pause, the complete result/SQL save, cold readback and next Continue on a fresh authentic COPY before risking an original claim. Source acceptance is not an audit memory-fit guarantee.
The existing `continue_time_exhausted` door still requires the original immutable request and a stable finite TOTAL-time amendment; see the [admission/accounting/rollout contract](operations.md#explicit-recovery-after-terminal-run-time-exhaustion). Neutral `usage.terminal_uncertainties` remain unknown facts, not invented calls or certified cost. Activation requires informed consent, admission and product fit. [Explicit recovery policy](operations.md#explicit-recovery-attempt-policy) supports `None` and authenticated existing-wait amendment without resetting counts: an unexposed time child uses the exact original time command plus workflow ID, with CAS scalars from public `stalled()`; exposed waits use their real full handle. Refresh accounting consent after amendment and upgrade all profile readers before changing the COPY.
The published `0.12.4` tools diagnostic (`failure_kind=cap`, `reset_at=None`) remains unchanged; products must not classify raw provider prose or infer reset eligibility.
Repin only `0.15.15 / 0.7.35 / 0.4.35` after publication, immutable verification, MageQA's own S1+S2+G2 adoption change and its complete installed-wheel audit/report qualification. **0.13.0+ change the public result contract (S1 reference-backed state; 0.14.0 adds S2 per-element planner/fanout references; 0.15.0 adds the G2 planner summary and G1 saved-run adoption; 0.15.1 re-enters an adopted child's never-registered pause; 0.15.2 sizes the graph step guard from declared loop budgets; 0.15.2, 0.15.3 and 0.15.4 never shipped, so 0.15.5 carries it; 0.15.6 and 0.15.7 never shipped, and 0.15.8 changes behaviour in many places: read its [release delta](../README.md) first; 0.15.9 never shipped, and 0.15.10 adds only the opt-in subscription allowance check and token sign-in for locked runs in tools; 0.15.11 adds the opt-in paid API-key choice for them; 0.15.12 counts every Claude model call, so reported tokens can rise; 0.15.13 stops the allowance check from refusing on another model's limit; 0.15.14 reports a stopped capability as partial on every Python version and names the cause of Codex errors sent as JSON; 0.15.15 lets a locked Claude run take photos inside its question):** results read through `read()`/`read_output()`/`read_item()`/`export_full()` and rebind with `engine.bind_result()`; typed capabilities declare `input_model=`; snapshot `v0.15` and progress `compiled-progress-v3` are current-only. It is not a drop-in re-pin: adopt it only with MageQA's own migration and canaries. Adopt a saved v0.12.16/.18 time-recovery run only within the [closed G1 qualification and limits](operations.md#saved-run-adoption-g1): measure MageQA's own baseline, largest decoded value and whole-host fit, then prove adoption, Continue and readback on an authentic COPY; synthetic measurements admit nothing.
Tools `0.7.35` and viewer `0.4.35` change behaviour too, and both companions require engine `>=0.15.0,<0.16`; declared-node timing is retained. Keep the existing pin. The published producer pin tag `engine-v0.15.14` remains available; do not repin to the candidate or downgrade the product's authoritative pin file.
Full ordered results, strict JSON refusal, claim binding and cold duplicate recovery are unchanged. Projections, defensive copies and giant strings still have costs; synthetic gains do not prove retained C completion, remaining-tail cost or whole-audit fit. Qualify the actual return and report/publication on installed wheels; MageQA payload/orchestration/schema/spend contracts are unchanged.
Use [native continuation operations](operations.md#native-accepted-work-continuation-source-candidate) for storage, claims, top-level sub-units and upgrade effects.
This successor adds durable delivery-result readback after caller/SQL-save loss. Redeliver the exact saved full handle and event: a committed duplicate returns its original public result or next FULL handle, without model/effect replay. An in-flight duplicate has no result; inspect run_result.status, not the old wait's completed status.
Same-run recovery keeps the EXISTING bound current-format file-waits-v3/progress-v2 namespace. Upgrade every reader/writer of the profile before its first recovery request: even a pending successor after strict accounting refusal makes old0.12.14 refuse the WHOLE shared coordinator, including unrelated runs; no rollback afterward. Older non-current formats remain assigned to their matching release, without import/backfill. Qualify actual lost-SQL-save recovery and the full audit/report path on installed wheels; source tests do not prove that product result.
Retire MageQA's accepted-work replay/resume scheduler only after preparation → review → reference reconciliation → independent validation → finalization → publication passes on unmodified installed wheels.
MageQA keeps domain schemas/prompts/rubrics, reference/quality validators, delivery adapters and pin; producer counts are not that gate.
Wrong-release delivery is nonterminal: drain old waits with their matching historical matrix, not an importer.
At adoption, create a NEW cancelled recovery with a genuinely settling subprocess; read retained calls/candidate through MageQA's saved-view path.
Keep the historical corrupt recovery refused/unchanged: no hash repair or compatibility reader. CLI progress is not provider acknowledgement;
the original unexplained600s stall is not retrospectively diagnosed.

The candidate retains bundle v4, bounded readers, child limits and sibling evidence/usage. Parent deadlines keep ownership; soft targets stay descriptive. Verify the release directory and rerun MageQA's child-window/E0 canaries before repinning.
Read first: [getting started](getting-started.md), [framework concepts](concepts.md),
[operations](operations.md), and [misuse risks](misuse-risks.md).

The line is **latest-only**, with no migration bridge. The viewer reads bundle v4 only; inspect v3
with `engine-v0.11.19` and v2 with `engine-v0.11.9`. Fresh older-format adoption uses a fresh observation root; same-run current-format recovery retains its existing group and failed segments.

## Product Outcome

MageQA is an AI-first scenario tester. A user supplies a target and broad or narrow natural-language
scenarios. MageQA gathers cheap surface facts, plans bounded instruments, executes browser/vision/
probe work, verifies facts, produces findings, then derives reports and optional pitch/design media
from grounded evidence.

Canonical machine:

```text
target + scenarios
  -> surface/safety facts
  -> AI strategy plan
  -> bounded fan-out over browser, vision, probes, platform packs, replay
  -> fact claims
  -> verify: confirmed | refuted | inconclusive
  -> finding candidates -> dedupe/adjudicate -> findings
  -> full report
  -> optional pitch/deck/video/redesign under separate budgets and human gates
```

The full report precedes sales artifacts. Inconclusive evidence becomes a coverage note/blocker, not
a defect.

## Package Choice

| Package | MageQA use |
|---|---|
| `ai-workflow-engine==0.15.15` | Orchestration/runtime with bounded cancellation and immutable bundle-v4 sealing |
| `ai-workflow-tools==0.7.35` | Generic provider/CLI/tool companion with bounded failure diagnostics |
| `ai-workflow-viewer==0.4.35` | Bundle-v4 investigation companion with whole-node timing |

> **Candidate matrix:** `engine-v0.15.15` + `ai-workflow-tools==0.7.35` +
> `ai-workflow-viewer==0.4.35`.
>
> Do not install this matrix until `engine-v0.15.15` is cut.

### Immutable release evidence

- Private Mini-local prefix after publication: `file:///Volumes/DockerData/TGHandyUtils-release-gates/published/engine-v0.15.15/`; retrieve the complete directory through the existing Mini SSH identity or matching read-only executor mount, not an Internet/MacBook-local URL. No public GitHub upload is authorized.
- Verify `SHA256SUMS`, then run the bundled `release_artifacts.py verify-bundle` before installing.
- Read the source commit, annotated tag object, package hashes, and producer gate evidence from the
  verified `release-manifest.json`; record those consumed values in MageQA's own adoption record.

The source handoff does not duplicate dynamic release identities. Those values are generated only
after source commit and tag creation, so embedding them here would be stale or self-referential.
MageQA must run the retained-prompt replay and B2/E0 canaries in its own environment before changing
its pin.


The MageQA Next.js dashboard remains product-owned. It may link/embed/project engine bundle data, but
it must not create a duplicate trace or workflow runtime.

## Ownership Boundary

### Engine owns

- workflow execution, bounded planning, branch/evaluate/retrace/fallback, fan-out, waits;
- model/tool policy, side-effect gates, budgets, cost classes, replay mechanics;
- observation bundle lifecycle, prompts/responses/tool details, evidence manifests;
- caller-cancellation finalization and retention of already-completed capability artifacts;
- validated authored flows over already registered capabilities.

### MageQA owns

- browser/MCP sessions, safe public probing, rubrics, platform packs, and scenario semantics;
- `Observation -> FactClaim -> FindingCandidate -> Finding` schemas and verification policy;
- target/finding/learned-flow storage and product dashboard;
- report, pitch, video, and redesign domain workflows;
- outreach approval and final external delivery.

## Bulk Detail-Body Reading

Engine 0.12.1 adds the public `ObservationReader.iter_detail_bodies(...)` operation for MageQA's
observation-state reconstruction. Its selector is the closed, product-neutral detail-kind vocabulary:

```python
import json
from ai_workflow_engine import ObservationReader

staged_projection = {}
for item in ObservationReader(segment_path).iter_detail_bodies(
    kinds={"planner_output", "tool_result"}, max_body_bytes=8 * 1024 * 1024
):
    if item.envelope.content_type != "application/json":
        raise ValueError(f"expected JSON detail, got {item.envelope.content_type!r}")
    update = json.loads(item.body_bytes)
    apply_validated_product_state(staged_projection, item.envelope, update)
publish_complete_projection(staged_projection)  # only after normal exhaustion
```

The engine uses one contract-owned kind vocabulary, validates the stream once, bounds and validates selected bodies, and never opens non-selected bodies.
Each yield is body-valid but provisional until normal iterator exhaustion reconciles parsed rows with `meta.detail_count`; late malformed/duplicate rows still fail the pass.
On error or cancellation, discard staged state: a consumer must not cache or publish the staged projection. Exact content-type and product-state validation remain consumer-owned.
MageQA's current cache signature omits run-scoped referenced body bytes, so body-derived projections require a fresh pass; this consumer correction does not belong in the engine.

## One Provider Door

Create API/CLI/browser clients through one MageQA composition/factory surface and inject them into
capabilities or `ai_workflow_tools` adapters. A direct client in a workflow module bypasses profile
routing, usage, capture, timeout, and test substitution.

For OpenAI, Ollama, vLLM, or LM Studio, use the tools package's generic adapter instead of a
MageQA-specific executor:

```python
from ai_workflow_tools.providers.openai_compatible import (
    NoAuth,
    OpenAICompatibleLLMClient,
    OpenAICompatibleProviderConfig,
)

client = OpenAICompatibleLLMClient(
    OpenAICompatibleProviderConfig(
        base_url=configured_base_url,
        model=configured_model,
        provider="ollama",
        auth=NoAuth(),
        timeout_s=120.0,
    )
)
```

Use `ApiKeyAuth(SecretStr(...))` for authenticated endpoints. Product configuration resolves the
URL, key, model, and provider label; the adapter reads no environment variables. Register this
client as an ordinary `LLMCallable` or give it to `build_llm_agent_capability`. The engine remains
the owner of the tool loop, budgets, pricing, retries, trace, and usage. Run
`run_openai_compatible_provider_conformance` against MageQA's composed client, then add a real
Ollama text/tool/image/timeout canary. Missing endpoint usage is typed unknown, not free.

Text-only `claude -p` completions are tool-free. Browser/vision episodes receive explicit/scoped
tools and matching side-effect declarations. Never silently fall back from a failed browser episode
to parser-only subjective UX findings.

## Product Models

MageQA should define strict product models resembling:

```text
ObservationBundleRef
FactClaim(status=confirmed|refuted|inconclusive, evidence_refs=[...])
FindingCandidate(claim_refs=[...], severity, rationale)
Finding(verified_claim_refs=[...], evidence_refs=[...])
CoverageNote(reason, attempted_instruments, evidence_refs=[...])
```

These models stay out of engine core. They are capability input/output schemas, making every
conversion visible in trace and testable independently.

## Workflow Construction

- Broad user scenarios go to a structured planner capability with explicit tools, limits, surface
  facts, memory, and budget.
- Planner output selects registered capabilities and bounded work items; it does not invent code.
- Deterministic probes supply objective facts, not subjective UX conclusions.
- Browser/vision agents produce evidence-linked observations.
- Verification and finding adjudication are explicit nodes, not report-prompt instructions.
- Report/pitch/video/redesign are subworkflows or registered capabilities after findings are stable.
- Public-facing artifacts and outreach sit behind top-level human gates.

`FlowArtifact` v1.5a can author bounded step/branch/evaluate/fan-out machines over registered
capabilities. It cannot author arbitrary tools, human/subworkflow nodes, or general process code.
Start migration with hand-declared workflows; adopt authored flow only for a proven scenario-planning
need.

## Memory And Replay

MageQA implements its durable SQLite/other `MemoryStore` backend for:

- target profile;
- verified finding history and prior false positives;
- learned successful flows;
- flaky checks and planning hints.

Memory is evidence-linked and non-authoritative. First audits may be AI-heavy; known-client runs can
use recorded/replay plans and compare evidence to baselines with zero LLM calls where possible.

## Safety Boundary

MageQA capabilities must enforce product policy before spawn:

- public surface only unless a separately approved authenticated test profile exists;
- no login bypass, brute force, account creation, payment submission, CAPTCHA solving, or hidden
  destructive actions;
- robots/rate limits and probe budgets are explicit configuration;
- external writes/outreach default denied;
- browser unavailability or MCP startup failure is a visible blocker.

The engine enforces declared side-effect classes; MageQA must declare the real effects honestly.

## MageQA-Specific Misuse Risks

- Do not rebuild an `audit_site` supervisor loop around the engine.
- Do not treat HTML/DOM heuristics as proof of visual defects.
- Do not emit a finding directly from one unverified agent statement.
- Do not generate a pitch independently from the full verified report.
- Do not store screenshots or transcripts as raw bytes in engine state.
- Do not let the product dashboard become the source of run status or cost truth.
- Do not use authored flow as permission for arbitrary generated pipelines.
- Do not hide provider/tool failures behind a parser fallback.
- Do not catch `CancelledError` to create a MageQA-owned replacement bundle; await engine cleanup
  and use the finalized `cancelled` segment.

## Adopter Contract AC

MageQA adoption is complete when its repository proves:

1. **Pin integrity:** engine/tools/viewer versions, commit, and wheel hashes are recorded.
2. **One provider door:** no workflow module constructs API/CLI/browser clients directly.
3. **No product orchestration loop:** canonical audits start at `engine.run` and engine owns fan-out,
   retries, waits, and status.
4. **Scenario planning:** broad and narrow fixtures produce bounded structured strategies.
5. **Grounding:** visual findings require real image evidence consumed by a vision worker.
6. **Fact ledger:** refuted/inconclusive claims cannot become final findings.
7. **Partial isolation:** one failed instrument remains visible without erasing successful evidence.
8. **Cost honesty:** metered, subscription-notional, unknown, retries, and remaining budget project
   separately. For CLI workers, assert Claude provider-reported notional and Codex normalized
   uncached/cache/reasoning quantities plus configured catalog/rate versions survive result,
   cancellation, bundle/group read, and viewer. Reasoning is a subset of output and is not priced
   twice.
9. **Safety:** prohibited external effects are denied before handler spawn.
10. **Observation/dashboard:** a real audit exposes plans, prompts, tools, screenshots, costs,
    blockers, findings, and report without a duplicate runtime.
11. **Report order:** pitch/media inputs derive only from the completed verified report.
12. **Replay:** a known-flow fixture runs without LLM calls and produces a meaningful diff.
13. **Runtime truth:** a slow browser/CLI subprocess is stopped and reaped inside the engine window,
    retains partial evidence, and renders work/cleanup/settlement; a sync handler under the same
    finite profile is refused before invocation rather than pretending to be bounded.
14. **Caller-cancellation truth:** cancelling fresh and resumed runs re-raises the original
    `CancelledError`, finalizes the segment as `cancelled`, preserves prior trace/detail/usage and
    completed direct/fan-out/child artifacts, and keeps archive failure loud.
15. **Durable-registration exposure truth:** cancellation after registration commit and
    registration-acknowledgement loss both expose no handle and leave no executable hidden
    continuation; abrupt process death plus an exact retry recovers the same stored receipt, while
    cancellation during an ownership-ambiguous retry fails loudly rather than revoking a handle
    that another caller may already hold or reporting false clean settlement.
16. **Subscription pricing truth:** one real or hermetic Codex JSONL completion uses the final
    cumulative `turn.completed`, preserves response text from the result file, and records one
    notional event. Missing/malformed usage or an unmatched model remains typed unknown. The
    notional is API-equivalent plan value, never billed spend or a substitute for call/token/time
    caps.
17. **Large-prompt CLI transport:** the curation prompt that previously failed as
    `[Errno 7] Argument list too long` before Codex started is replayed through the exact consumed
    wheels and completes. MageQA proves the prompt travels on stdin, not `argv`: no prompt text or
    unique prompt fragment appears in the recorded process command line, and the retained
    prompt's length and SHA-256 are bound into its evidence registry rather than its content being
    copied into the repository. MageQA adds no prompt file, wrapper script, size threshold, or
    truncation of its own — those are engine-side misuse, not product workarounds, and a prompt
    beyond model context must surface as a provider response rather than a transport precheck.

### MageQA large-prompt replay

Use the tag-owned `packages/ai_workflow_tools/scripts/qualify_codex_stdin.py` command from the
verified release checkout with the exact installed-wheel smoke interpreter. Supply MageQA's
protected retained prompt, its recorded character count and SHA-256, a disposable Git workspace,
an empty bundle root, and a record path as shown in [`operations.md`](operations.md#producer).
The emitted JSON must show installed `site-packages` origins, `provider="codex_exec"`, one
successful provider attempt, non-null notional pricing, the exact prompt length/hash, and a
completed bundle. It never contains prompt content.

The prompt file belongs only to this adoption replay. MageQA production code passes prompt text in
`CliAgentRequest`; tools owns conversion to the Codex `-` marker plus stdin. Do not copy the file
reader, add an argv threshold, or introduce a MageQA wrapper. MageQA may repin only after this replay
and its existing E0 canaries pass against the downloaded immutable wheel bytes.

Engine-side examples: `ai_workflow_engine.examples.run_toy_site_audit_pilot` and the paid
qualification's MageQA authored-flow scenario.

## Known Engine Limits Relevant To MageQA

- Nested human suspension inside subworkflows is rejected; use top-level gates.
- Authored subworkflow/general I/O mapping remains deferred.
- Durable semantic/vector memory backend is product-owned/deferred; the seam is current.
- Token-level streaming is a client concern, not an engine-core event stream.
- Parent edges for out-of-definition fan-out/provenance activity are a viewer follow-up; current UI
  labels the activity without inventing wiring.
- Python cannot kill cancellation-resistant in-process code. MageQA browser/CLI episodes that need
  a hard stop must use `CliAgentCapability`/`ExternalProcessCapability`, not a synchronous wrapper.

If one of these blocks a concrete workflow, use [the framework request lifecycle](extension-lifecycle.md)
with a scenario and acceptance proof. Upgrade via [`operations.md`](operations.md#upgrade-lifecycle).


## v0.12 Release Contract

`engine-v0.15.15` is the next **latest-only** contract. It uses strict versioned persisted contracts
(snapshot `v0.15`, progress `compiled-progress-v3`, bundle meta v4, wait records `wait-v2`), one strict viewer loader, and NO
migration layer. Old persisted data is rejected loudly naming its historical tag. After publication,
adopt by re-pinning fresh (verify the published `release-manifest-v2` bundle, then install engine
`0.15.15`, tools `0.7.35`, and viewer `0.4.35`) and re-run canaries before changing any deployed pin.
`wait-v1` records written by v0.11.5 are non-current: settle or discard them under v0.11.5 and
start a new coordinator namespace before v0.11.6 writes `wait-v2`.

The release supersedes exactly the two changes declared in MageQA's v0.11.1 fork. Engine
`0.11.4` retains the stronger planner-output merge at both loss surfaces from `0.11.3` and adds
the public `RunExecutionRequest`: callers can narrow one complete run without mutating cached
profiles, the effective limit survives local suspend/resume, retraces share the same monotonic
deadline, and graph cleanup is contained inside the declared wall time. Terminal run status and
errors now follow the latest attempt per node while preserving all attempts in history. Tools
`0.5.1` attaches staged `ImageInput` files to `codex exec` with native `--image`; Claude keeps the separate
path-scoped `Read(./inputs/**)` transport. It also closes context-binding parity: human and fan-out
capability invocations consume all four declared bindings, while subworkflows consume plan/machine
cards and reject capability-only memory/model settings. The release additionally makes
retrace provenance target-only (a retraced parent never leaks round data into child-workflow
capabilities — a child planner cannot mistake its first local run for a follow-up round) and makes
`model_binding` trace truth invocation-local (concurrent fan-out items each attribute the model
THEY invoked, keyed by `fanout_item_index`; aggregate billing/budget behavior is unchanged). MageQA removes its patch only after the
annotated tag, source commit, published wheel hashes, engine canaries, the recorded Codex image semantic proof, and E0 gate
are recorded.

The release also closes MageQA's caller-cancellation blocker. Every normalized capability result
publishes its artifacts to the active run session before graph-state aggregation. Cancelling
`engine.run()` or `engine.resume()` then finalizes the active observation segment as `cancelled`
with completed evidence and re-raises the original `CancelledError`. This applies to direct steps,
completed fan-out siblings, declared child workflows, registered workflow capabilities, and
resumed runs. MageQA's E0 gate must execute its public
`test_operator_cancellation_finalizes_bundle_and_preserves_completed_artifacts` canary against the
installed immutable release; no downstream bundle owner or fork is accepted.

The same E0 gate must run the two durable-registration race canaries from MageQA's
`2026-07-19-engine-durable-wait-registration-atomicity-handoff.md`: cancellation after coordinator
commit and registration acknowledgement loss. Both must leave the caller without a handle and the
stored continuation non-executable. Delivery always receives the complete exposed `WaitHandle`;
MageQA must not reconstruct one from `wait_id`.
