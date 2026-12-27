# AI Workflow Engine

`ai_workflow_engine` is a reusable state-machine runtime for AI and deterministic work. Products
declare a workflow, register typed capabilities, and call one engine door. The engine owns
transitions, retries, fan-out, budgets, waits, trace, usage, and observation bundles; products own
domain models, provider clients, storage adapters, clocks, and side-effect delivery.

> **`engine-v0.15.15` is the current release** (27 December 2026, with tools `0.7.35` and viewer `0.4.35`).
> Verify its immutable release directory with `verify-bundle` before you re-pin.
> The engine owner publishes wheels bound to
> immutable tags; consumer
> canaries still decide whether each product changes its deployed pin. Never depend on a live
> branch. The binding contract is the repository-level
> [`executable-workflow-engine-spec.md`](../../docs/executable-workflow-engine-spec.md).
>
> **v0.15.15 release delta.** One addition, in tools. Engine `0.15.15`, tools `0.7.35`, and viewer
> `0.4.35` provide unique artifact identities; engine and viewer differ from 0.15.14 only in their version.
>
> - **A locked Claude run takes photos inside its question** (`CliAgentRequest.images`), on the subscription
>   or with `paid_api_key`. Claude sees them without any tool, so a photo from a stranger no longer needs
>   `Read`. Limits, checked before the start: jpeg, png, webp and gif; 20 photos; 10 MB each and 100 MB
>   together, counted as base64. A refusal names the photo by its position and the reason. Records keep
>   only media type and size. A run without photos has the same command and input as before.
> - Not tested: a container with the token, the paid key with photos, gif, and real photos. Tried for
>   real with generated pictures: see "Photos in the question" in the tools README.
> - A `ValidationError` of any `CliAgentRequest` no longer holds the input: `errors()[i]["input"]` is `None`.
>
> **v0.15.14 release delta.** Three fixes, in the engine and in tools. Engine `0.15.14`, tools `0.7.34`, and
> viewer `0.4.34` provide unique artifact identities; the viewer differs from 0.15.13 only in its version.
>
> - **On Python 3.12 and later some results change from `failed` to `partial`.** When a capability or a child
>   workflow runs into its time limit, the engine cancels it and waits a short grace. Work that had stopped
>   could still be reported as not stopped, mostly on a loaded machine. Now what the work did decides: ended
>   by the cancellation or by an error is a clean stop, a returned value or work still running is a
>   containment failure as before. A whole run that hits its limit still says `failed`, but now has
>   `containment_failed: false` in this case, which time recovery needs. Python 3.11 does not change.
> - **A Codex error that is JSON as a whole gets its real category instead of `unknown`,** from its fixed
>   fields only: for example `model_access` for `model_not_found`. For a quota or rate limit the
>   `failure_kind` of `ConsoleCliError` therefore changes from `provider` to `cap`.
> - On macOS, stopping a command that had just ended could fail with `PermissionError`. It no longer does; a
>   living process that may not be stopped still raises, now in the allowance check too.
>
> **v0.15.13 release delta.** One fix in the tools package. Engine `0.15.13`, tools `0.7.33`, and viewer
> `0.4.33` provide unique artifact identities; engine and viewer differ from 0.15.12 only in their version.
>
> - **The Claude allowance check no longer refuses a run because another model is at its limit.** Since
>   0.15.10 a used-up Fable limit stopped Opus, Sonnet and Haiku runs with `allowance_floor` too, until
>   Fable's reset. Now only the called model's own scope refuses, and a reading that names one is not kept
>   for the next run. The floor on the shared windows, `rejected` and paid overage refuse as before.
> - The check with its default haiku call does not see the limit of a model with its own scope. See
>   [its guide](../ai_workflow_tools/README.md#allowance-check).
>
> **v0.15.12 release delta.** Only the tools package changes behaviour, apart from new price rows. Engine
> `0.15.12`, tools `0.7.32`, and viewer `0.4.32` provide unique artifact identities.
>
> - **Reported Claude tokens rise for runs with side calls, in every `claude_p` run and in
>   `ConsoleLLMClient` and `ConsoleChatModel`.** The counts now come from Claude's `modelUsage` and cover all
>   models that worked. Before, they left out side calls (one search: 8 instead of 13,554 input tokens) and
>   were 0 after a stop at the dollar limit. Runs without side calls do not change. A token limit that was
>   set by the old counts may stop a run earlier.
> - Dollars do not change, neither metered nor the estimated ones of a subscription run: both are the total
>   that Claude itself reports. **They do rise where dollars are computed from the tokens:** in your own code,
>   or in the engine if Claude ever reports no total. A cap on such dollars can stop a run earlier.
> - New: `CliAgentResult.answered_by` is the exact id of the model that answered, `usage_by_model` has the
>   tokens and dollars per model; `ConsoleLLMClient` puts both in `response.metadata`. Codex names no model,
>   so there `answered_by` is `None`.
> - New: `CliAgentResult.allowance_windows` of a locked run has every allowance window that Claude reported,
>   with its reset time. In our real runs that was only the weekly one.
> - A locked run sets `DISABLE_UPDATES=1` and `CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC=1` for Claude.
> - New price rows: `gemini-nano-banana-3`, and for Codex `gpt-6.1-terra` and `gpt-6-luna`.
> - See [the guide](../ai_workflow_tools/README.md) for all of these.
>
> **v0.15.11 release delta.** Only the tools package changes behaviour. Engine `0.15.11`, tools `0.7.31`,
> and viewer `0.4.31` provide unique artifact identities; engine and viewer differ from 0.15.10 only in
> their version.
>
> - **New and off by default: a locked Claude run paid with an API key.** `paid_api_key=True` beside
>   `locked_subscription_run=True` needs `ANTHROPIC_API_KEY` and `cli_max_budget_usd`, and is booked as
>   metered spend. Nothing switches to it by itself. See
>   [its guide](../ai_workflow_tools/README.md#locked-subscription-run).
> - One machine can hold a token and an API key. A locked run no longer refuses because of a key in the
>   environment: it passes on only the credential it chose. The Claude allowance read leaves the key out
>   too.
> - **Behaviour change of ordinary Claude runs: with `subscription_mode=True`, the default, they no longer
>   see `ANTHROPIC_API_KEY`, `ANTHROPIC_AUTH_TOKEN`, `ANTHROPIC_BASE_URL` or the Bedrock, Vertex and
>   Foundry switches. A product that relied on one of them must now say `subscription_mode=False`.**
>   `ConsoleChatModel` has no such choice and is always on the subscription. Codex runs do not change.
> - `REFUSED_ENVIRONMENT` is gone from `cli_agents.subscription`.
> - Before this release the paid run was tested only with fakes and a made-up key. Later on 25 Dec 2026 real
>   haiku runs worked: the start report named the key, the cost was booked as metered spend, and the
>   dollar limit stopped a run. Their token counts were too low, see 0.15.12.
> - A locked run that reaches `cli_max_budget_usd` fails with the diagnostic category `budget`.
>
> **v0.15.10 release delta.** `engine-v0.15.9` was tagged and never published (one timing-sensitive test
> failed); never pin it. Only the tools package changes behaviour. Engine `0.15.10`, tools `0.7.30`,
> and viewer `0.4.30` provide unique artifact identities; engine and viewer differ from 0.15.8 only in
> their version. Coming from 0.15.5, read the 0.15.8 delta below as well.
>
> - **New and off by default: a subscription allowance check.** `check_subscription_allowance()` reads how
>   much of the Claude or Codex subscription is left, at most every 30 minutes, and refuses at 2% or less.
>   `ConsoleLLMClient`, `ConsoleChatModel` and `CliAgentRequest` do it before a run when you set
>   `allowance_floor`. The Codex read costs nothing; the Claude read is one small haiku call that is not in
>   the usage records. See [its guide](../ai_workflow_tools/README.md#allowance-check).
> - `locked_subscription_run` accepts `CLAUDE_CODE_OAUTH_TOKEN` (containers). With `allowance_floor` it
>   reads its own allowance event and makes no extra call. No real token was tried
>   before this release; on 25 Dec 2026 a locked run with a real one-year token worked in Property Deals.
> - Changed without a setting: a locked run no longer calls `claude auth status` first. Claude's own
>   start report still stops a run on an API key or a console login. A missing or refused sign-in now
>   fails in the run, with the diagnostic category `authentication`.
>
> **v0.15.8 release delta.** `engine-v0.15.6` and `engine-v0.15.7` were tagged and never published, so this
> delta is described from 0.15.5; never pin either of them. This release
> corrects many behaviours, so read it before you re-pin. Stored formats keep their versions. All three
> packages now require Python 3.11 or newer, which the code already needed. Engine `0.15.8`, tools
> `0.7.28`, and viewer `0.4.28` provide unique artifact identities, and tools and viewer change behaviour
> too.
>
> *Runs that now fail instead of going on:*
>
> - A `.human()` or `.wait()` capability that returns `rejected`, `failed` or `partial` fails its node.
>   `rejected` and `failed` win over a `pending` or `provisional` status inside the answer. Return
>   `accepted` for a real answer, with a `provisional` answer inside to go on with a guess.
> - An evaluator's fallback counts only when it returns `accepted`.
> - An evaluator that returns its own retry, retrace or replan decision needs that route declared:
>   `.evaluate(..., on_reject=Retry(...) / Retrace(...) / Replan(...))`.
> - An answer that the provider cut at its output limit is never accepted, even when it parses.
>   `StructuredLLMNode` and `LLMAgentPlanner` ask again, then fail. A custom client should set
>   `LLMResponse.stop_reason`; without it nothing is checked.
> - An authored flow whose `fallback` is unknown, denied, a planner or a flow author is refused.
> - A capability with the `raw_media_export` side effect needs `allow_raw_media_export=True` at every
>   kind of node, not only at `.step()`.
>
> *Runs that take another path:*
>
> - A node declared right after the durable wait that names it in `timeout_to` now also runs when the
>   person answers. If it must run only on a timeout, do not declare it directly after that wait. This
>   changes that workflow's definition digest: finish or restart runs paused on such a wait before you
>   upgrade, because they are refused afterwards.
> - A child workflow that runs out of its own time returns no output; before, its input came back. A
>   fanout over such a child drops the item.
> - The lane policies `queue`, `replay_process_all`, `run_latest`, `live_latest_only` and `coalesce`
>   really wait for the lane, and the wait counts against the run's time limit. In `coalesce` the newer
>   run stays and the older one fails. A queued step must not start another queued step on the same
>   lane from inside its handler. The default queue length is 1 (`max_queue_size`).
> - When one parallel item raises, the others are cancelled.
>
> *Waits, recovery and saved runs:*
>
> - **Not fixed by default, an option exists: a slow continuation can run twice.** A delivery owns its
>   wait for 300 seconds, and this is not renewed. You are exposed when your driver redelivers
>   `stalled()` waits and a continuation takes longer, if the run has no checkpoint store or the step is
>   marked safe to retry. Then set `with_wait_coordinator(..., lease_seconds=...)` above your longest
>   continuation. A crashed run becomes recoverable only after that time.
> - `continue_time_exhausted` accepts a run that was cut shortly before its limit, which is how ordinary
>   time-outs end, and the continued step gets its own input again.
> - A local pause after a finished durable wait can be resumed, a run that paused on a durable wait can
>   be closed with `run(..., terminal_status=...)`, and a run paused on the built-in clarification
>   capability can be resumed. After a crash between two waits, redelivery goes on with the second.
> - After an item gate refused work, `Retrace` with changed items starts a new round and `Replan` asks
>   the planner again, also when time ran out in between. Accepted plan tasks are kept.
> - A saved child run whose attempt limit was raised can be adopted, and a step that an evaluator sent
>   back still receives `retrace_provenance` after a crash.
> - **Going back to 0.15.5:** finish runs in which an evaluator sent back a gated fanout or plan first.
>   0.15.5 reads such a round as unfinished: it fails, or repeats the old plan. It also ignores a stored
>   `pending_retrace`. This was read in the 0.15.5 code, not run.
>
> *Run records and usage:*
>
> - `PromptCapturingLLMClient` records the usage of each call, so **those calls now count in the
>   budget**. Stop recording the same call with `record_usage_event`; `record_callable_usage(response)`
>   for the same response is ignored. A request without a call id reaches the wrapped client as a copy
>   with one.
> - An empty provider answer raises an error that carries its usage, so it counts in the budget too.
> - A successful run is no longer lost because of an untyped step after a CLI agent, a cancelled agent
>   call or half of a surrogate pair in a tool argument. Record files are written atomically. A run
>   paused while observation was off goes on without a record. The viewer opens runs of engine 0.12.0
>   to 0.12.4.
> - The `structured_llm_node_failed` warning, the final `StructuredOutputError` and the agent planner's
>   failure reason no longer quote the model's answer. Code that searched these texts must change.
> - Every retried capability can read the criticism in `context.metadata["criticism"]`.
>
> *Tools `0.7.28`:*
>
> - **New and off by default: `CliAgentRequest.locked_subscription_run`,** one `claude_p` question on the
>   Claude subscription without the machine's settings, plugins, MCP servers and environment, with
>   `json_schema` on the request and `tool_uses` and `weekly_utilization` on the result. See
>   [its guide](../ai_workflow_tools/README.md#locked-subscription-run). Know its limits:
>   - Two points are unproven. `isUsingOverage: true` was never seen, so it is an assumption that a paid
>     call reports it; and the check comes after the model has worked, so it detects a paid call and does
>     not prevent it. A run gives one report and is not checked again after it.
>   - A search that contains "@" is not stopped. Your code sees it in `tool_uses`, after it was sent.
>   - "Finished questions are not asked again" holds when you continue the paused run. A new
>     `engine.run()` asks everything again.
>   - Two real calls worked, one of them through the Python code (Claude Code 2.1.358 on a Mac).
> - `claude_p` reports thinking tokens as `reasoning_output_tokens`; before, it was always 0. Output
>   totals and cost figures do not change.
> - The `claude_p` MCP config file has its own name per run and is deleted afterwards. `codex_exec` gets
>   MCP `env` values through the child's environment. Code that calls `build_cli_agent_invocation` itself
>   must add `invocation.env` to that environment and delete `invocation.mcp_config_path` after the run.
>   Codex refuses one name with two values, and an unset name that starts with `OPENAI_` or `CODEX_`.
>   This was tested with a fake Codex only.
> - An API key or header value with a control character inside is refused; surrounding whitespace is
>   dropped. A tool result is sent to the model once, not twice.
> - `GeneratedVoiceAudio` is a frozen Pydantic model: build it with keyword arguments.
> - A Codex run that times out in a reused folder no longer returns the previous run's answer.
>
> *Model answers:* a code fence or a `<think>` tag inside a JSON string no longer cuts the answer, also
> when the JSON has a fence or text around it.
>
> *Carried from 0.15.6:* the byte-safety check that runs on every persisted progress revision, usage
> revision and checkpoint save walks exact builtin dicts, lists and tuples without probes they can never
> match. Accepted and refused values and every error message are unchanged.
>
> **v0.15.5 release delta.** This fix-forward release replaces `engine-v0.15.2`, `engine-v0.15.3`
> and `engine-v0.15.4`; none of them shipped, so never pin any of those tags. The 0.15.2 tag's
> annotation failed the release contract before any wheel was built. The 0.15.3 tagged suite failed
> two timing-sensitive test fixtures (process-timeout salvage and child-window settlement), which
> are now deterministic. The 0.15.4 tagged suite failed one cooperative-cancellation fixture whose
> step shared its deadline with the run fail-safe; that fixture and its suppression twin now use the
> capability's own window. None of those builds was published. Runtime code is the 0.15.2 source
> apart from the version strings, so 0.15.5 is the first release that carries the declared-loop
> step guard below. Engine `0.15.5`, tools `0.7.25`, and viewer `0.4.25` provide unique artifact
> identities.
>
> **v0.15.2 declared-loop step guard (R1114).** The graph step guard now covers a workflow's own
> declared loop budgets: bounded decision gates and evaluator retry/retrace/replan caps. A bounded
> loop longer than the old node-count guard now reaches its declared exhaustion route on a fresh
> run, in a child workflow and after a resume or Continue, instead of failing with `Recursion limit
> of N reached`. A loop no declared counter bounds keeps the old guard and still fails loudly. An
> explicit `recursion_limit`, validation, history, accounting and the public contract are
> unchanged; the companion versions change for release identity only.
>
> **v0.15.1 adoption re-entry correction (G1).** A saved recovery child that committed its own
> pause (a wait that asks, such as a collection door after an interrupted unit) and died before
> registering it is now adopted correctly: the successor re-enters that pause once, so the gate
> asks again under its own ordinary wait identity, and a real answer continues the unfinished work
> with accepted units kept. Before, the first Continue failed with a wait identity integrity
> error. Identity guards, history, accounting and the public contract are unchanged; the companion
> versions change for release identity only.
>
> **v0.15.0 latest-planner summary (G2) and explicit saved-run adoption (G1). This is a public
> result-contract change: a consumer adopts it only with its own migration and canaries.** Every
> planner visit row now states `NodeResult.plan_summary`: the committed plan's total and its six
> task-status counts (plus plan version/revision), or an explicit `None` when that visit committed
> no valid plan. Read progress through `result.node(planner_id)` — status/error first, then the
> summary; it is display data, never recovery authority, and reading it decodes no task body.
> `engine.saved_run_adoption_source(...)` and `engine.adopt_saved_run(...)` adopt ONE saved
> engine-v0.12.x time-recovery run (its saved `workflow_id`, original request/goal and exact
> `TimeExhaustionAmendment`) into current state, idempotently; the returned receipt is the first
> exposure of the successor's full handle, and the original `continue_time_exhausted` command
> keeps working afterwards. A recovery child that died before committing progress is adopted too:
> its unfinished node re-enters exactly as that child's first delivery would have, and an adopted
> command is control, never a gate's answer (an unfinished human gate asks again). A command whose
> source is itself a recovery child resolves its entry through the validated chain to the original
> registration. Adoption requires that no old-engine process serves that run while it commits. Snapshot schema `v0.15` and the portable formats are current-only.
>
> **v0.14.0 per-element planner/fanout values (S2). This is a public result-contract change: a
> consumer adopts it only with its own migration and canaries.** A planner's plan and a fanout's
> output are stored as per-element references: each task output or kept item is published once,
> and the visit's committed row (`NodeResult.aggregate`) names its elements by key
> (`"<planner>.<task>"`) or by input index. A downstream node, `read()`, `read_output()` and
> `export_full()` still see today's JSON, composed from the SELECTED visit's own elements; an
> ordinary value whose JSON merely equals an index stays ordinary. A branch passes its selected
> value on together with that value's producer (its row's `NodeResult.payload_source` names the
> visit, also when its `input_key` selected an earlier node), and a subworkflow keeps exactly its
> child's provenance. `read_item(node_id,
> key_or_index)` decodes one element without its siblings, and an element count is metadata (no
> decode). Gathering keeps compact rows once an item has crossed its gate, so completed bodies no
> longer accumulate across a fanout. Composing a whole aggregate (a whole read, an export, a replan
> payload) still decodes every element, by design. Snapshot schema `v0.15` and the portable formats
> are current-only: 0.13.x refuses them, and this release refuses 0.13.x machine state.
>
> **v0.13.0 reference-backed run state (S1). This is a public result-contract change: a consumer
> adopts it only with its own migration and canaries.** Every accepted value is admitted once
> (JSON-native data or a pydantic model's JSON projection) and published as a compact
> `ValueRef(digest, size)`; each selection is a fresh private decode, so a handler mutating its
> input can never rewrite accepted history. The initial input and every resume event are admitted
> before any handler sees them; an unsupported resume event (bytes, a tuple, a runtime object) is
> refused before the resumed node runs. Durable registration, cold recovery and compact results
> carry references and metadata only. A result reads its values by selection:
> `read(node_id, model=None)` (the latest recorded visit), `read_output(model=None)`, and the
> explicit lossless `export_full()`. `engine.bind_result(data)` reconnects a saved compact result
> to the exact record that committed it (delivery commit, durable pause registration or manifest
> revision) and refuses any other; a memory-only result's JSON has no owner and is refused.
> Each return also names its accepted inputs in `input_refs` (the run input, each node's latest
> selected input and each resumed node's admitted event), so binding, membership and portable
> export cover them even when an output does not echo its answer.
> Typed consumers declare `input_model=`; an untyped capability receives JSON data. Raw bytes and
> transport objects (`ImageInput`, `ExternalProcessRequest`) are refused as run data: persist an
> `EvidenceRef` or plain JSON and build transport objects at the call boundary.
>
> **Integrity timing (agreed R3).** Selected values are verified before use, and explicit
> export/import/adoption verifies every body it reads. An unselected damaged body can remain
> latent after a claim, but it is never accepted on use or on full verification. 0.12.x verified
> the whole retained history before claim; that eager timing is intentionally gone.
>
> Snapshot schema `v0.13` and the progress journal `compiled-progress-v3` are not readable by
> 0.12.x, and this release reads only current-line data. A local snapshot that moves between
> processes uses `snapshot.to_json()` (bodies inline, digest-checked on import); resuming it where
> the run has a durable value store keeps that store's owner, and a deliberate fork (full
> replacement goal) carries the accepted history it references into its own run.
>
> **v0.12.18 native memory correction.** Durable registration uses the committed state
> without building a discarded live snapshot. It validates and serializes one stored value
> at a time while preserving the exact registered text. Preflight releases that text before
> loading newer recovery state; a fresh wait verifies its stored values without constructing
> a second full machine. Registered results carry their full handle directly. Claim, revision,
> accounting, byte-safety and independent mutable-value checks remain in force. The complete
> wire, its assembly buffers, the largest value and full result still need memory. Producer
> measurements do not establish the fit of a particular retained audit or authorize its claim.
>
> **Explicit recovery policy.** The default remains three attempts; `max_resume_attempts=None`
> declares unbounded recovery without resetting counts or granting time, spend or consent.
> `amend_wait_recovery_policy` can widen an existing eligible registration through its full
> handle or exact existing time-recovery command. See [policy, adapter and upgrade semantics](docs/operations.md#explicit-recovery-attempt-policy).
>
> **v0.12.17 declared-node wall timing.** Paired compact trace intervals measure each
> declared node through before/after progress and its handler; separate progress intervals
> expose snapshot/persistence time. Task-local IDs join parallel calls, retries and nested
> workflows. The viewer uses closed whole-node intervals without adding overlapping tool
> or progress time. Failed, cancelled and suspended intervals count; incomplete starts do
> not claim a duration. These are inclusive wall measurements, not CPU attribution, and
> do not instrument an already running consumer. See [timing semantics](docs/observability-levels-feedback.md#node-and-persistence-timing).
>
> **v0.12.16 measured recovery lifetime correction.** Native-selected delivery checks
> authenticated compact usage facts before parsing accepted state for a strict refusal.
> A passing check is not execution authority: the registered entry still crosses its full
> typed seal and identity checks, then is released before latest-state restoration. Claimed
> resume releases the old wire string too; the executor restores only required fanout progress
> rather than rebuilding a third complete machine. Independent mutable values, full results,
> exact accounting consent and claim/revision fences are unchanged. Preflight still retains
> one integrity-checked wire string; latest state and fanout outputs still require memory.
> Synthetic producer proof is not real-run 8GiB fit, consent or consumer acceptance.
>
> **v0.12.15 explicit terminal-time continuation.** `continue_time_exhausted` verifies the
> original request and committed contained time failure, prepares one linked registration,
> and resumes only unfinished native work on the same run. Failed history and cumulative
> accounting remain intact. Neutral terminal-usage uncertainties are not invented calls;
> bounded unknown costs still require explicit exact consent. All profile readers must be
> upgraded before the first recovery registration; no rollback to0.12.14 afterward.
> See [the recovery/rollout contract](docs/operations.md#explicit-recovery-after-terminal-run-time-exhaustion).
>
> **v0.12.14 native isolation-proof CPU correction.** The recursive isolation proof
> resolves `BaseModel` only in its existing non-owned-model eligibility branch,
> not for every ordinary JSON value. All eligibility, byte/refusal, mutation,
> projection, digest and claim checks remain unchanged. Repeated producer phase
> measurements qualify this narrow improvement; they do not establish whole-audit
> time or memory fit. Plain-state proof and snapshot packing are unchanged.
>
> **v0.12.13 native mixed collection rounds.** `.plan(..., item_gate="accept_task")`
> freezes an ordered `PlanArtifact` once, then runs its selected registered capabilities under
> one shared concurrency bound. Explicit Continue restores that round and reuses only native
> accepted task results; it does not recompile, trust forged terminal statuses, or turn technical
> failures into successful work. Gap rounds retain original task/output/evidence associations.
> Flat tasks use existing native progress, claims, per-task execution requests and accounting;
> no new dispatcher, queue or store. Ordinary ungated `.plan` is unchanged. See the
> [collection and recovery contract](docs/operations.md#declare-acceptance-and-recovery-not-a-consumer-scheduler).
>
> **v0.12.12 owned native result publication.** File-backed terminalization retains the
> normalized defensive result directly until immutable publication, without an ephemeral deep
> copy or repeated full-result projection/hash. Only exact finite builtin JSON values reuse
> their owned projection; other values keep Pydantic's complete JSON conversion. Full-result
> recovery and forgery/claim/refusal checks are unchanged. The runtime JSON tree and defensive
> normalization still coexist with the typed result; cold decoding remains unchanged. Real
> whole-audit fit with additional co-resident state remains unproven.
>
> Strict JSON validation, outcome hashing and
> immutable publication stream ordinary builtin JSON trees without whole-result text/byte
> concatenation. Publication hashes the exact chunks written in one pass. Custom Python value
> types retain the former stdlib C encoder and its buffering cost so their JSON acceptance and
> refusal behavior cannot change. Full public results, order, digests, byte/claim fences and
> durable recovery remain unchanged. Model projections, defensive copies, cold decoding and
> individual giant strings still scale; synthetic cost evidence is not a whole-product fit claim.
>
> **v0.15 is a latest-only line.** The engine supports exactly one current contract: current code,
> current persisted schemas (snapshot `v0.15`, progress `compiled-progress-v3`, observation bundle
> meta v4, wait records `wait-v2`),
> current docs. There are no importers, adapters, migration shims, or dual readers — data written
> by older lines is REJECTED with an error naming the historical route: inspect it with its
> matching historical tag (including `engine-v0.11.5` for `wait-v1` records). In particular,
> v0.11.6 adopters start a new wait-coordinator namespace after settling or discarding pending
> `wait-v1` records under v0.11.5.
> Adoption is fresh: new consumers start on the current contract; existing consumers re-adopt the
> current surface rather than migrate state.
>
> **v0.12.12 native continuation source candidate.** Optional gated fanout commits validated items before
> the batch finishes; native private progress resumes only unfinished work through the existing
> durable claim owner. Supported `FileWaitCoordinator` composes a claim-fenced checkpoint store.
> Original numeric caps/known accounting persist; unknown capped history refuses retryably by
> default. Optional exact acknowledgement accepts uncertainty for one claimed delivery, retaining
> unknown history and the original limits; its availability is not consent or activation.
> Wrong-release delivery leaves old ordinary waits executable on their matching matrix. Explicit
> terminal-time recovery is a deliberate exception: its descriptor requires the new reader for
> the whole shared coordinator, with no rollback to0.12.14 after the first linked registration.
> See [same-run time amendment and rollout](docs/operations.md#explicit-recovery-after-terminal-run-time-exhaustion).
> Opaque nested
> suspension is still unsupported; equivalent sub-units are declared at top level. See
> [the supported storage, expression and upgrade recipe](docs/operations.md#native-accepted-work-continuation-source-candidate).
> This is deterministic producer proof, not consumer/provider acceptance or a released guarantee.
> Current matrix: engine `0.15.15`, tools `0.7.35`, viewer `0.4.35`; the companions change behaviour
> too (see the 0.15.15, 0.15.14, 0.15.13, 0.15.12, 0.15.11, 0.15.10 and 0.15.8 deltas above), and both require engine `>=0.15.0,<0.16`. Declared-node timing is retained. Every rebuilt wheel has a distinct version.
> This successor also recovers a committed delivery's full result or next full wait handle after
> a caller-save loss: redeliver the original handle AND exact event, without effect replay.
> In-flight duplicates still have no result. Outcomes are bound immutable values behind fresh
> file-waits-v3 control metadata; native progress is `compiled-progress-v3` from 0.14.0. Use a fresh private wait namespace;
> keep older waits on their matching release. See [the recovery contract](docs/operations.md#lost-delivery-response-or-application-save).
> Native recovery now materializes its current revision once and passes a validated typed
> snapshot internally, with a fresh compact revision/binding check before use. Equal-content
> output slots stay independently mutable; serialized public snapshots and stored formats are
> unchanged. The prior 0.12.9 correction improved generic large-state loading; whole-product fit
> is not claimed.
> This successor additionally projects native checkpoint bodies one full slot at a time through
> Pydantic. Standard typed answers no longer force every plain slot through a whole-snapshot
> Python projection; opaque serialization/access hooks retain the prior whole path and refusal
> ordering. Generic composed save-time and checkpoint-memory measurements improved; retained
> MageQA C completion, remaining-tail cost and whole-product memory fit remain UNPROVEN.
>
> **v0.12.4 released delta.** Tools recognizes bounded Claude quota/capacity failure diagnostics
> without retaining provider prose or inferring reset timestamps. Engine `0.12.4`, tools `0.7.3`,
> viewer `0.4.3` form the published baseline; its engine/viewer bumps changed release identity only.
>
> **v0.12.3 baseline delta.** Semantic repair applies only to parsing/validation of an answer,
> never transport/provider failure. Cancellation settles descendants inside the existing graph
> cleanup grace before sealing; unsettled writers yield an immutable `abandoned` incomplete
> prefix, and every post-seal write fails. Console failures retain bounded capture facts and
> recognized CLI progress (not proof of remote-provider acknowledgement). No reader/schema
> compatibility bridge, timeout increase or retrospective seal repair. Engine `0.12.3`, tools
> `0.7.2`, viewer `0.4.2` form the prior matrix. The viewer bump was release identity only:
> rebuilding under the new source epoch must not change wheel bytes under an old version.
>
> **v0.12.2 released delta.** Codex JSONL provider/turn failure records now produce one bounded,
> redacted diagnostic shared by the console and agent capability paths while completed turns retain
> honest usage and may supersede nonterminal notices. The release verifier rejects changed wheel
> bytes under an unchanged predecessor package version. Engine `0.12.2`, tools `0.7.1`, and viewer
> `0.4.1` form one coherent, distinguishable candidate matrix; the viewer change is release identity
> only.
>
> **v0.12.1 candidate delta.** `ObservationReader.iter_detail_bodies(...)` is the public,
> transport-neutral bulk hydration door for selected detail kinds. It validates the sealed detail
> stream once per pass, reconciles the parsed rows with sealed metadata at normal exhaustion,
> preserves persisted order and all envelope/body integrity checks, enforces an explicit per-body
> bound, never opens non-selected bodies, and retains at most one hydrated body. Yields are
> provisional until normal exhaustion, so consumers stage projections and publish or cache only
> after the loop completes without error. Writer and reader share one contract-owned detail-kind
> vocabulary and one value-store integrity implementation. Engine `0.12.1` is the only bumped
> package; tools `0.7.0` and viewer `0.4.0` remain unchanged.
>
> **v0.12.0 release delta.** Observation bundle v4 stores one canonical body per detail: small
> values remain inline and large values are referenced from a run-scoped SHA-256 value store.
> Trace, detail-envelope, usage, and artifact-manifest streams are sealed and finalized
> incrementally; `ObservationReader` owns bounded previews, exact body reads, manifest validation,
> and corruption refusal. The viewer uses compact records, fetches detail bodies only on demand,
> serves and exports artifacts through one manifest-identity owner, and emits portable static
> exports. There is no v3 reader or migration bridge. Engine `0.12.0`, tools `0.7.0`, and viewer
> `0.4.0` form one candidate matrix; products adopt only after immutable publication and their own
> post-release canaries.
>
> **v0.11.19 release delta.** This fix-forward release corrects the MageQA adoption handoff and
> adds a permanent guard against mixing a current package matrix with stale dynamic release
> identities. Source handoffs no longer duplicate commit, tag-object, artifact-hash, or test-count
> evidence that only exists after the source is committed and tagged; consumers derive those facts
> from the immutable `release-manifest.json` and `SHA256SUMS`. Runtime behavior is byte-identical to
> v0.11.18. Engine `0.11.19`, tools `0.6.10`, and viewer `0.3.12` provide unique artifact identities.
>
> **v0.11.18 release delta.** A child workflow's own finite `RuntimeLimits.timeout_s` now
> bounds the complete child invocation through both registered-workflow capabilities and declared
> subworkflow nodes. One shared breaker spans retries, publishes its shrinking remainder to nested
> async/process work, preserves completed sibling artifacts and invocation-local usage, and records
> configured/effective limits, ownership, elapsed time, and terminal truth. An already-tighter
> parent or run deadline keeps ownership; product soft targets remain descriptive and may differ
> across fanout items. Engine `0.11.18` carries the runtime change; tools `0.6.9` and viewer
> `0.3.11` are coherent release identities with no functional delta.
>
> **v0.11.17 release delta.** Codex CLI prompts are delivered exactly once through stdin using the
> CLI's `-` prompt marker, never as command-line arguments. This removes Linux `MAX_ARG_STRLEN`
> failures for legitimate large prompts without product-side files, wrappers, size branches, or
> truncation. The same assembly owner serves the agent capability and both console clients; image
> arguments remain ordered on argv and observation capture records the complete rendered prompt
> only when policy is `full`. If a child exits before consuming a large stdin payload, the shared
> process owner now preserves its return code and bounded stderr instead of replacing that truth
> with a late `BrokenPipeError` from writer settlement. The repository-owned, opt-in qualification
> command verifies protected prompt length/hash and emits sanitized exact-wheel evidence; it is
> fake-CLI tested in the normal tier. Engine `0.11.17` carries the process repair, tools `0.6.8`
> carries the stdin transport and qualification command, and viewer `0.3.10` provides the coherent
> release identity.
>
> **v0.11.14 release delta.** A grouped observation run whose sibling segment is damaged now fails
> loudly on every viewer door instead of silently falling back to a plausible single-segment page:
> a per-segment read failure is classified at the grouped-data owner, so known-incomplete evidence
> can no longer render as a complete-looking incident. The absence of a run still falls back and
> answers 404 exactly as before. Release evidence also binds harder: the manifest requires the test
> gate to be exactly `./test.sh unit`, requires smoke to invoke `smoke-installed` with a closed
> option grammar naming the three manifest wheels, and compares the smoked wheel bytes against the
> released artifacts. Smoke binding is interpreter-neutral, because an executable's basename never
> proved interpreter identity and rejected real published evidence. The verifier shipped inside a
> release directory no longer writes `__pycache__` into the closed inventory it validates, and
> `./test.sh` assigns a per-checkout Compose project so concurrent runs from independent checkouts
> cannot tear down each other's containers. Viewer `0.3.7` carries the corruption-honesty fix;
> tools `0.6.5` is a metadata-only companion with a unique wheel identity.
>
> **v0.11.13 release delta.** Release tags now have one machine-enforced source-only annotation
> derived from the tagged commit and coherent package matrix. Dynamic test, smoke, build, and wheel
> evidence exists only in the verified release directory, preventing the contradictory duplicate
> gate counts that made v0.11.12 unsuitable for adoption. Engine/runtime, provider, and viewer
> behavior is unchanged.
>
> **v0.11.12 release delta.** The repository test gate now runs from a clean tagged checkout
> without an operator-created `.env` and without raising the Docker Compose v2 floor. `test.sh`
> uses the real repository `.env` when present; otherwise it passes Compose a temporary empty
> file outside the checkout and removes it on exit. Engine/runtime behavior is unchanged.
> Tools `0.6.3` and viewer `0.3.5` are metadata-only companion releases with unique wheel
> identities for the coherent release bundle.
>
> **v0.11.11 release delta.** Durable-wait registration is now exposure-safe: deterministic
> identity is checked before coordinator commit, observation failures cannot hide an accepted
> handle, terminal-status hooks settle any unexposed registration, and cancellation while a
> resumed run registers its next wait leaves the outer wait terminally failed and the nested wait
> inert. Observation bundle meta advances to required schema v3 with explicit provider-evidence
> integrity; v3 is the only current reader/writer contract and v2 remains historical at
> `engine-v0.11.9`. Tools `0.6.2` hardens provider-error privacy, refusal/CLI failure truth, and
> cache-aware pricing on successful and failed calls. Viewer `0.3.4` reads v3 only, isolates
> corrupt siblings, and treats malformed runtime metrics as absent rather than inventing values.
>
> Release verification itself is hardened in this release: a bundle manifest is now rejected unless
> its two wheel builds ran in two different checkouts and its test/smoke evidence ran in a third.
> Reproducibility proven inside one reused checkout only shows that one working tree builds twice,
> never that the tagged source rebuilds independently, so that evidence shape is no longer
> accepted. `engine-v0.11.10` was cut with the runtime content above but its closeout produced
> exactly that false evidence; it was never published, never uploaded, and no consumer should pin
> it. It stays frozen as history and `engine-v0.11.11` supersedes it.
>
> **v0.11.9 release delta.** `ai-workflow-tools==0.6.0` adds one generic, optional
> OpenAI-compatible HTTP provider pack outside engine core. An explicit endpoint can drive text,
> images, structured tool turns, and the engine's existing agent loop against OpenAI, Ollama,
> vLLM, LM Studio, or a compatible server. The adapter inherits the engine invocation window,
> performs no hidden retry/fallback, preserves caller cancellation, normalizes cached/reasoning
> token subsets once, and keeps missing/malformed usage visibly unknown. The reusable conformance
> kit rejects five broken-adapter families. Real local Ollama qualification passed text, tools, a
> complete engine-agent tool round trip, multimodal input, timeout, usage truth, and concurrent
> invocation isolation. Engine runtime and viewer behavior are unchanged.
>
> **v0.11.8 release delta.** The optional browser-backed tools share one authenticated transport
> contract, reject missing remote credentials before HTTP, use explicit `reuse|fresh` image modes,
> preserve caller-owned idempotency across the only retryable response (`429`), and validate
> PNG/JPEG/WebP bytes plus closed freshness evidence before publication. The Anki consumer derives
> privacy-safe continuity/operation identities and publishes generated media through the engine's
> normal artifact boundary. The attended live gate passed: one two-reference generation, an
> exact-key cached replay with no new generation, and one complete Anki graph generation in the
> same continuity scope produced validated PNG artifacts and an `.apkg`. Structured provider
> failures retain only sanitized status/task/code/retry facts; outage guidance is HTTP-502-only.
>
> **v0.11.7 release delta.** All supported Claude/Codex CLI doors retain typed normalized token
> usage on success, provider failure, timeout, and caller cancellation. Codex structured JSONL uses
> the final cumulative `turn.completed`; cached input and reasoning output remain explicit subsets,
> so neither is double-counted. The engine's one usage door applies an injected, versioned
> public/proxy catalog or preserves Claude provider-reported notional, then persists the complete
> basis through result, snapshot/resume, bundle/group, and viewer. Missing/malformed usage or an
> unmatched rate remains typed unknown. Notional is API-equivalent subscription plan value, not
> billed spend and not a hard monetary stop.
>
> **v0.11.6 release delta.** A durable continuation is now bound to the complete
> `WaitHandle`, including its opaque registration-incarnation identity; a deterministic
> `wait_id` alone cannot deliver. If cancellation or a registration error is observed before
> the handle is exposed, the engine atomically settles only the registration attempt it owns.
> If an exact retry reused a registration that another caller may already hold, cancellation is
> loud rather than revoking that handle or claiming clean settlement. Exact crash retry still
> recovers the same accepted receipt. Redis/DB adapters must implement
> the v0.11.6 `WaitCoordinator` contract and pass the current distinct-instance conformance kit
> plus process-isolated transaction tests against the real store. The generic in-process kit
> cannot prove that participant state survives separate workers. Do not implement a new adapter
> against v0.11.5's delivery signatures.
>
> **v0.11.5 release delta.** `WaitHealth` gains REQUIRED current-state `failed` and
> `integrity_errors` counts (no defaults — adapters without the current health contract fail
> loudly, and a backend outage must raise rather than report zero); the conformance kit asserts
> the failed count through both producers, and the new `run_wait_integrity_conformance` helper
> proves adapter-specific corruption reporting. Releases now ship a closed
> `release-manifest-v2` bundle with command-derived test/smoke/two-build evidence and reproducible
> published-wheel identity. The release also finalizes caller-cancelled observation runs as
> `cancelled`, retaining artifacts from completed invocations before graph-state commit while
> re-raising the original `CancelledError`.
>
> **v0.11.4 release delta.** `RunExecutionRequest` gives callers a typed, invocation-local
> deadline for the complete graph. It narrows configured limits without mutating cached profiles,
> survives local suspend/resume, applies across retraces, and includes cancellation cleanup inside
> the declared wall time. Final status/error truth follows each node's latest attempt while every
> attempt remains visible in history. **v0.11.3 added** the explicit
> plan/machine/memory/model-profile binding contract, fan-out applies it per item, and subworkflows
> apply plan/machine cards while rejecting capability-only bindings. Retrace provenance is
> target-only: a retraced parent's provenance never reaches child-workflow invocations through
> either child door, while child-internal retrace keeps its own. Model-binding trace truth is
> invocation-local: `model_used` comes from the invocation's own usage events (bound fan-out items
> carry a deterministic `fanout_item_index`), never from shared-summary windows that concurrent
> siblings interleave — aggregate accounting is untouched. `ai-workflow-tools==0.5.1`
> also attaches staged images to `codex exec` through native `--image`; Claude keeps its separate
> path-scoped Read transport. A live two-image canary consumed both attachments in order and
> recorded exactly one engine usage event. The sealed behavior corpus is unchanged. **v0.11.2 was
> the corrective release over v0.11.1.** Planner retrace retains task outputs from
> earlier rounds when later work is merged, and successful tasks with no output no longer publish
> dangling output references. Public APIs and persisted schemas are unchanged. v0.11.1 introduced
> the runtime ownership decomposition: runtime compilation,
> node/scheduling, suspension/result, bundle, and viewer responsibilities have focused internal
> owners; public APIs and persisted schemas are unchanged. The annotated tag is the canonical
> source identity. Published wheel hashes live in the release bundle, not in the tag.

## Start Here

| Need | Read |
|---|---|
| Choose the correct package and first workflow | [`docs/getting-started.md`](docs/getting-started.md) |
| Understand the engine model and ownership boundaries | [`docs/concepts.md`](docs/concepts.md) |
| Operate runs, waits, observations, upgrades, and failures | [`docs/operations.md`](docs/operations.md) |
| Avoid common architecture and runtime misuse | [`docs/misuse-risks.md`](docs/misuse-risks.md) |
| Request a framework feature or report adoption feedback | [`docs/extension-lifecycle.md`](docs/extension-lifecycle.md) |
| Navigate all framework and consumer documentation | [`docs/README.md`](docs/README.md) |
| Run small executable examples | [`docs/examples/README.md`](docs/examples/README.md) |

Product adopters should then read exactly one delta guide:

- [MageQA](docs/mageqa-handoff.md)
- [GoPro](docs/gopro-handoff.md)
- [SlackAzzCovered](docs/slackazz-handoff.md)
- [Voice brain](docs/voice-brain-handoff.md)

## Install

Consumers download the complete published release directory, obtain the verifier scripts from
the tag (or another already trusted pin), verify the bundle before installation, and install only
the packages their product needs. Building from source is a producer operation, not consumer
verification. The exact producer and consumer commands are in
[`docs/operations.md`](docs/operations.md#release-artifacts-and-verification-v01211).
The required check before an install is
`python3 release_artifacts.py verify-bundle --dir /path/to/the/release/directory`.

The current versions are at the top of this page. The three packages of one release belong together:

| Package | Install when |
|---|---|
| `ai-workflow-engine` | Always. Core builder, executor, memory, waits, observation writer. |
| `ai-workflow-tools` | The product uses provider clients, CLI agents, the tool catalog, or media helpers. |
| `ai-workflow-viewer` | A developer or product service renders observation bundles. |

Record the engine tag, source commit, and wheel SHA-256 in the consumer repository. A tag already
consumed by another repository is frozen; fixes require a new tag.

## Minimal Workflow

```python
from pydantic import BaseModel
from ai_workflow_engine import WorkflowBuilder, WorkflowEngineBuilder

class Input(BaseModel):
    text: str

class Output(BaseModel):
    normalized: str

def normalize(_context, payload: Input) -> Output:
    return Output(normalized=" ".join(payload.text.split()))

builder = WorkflowEngineBuilder()
builder.register_capability(
    "normalize", normalize, kind="deterministic",
    input_model=Input, output_model=Output,
)
builder.register_workflow(WorkflowBuilder("normalize_text").step("normalize").build())
engine = builder.build()

result = await engine.run("normalize_text", Input(text="too   many spaces"))
assert result.status == "completed"
assert result.read_output() == {"normalized": "too many spaces"}  # accepted values are JSON data
assert result.read_output(model=Output).normalized == "too many spaces"  # typed read
```

This is the complete simple path. Do not add a product supervisor, node runner, retry loop, or
trace wrapper around it. More complex workflows opt into more engine facilities without changing
the execution door.

## Core Contract

1. **Declare the machine.** `WorkflowBuilder` creates serializable nodes and transitions.
2. **Register workers.** Capabilities declare schemas, kind, side effects, timeout, and cost class.
3. **Inject infrastructure.** Configuration, model clients, stores, coordinators, and sinks enter
   through builders/adapters; the engine never discovers product secrets.
4. **Run through the engine.** Use `engine.run`, `engine.resume` for local waits, or
   `engine.deliver_wait_event(complete_wait_handle, event)` for durable waits. Persist the complete
   handle; a bare deterministic `wait_id` cannot authorize a continuation.
5. **Read the result and observation bundle.** The result is the execution contract; observations
   explain it but never control it.

The same worker contract covers deterministic Python, API LLMs, local models, `claude -p`,
`codex exec`, browser/MCP agents, media tools, humans, and subworkflows. New modalities belong in
capabilities or optional tool packs, not in a second runtime.

## Configuration Rule

Application behavior belongs in YAML or typed application configuration. Environment variables are
deployment overrides and secret references, not the primary configuration language. Provider
credentials never belong in engine YAML, workflow state, prompts, traces, or observation bundles.

See [`getting-started.md`](docs/getting-started.md#configuration) for the supported precedence and a
minimal profile.

## Release Highlights

`engine-v0.11.0` made the line **latest-only**: strict versioned persisted contracts,
one strict viewer loader with typed status authority, a sealed current-contract oracle replacing
old-wheel equality, and removal of every compatibility fallback. The v0.12 line keeps
MachineSnapshot `schema_version="v0.11"`, advances observation bundle meta to v4, and keeps wait
records at `record_schema_version="wait-v2"` with required persisted registration-attempt
identity. Old persisted data fails loudly naming its historical tag. Earlier lines added, and
v0.12 preserves behaviorally except for the named observation contract break:

- an engine-owned, **enforced** execution window (soft work deadline, hard timeout, completion
  reserve, named limiting sources/clamps) intersecting task request, capability limit, remaining run
  budget, and parent window; a timed-out capability is a truthful **`partial`**, never a laundered
  `failed` or false-green success;
- truthful terminal **`partial`** planner tasks (error/output/artifacts preserved, never rewritten to
  `done`), propagated through fan-out, nested plans, resume, trace, bundles, and workflow status;
- declared interruptibility (`process` / `cooperative` / `none`) so the engine never claims to
  hard-stop an uninterruptible inline handler; CLI/console/external-process doors inherit the same
  soft/hard window and record work, terminate, and reap/result-settlement time (no hidden 600s); the
  shared process owner bounds stdin delivery and terminates the complete spawned process tree;
- typed retrace provenance delivered to the retraced capability and projected — with the execution
  window and timeout reason — at the node in the generic viewer;

and, from earlier releases:

- declared step, branch, evaluate/retrace/fallback, bounded fan-out, subworkflow, planner, and human
  nodes;
- `FlowArtifact` v1.5a for validated AI-authored step/branch/evaluate/fan-out machines over already
  registered capabilities;
- strict prompt files, per-node model and memory selection, replay, evidence/artifact references;
- metered versus subscription-notional cost accounting and cumulative budgets;
- typed normalized CLI token usage and versioned notional pricing: Claude provider totals remain
  provider-reported, Codex inclusive cache/reasoning counters are normalized once, and unknown
  usage/rates remain explicit rather than becoming fake zero;
- config-first observation bundles and the separate `ai_workflow_viewer` reader;
- local and durable waits, product-owned `WaitCoordinator` storage, at-least-once delivery with
  idempotent effects, and grouped observation segments;
- optional `correlation_id`, shown as Related-run ID, for finding separate runs belonging to one
  case without merging their execution identity.

Full built/deferred status is maintained only in
[`executable-workflow-engine-spec.md` section 13](../../docs/executable-workflow-engine-spec.md#13-status--exists-vs-intended-read-this-before-building-on-a-promise).

## Non-Negotiable Safety And Honesty

- Unknown capabilities, illegal transitions, unsafe state, denied side effects, malformed output,
  and exceeded budgets fail loudly.
- Raw bytes and rendered base64 media do not enter workflow state, memory, checkpoints, trace, or
  prompts. Use `ImageInput` for transport and `EvidenceRef`/artifacts for persistence.
- Memory and observability are inputs and records, never transition control.
- Subscription workers report notional or unknown cost; they are never represented as free API
  calls.
- Subscription notional is API-equivalent plan value, not billed spend and not a monetary hard
  stop. It never debits metered USD limits; call, token, worker, and execution-window limits remain
  the safety boundary.
- Durable delivery is **at-least-once with deduplication and idempotent effects**, never
  exactly-once.
- The engine never starts a hidden timer or daemon. Products deliver due/stalled events through the
  public wait door.

## Development And Verification

In this repository, run tests only through the root wrapper:

```bash
./test.sh unit -- --cov-fail-under=0 -q packages/ai_workflow_engine
```

Consumer repositories should add contract tests for their adapter, pin, provider factory,
state-status projection, and absence of a product orchestration loop. Product-specific checklists
are in the handoffs.

## Feedback

Do not patch a missing universal mechanic into product orchestration. Use the request lifecycle in
[`docs/extension-lifecycle.md`](docs/extension-lifecycle.md): document the named workload, prove the
current seam is insufficient, classify the owning layer, provide acceptance evidence, and keep the
product on a pinned release until a reviewed tag exists.
