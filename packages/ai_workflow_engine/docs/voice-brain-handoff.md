# Voice Brain Engine Integration Guide

Status: **`engine-v0.15.15` is the release candidate; `engine-v0.15.14` remains the published release.**
**0.13.0+ change the public result contract (S1 reference-backed state; 0.14.0 adds S2 per-element planner/fanout references; 0.15.0 adds the G2 planner summary and G1 saved-run adoption; 0.15.1 re-enters an adopted child's never-registered pause; 0.15.2 sizes the graph step guard from declared loop budgets; 0.15.2, 0.15.3 and 0.15.4 never shipped, so 0.15.5 carries it; 0.15.6 and 0.15.7 never shipped, and 0.15.8 changes behaviour in many places: read its [release delta](../README.md) first; 0.15.9 never shipped, and 0.15.10 adds only the opt-in subscription allowance check and token sign-in for locked runs in tools; 0.15.11 adds the opt-in paid API-key choice for them; 0.15.12 counts every Claude model call, so reported tokens can rise; 0.15.13 stops the allowance check from refusing on another model's limit; 0.15.14 reports a stopped capability as partial on every Python version and names the cause of Codex errors sent as JSON; 0.15.15 lets a locked Claude run take photos inside its question):** results read through `read()`/`read_output()`/`read_item()`/`export_full()` and rebind with `engine.bind_result()`; typed capabilities declare `input_model=`; snapshot `v0.15` and progress `compiled-progress-v3` are current-only. It is not a drop-in re-pin: adopt it only with this product's own migration and canaries.
Native accepted-work continuation is optional and adds no requirement to the real-time audio path.
The [explicit terminal-time recovery door](operations.md#explicit-recovery-after-terminal-run-time-exhaustion)
is optional too; it is not a fresh call/spend allowance or low-latency voice mechanism. Upgrade
every reader of a shared profile before creating a linked recovery registration; afterward
old0.12.14 refuses the whole coordinator and cannot be used for rollback.
All durable waits bind their effective model/provider/effort settings, even without native progress;
changing a bound profile requires restoring its settings or draining the original wait.
See [persistent wiring and upgrade effects](operations.md#native-accepted-work-continuation-source-candidate)
before enabling it; old pending waits stay assigned to their matching installed matrix.
The candidate adds bounded, causal Codex CLI failure diagnostics while retaining bundle v4,
cache-aware pricing, the optional async OpenAI-compatible HTTP client, and process-backed
Claude/Codex usage accounting.
It does not turn subscription CLI workers into a suitable low-latency voice hot path. Adopt only as
the coherent current matrix below.
Until publication, the product must remain on its verified prior tag. It adopts `engine-v0.15.15`
only after verifying the complete release directory and running its own latency/cancellation canary. This replaces
the historical June request/reply transcript.

`engine-v0.15.15` carries forward v0.12.1's bounded bulk reader, v0.12.0's bundle-v4 contract,
and v0.11.18's coarse breaker around complete child
workflows without changing the voice streaming boundary; a voice product only benefits when it
delegates bounded non-streaming work to a child workflow. Verify the release directory and run the
product latency/cancellation canary before changing its pin.

Read first: [getting started](getting-started.md), [framework concepts](concepts.md), and
[operations](operations.md).

## Product Outcome

A voice brain may use the same engine for bounded model/tool workflows while streaming the final
answer to TTS, handling barge-in, and keeping session conversation state outside workflow control.

Recommended shape:

```text
transcript + session context
  -> intent/route
  -> optional read-only tools or subworkflow
  -> final response client streams text deltas to session TTS
  -> full LLMResponse returns to engine for result/usage/trace
```

## Package Choice

- `ai-workflow-engine==0.15.15` for the runtime and custom `LLMCallable`.
- `ai-workflow-tools==0.7.35` for bounded non-streaming OpenAI-compatible calls or when using
  `CliAgentCapability`/console tools. Voice delta streaming still requires a product-injected
  streaming `LLMCallable`; CLI subscription
  workers are usually unsuitable for a low-latency conversational hot path.
- `ai-workflow-viewer==0.4.35` in diagnostics, not the real-time audio path.

> **Candidate matrix:** `engine-v0.15.15` + `ai-workflow-tools==0.7.35` +
> `ai-workflow-viewer==0.4.35`.
>
> Do not install this matrix until `engine-v0.15.15` is cut.

The release makes node-context binding explicit for every node kind and advances the optional
tools wheel for native Codex image attachment. Persisted schemas and voice workflow behavior are
unchanged. The annotated tag records the exact source commit; the verified published release
directory records wheel hashes and command-derived gate evidence;
the voice repository still owns its pin and canary decision.


## Streaming Boundary

The engine's LLM protocol returns a final `LLMResponse`; streaming happens inside the injected
client:

1. Client receives `LLMRequest` with per-run metadata.
2. Client starts provider streaming.
3. Content deltas go to the product sentence splitter/TTS sink.
4. Tool-call deltas are accumulated but not spoken.
5. Client returns the complete text/tool calls and usage as one `LLMResponse`.

`AgentRunRequest.metadata` flows into `LLMRequest.metadata`, so a shared configured client can route
tokens by session ID or per-call sink without storing one global callback.

Do not add a privileged streaming node or separate voice executor. The provider client owns
transport streaming; engine result, usage, budgets, and observation remain consistent with non-stream
clients.

## Cancellation And Barge-In

- Keep the engine run on one asyncio event loop.
- Barge-in cancels the task/future running the current workflow.
- A different thread marshals with `asyncio.run_coroutine_threadsafe` and cancels the returned future.
- Provider clients and tools must propagate `CancelledError` and release resources in `finally`.
- A finite profile rejects synchronous inline handlers because Python cannot stop them. Use async
  cooperative clients for the voice hot path and process-backed capabilities for hard-bounded tools.
- Read-only/idempotent tools are preferred. Cancellation cannot roll back a partial external effect;
  such effects require product idempotency and explicit policy.

Request a first-class cancellation/teardown mechanic only with a reproducer showing normal task
cancellation cannot meet the need.

## Session Memory

Cross-call conversation history is product state, not workflow control. The voice product owns:

- session key and participant identity;
- bounded turn/token window;
- transcript persistence and privacy/retention;
- interruption state and audio delivery state.

The engine may receive a rendered context through payload/prompt memory, but that memory cannot
choose transitions or resume a suspended machine. Use engine `MemoryStore` only when the product can
map its storage semantics cleanly; do not force all voice sessions into workflow memory.

## One Provider Door

Construct streaming/provider clients in one voice composition module and inject them. Per-run sink
routing belongs in request metadata; provider objects, credentials, callbacks, and audio buffers do
not enter workflow state or observation details.

## Observation And Privacy

Full capture includes prompts/responses/tool payloads and may contain transcripts. Configure bundle
storage access and retention as product policy. Audio bytes remain product artifacts, not state or
trace. Correlate calls with `correlation_id` only when product privacy policy allows it.

## Voice-Specific Misuse Risks

- Do not speak tool-call arguments or partial JSON.
- Do not share a mutable global TTS sink between concurrent runs.
- Do not use CLI-agent latency on the conversational hot path without measured acceptance.
- Do not swallow cancellation and continue a provider/tool call after barge-in.
- Do not treat conversation history as durable machine state.
- Do not place audio/base64 in engine checkpoints or memory.

## Adopter Contract AC

1. Pinned engine wheel and provider client version are recorded.
2. Two concurrent calls route deltas to the correct session sinks with no cross-talk.
3. Tool-decision turns produce no spoken content.
4. Final text, usage, trace, and spoken text correspond to the same provider response.
5. Barge-in cancels provider streaming and suppresses late TTS output.
6. Read-only tool cancellation releases resources; side-effect tools prove idempotency.
7. Session history is bounded and product-owned.
8. Observation retention/privacy is explicit and audio bytes stay outside state.
9. One real latency canary meets the product's first-token and total-response budgets.
10. If a process-backed CLI is used off the hot path, its normalized token/cache/reasoning facts,
    notional source/version, timeout/cancellation usage, and process cleanup are visible in the
    engine bundle. Notional is plan-value telemetry, not billed spend or a hard cap.

Use [the framework request lifecycle](extension-lifecycle.md) for a proven missing universal mechanic;
keep audio/session/TTS concerns in the voice product otherwise.
