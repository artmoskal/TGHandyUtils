# AI Workflow Tools

Reusable tool libraries for `ai-workflow-engine`.

This package ships optional provider, CLI-agent, and media execution surfaces. They stay outside
engine core so wire protocols, provider SDKs, and CLI flag drift do not force core-engine changes.

## Package Role

`ai_workflow_engine` owns orchestration policy. This package owns reusable execution surfaces that
are provider- or CLI-specific:

- `claude -p` / `codex exec` argv and result-envelope details live here, not in core.
- **Prompts are always delivered on stdin, never in argv.** Every shipped flavor declares
  `prompt_delivery="stdin"`, and that is the only accepted value — there is no size threshold and no
  argv fallback. Prompt text in a command-line argument fails at process creation once it approaches
  the Linux per-argument limit (a legitimate 125,799-character prompt surfaced as
  `[Errno 7] Argument list too long` before the provider was ever called), and argv is readable by
  any process through `/proc/<pid>/cmdline`. For Codex the prompt positional is the documented `-`
  stdin marker; large prompts therefore need no prompt file, wrapper, or truncation at the product
  layer. Backpressure, timeout, cancellation, and process-tree cleanup stay with the engine's
  bounded process owner.
- CLI-agent episodes are still typed engine capabilities with side-effect gates, budgets, traces,
  timeouts, and usage events.
- Console LLM calls use the same `LLMCallable` socket as API clients, so structured nodes keep
  parse/repair, model binding, and cost accounting.
- Input and output evidence is fingerprinted and referenced; raw bytes stay out of workflow state.
- Subscription workers record `subscription_notional` or honest unknown cost instead of fake zero.

## What Is Shipped

- `CliAgentCapability`: one bounded CLI-agent episode as an engine capability.
- `ConsoleLLMClient`: an `LLMCallable` over a non-interactive CLI for plain text-in,
  structured/text-out calls.
- `OpenAICompatibleLLMClient`: one async `LLMCallable` for explicit OpenAI-compatible
  `/v1/chat/completions` endpoints, including OpenAI, Ollama, vLLM, and LM Studio.
- `OpenAICompatibleProviderConfig`: closed endpoint/model/provider/auth/timeout configuration;
  it reads no environment variables and has no implicit paid endpoint.
- `run_openai_compatible_provider_conformance`: reusable text/image/tool/usage/error/cancellation/
  concurrency checks for product adapters and endpoints.
- `CliAgentRequest`: prompt, workspace, MCP servers, allowed tools, `input_assets`, `images`,
  salvage globs, model/reasoning flags, timeout, and subscription-mode cost behavior.
- `McpServerConfig.env`: zero-trust MCP environment config passed through flavor assembly.
- `CliAgentResult`: parsed text/JSON, salvaged `EvidenceRef`s, `new_artifact_count`,
  `input_fingerprints`, token fields, return code, and stderr tail.
- Shipped flavors: `claude_p` (`claude -p`) and `codex_exec` (`codex exec`).

Failed Claude result envelopes expose recognized session/quota/capacity reasons through
`ConsoleCliError.provider_error_diagnostic.metadata()` with `provider="claude"` and
`category="quota_capacity_rate_limit"`; console `failure_kind` is `cap`. The shared agent path
projects the same diagnostic in capability metadata. Messages come from a fixed vocabulary;
provider prose, credentials, URLs, and displayed reset times are not retained in the diagnostic.
`reset_at` is explicitly `None`: a text-only clock message does not establish a resumable deadline.
Successful replies remain successful, and existing authentication, unknown failure, timeout,
cancellation, usage, and Codex semantics remain in force. This source change still needs the
normal tested, independently reviewed package release before consumer adoption.

Input and output provenance is fingerprinted, not stored as bytes. `input_assets` are materialized
under `inputs/` in the workspace by a product-provided loader; salvage finds configured output files
after the run and reports only refs plus counts.

## Install

From the monorepo:

```bash
pip install -e packages/ai_workflow_engine
pip install -e packages/ai_workflow_tools
```

Install the HTTP provider pack explicitly:

```bash
pip install "ai-workflow-tools[openai]"
```

The standalone release gate performs the same install in a clean virtual environment:

```bash
packages/ai_workflow_tools/scripts/standalone_test.sh
```

Day-to-day repo validation still uses Docker:

```bash
./test.sh unit -- packages/ai_workflow_tools/tests/ --cov-fail-under=0 -q
```

## CLI-Agent Quickstart

```python
from ai_workflow_engine import (
    EvidenceRef,
    SafetyPolicy,
    WorkflowBuilder,
    WorkflowEngineBuilder,
    WorkflowProfile,
)
from ai_workflow_tools.cli_agents import (
    CliAgentCapability,
    CliAgentRequest,
    McpServerConfig,
    claude_p,
)


def load_asset(ref: EvidenceRef) -> bytes:
    # Product code owns URI resolution. Bytes are staged into the workspace only at call time.
    return b"asset bytes"


browser_agent = CliAgentCapability(
    claude_p,
    name="run_browser_scenario",
    side_effects=["workspace_write"],
    asset_loader=load_asset,
)

workflow = (
    WorkflowBuilder("audit_site")
    .step("run_browser_scenario")
    .build()
)

engine = (
    WorkflowEngineBuilder()
    .register_capability_spec(browser_agent.spec, browser_agent)
    .register_workflow(
        workflow,
        profile=WorkflowProfile(
            workflow_type="audit_site",
            safety=SafetyPolicy(allowed_side_effects=["workspace_write"]),
        ),
    )
    .build()
)

result = await engine.run(
    "audit_site",
    CliAgentRequest(
        prompt="Inspect the subscription form and return JSON.",
        workspace_dir="/tmp/audit-site",
        mcp_servers=[
            McpServerConfig(
                name="browser",
                command="npx",
                args=["@modelcontextprotocol/server-puppeteer"],
                env={"BROWSER_CHANNEL": "chrome"},
            )
        ],
        allowed_tools=["mcp__browser__navigate", "mcp__browser__screenshot"],
        input_assets=[
            EvidenceRef(role="seed", uri="memory://site-map", media_type="text/plain")
        ],
        salvage_globs=["*.png", "session*.md"],
        subscription_mode=True,
    ),
)
agent_result = result.output
```

`subscription_mode=True` records `WorkflowUsageEvent.cost_class="subscription_notional"` and fills
typed normalized usage from Claude/Codex structured output. Claude's provider-reported total wins;
Codex counters are priced by the engine's versioned public/proxy catalog. If usage or a matching
rate is unavailable, `notional_pricing.source="unknown"` carries a closed reason instead of a fake
zero. This is API-equivalent plan value, not billed subscription spend.

Claude's token counts are the sum over all models in its `modelUsage`. Its `usage` covers only the
conversation itself: it leaves out side calls (`WebSearch` runs one, on Haiku) and is zero after a stop
at the dollar limit. It is used when `modelUsage` is missing or unusable.

`answered_by` in the result is the exact id of the model that answered, as Claude names it
(`claude-sonnet-5-6` for a request with `sonnet`), and `usage_by_model` has the tokens and dollars of
each model. `ConsoleLLMClient` puts both in `response.metadata`. `answered_by` is `None` when several
models worked and the counts do not single one out, and always for Codex: the event stream of
`codex exec` names no model (0.180.0).

In an ordinary `claude_p` run a non-empty `allowed_tools` is a permission, not a limit: other built-in
tools still exist, and those that need no permission still work. Only a locked subscription run makes
the list a limit.

### Locked subscription run

`locked_subscription_run=True` (`claude_p` only) runs a question on the Claude subscription without
this machine's settings, plugins, MCP servers and environment:

```python
result = await claude(context, CliAgentRequest(
    prompt=question,
    model="sonnet",
    timeout_s=420,
    allowed_tools=["WebSearch"],              # required; [] means no tools
    json_schema=answer_schema,                # optional; the answer is in result.output.parsed
    extra_argv=["--system-prompt", rules],    # also --append-system-prompt and --effort
    locked_subscription_run=True,
))
```

- To pay with an API key instead, add `paid_api_key=True, cli_max_budget_usd=0.50` and set
  `ANTHROPIC_API_KEY`. Everything else stays locked. The rules about overage and allowance do not
  apply, and the run is stopped unless Claude reports that key. The cost is booked as metered spend.
  At the dollar limit the run fails with the diagnostic category `budget`; the limit is checked after
  the model has worked, so the cost can end above it. Nothing switches to the paid way by itself.
  Tried for real on 25 Dec 2026 (Claude Code 2.1.358, haiku, a search with a schema and a run over its
  limit, each twice): Claude named `ANTHROPIC_API_KEY`, offered only the tools asked for, and sent no
  allowance event. A run with a limit of $0.0001 stopped at $0.0001 to $0.0004.
- One machine can hold both the token and the key: the run gets only the one it chose, and never
  `ANTHROPIC_AUTH_TOKEN`, `ANTHROPIC_BASE_URL` or a cloud switch.
- It uses the machine's Claude sign-in, or `CLAUDE_CODE_OAUTH_TOKEN` when that is set (containers).
  Without a sign-in, or with one that Claude refuses, it fails with
  `metadata["provider_error_diagnostic"]["category"] == "authentication"`. Seen on 2.1.358 with no
  sign-in and with a made-up token. A real one-year token worked in Property Deals on 25 Dec 2026.
- It is stopped at the start when Claude reports an API key as the sign-in, also a stored console
  login. That counts even if the token is set too, because the report then does not show which one
  pays: use a home folder without the console login.
- With `allowance_floor` the run makes no extra call. It reads its own allowance event by the rules of
  "Allowance check" below and fails when too little is left, even if the answer was already there. The
  reading is kept, so the next run within 30 minutes is refused before it starts.
- It is stopped when it has or calls another tool than asked for, or has an MCP server.
- It fails and gives no answer when it reports paid overage, or does not clearly say that it is off.
  Its usage is still recorded. `text` and `parsed` hold an answer only when the run is accepted.
- `tool_uses` holds the searches and what they returned. For `WebSearch` the output is one text: a list
  of links with title and address, then a summary written by Claude. It holds no text per page, so an
  amount in the summary is not tied to one address; `weekly_utilization` is the used part of the
  weekly limit (0.7 = 70%). `allowance_windows` has every window that Claude reported, with `name`
  ("weekly", "5-hour"), `used`, `left` and `resets_at`, the same type as in the reading of "Allowance
  check" below. It is empty in a paid run. **Do not count on a 5-hour window:** on 25 Dec 2026 Claude Code
  2.1.358 reported only the weekly one in three real events, and we never saw the other.
- The run sets `DISABLE_UPDATES=1` and `CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC=1` for Claude. Ordinary
  runs and the allowance check do not: they inherit what the machine sets.

**Photos in the question.** `images` puts photos into the question itself, before the prompt text, so
Claude sees them with no tools at all. That is the way for photos from strangers: a staged file needs
the `Read` tool.

```python
from ai_workflow_engine.transport_models import ImageInput

result = await claude(context, CliAgentRequest(
    prompt="What does the photo of the ad say about the memory?",
    images=[ImageInput(source="base64", media_type="image/jpeg", data=base64.b64encode(raw).decode())],
    allowed_tools=[], json_schema=answer_schema, timeout_s=120, locked_subscription_run=True,
))
```

- Only in a locked run of `claude_p`, on the subscription or with `paid_api_key`. Everything else about
  the run stays as above, and a run without photos is sent exactly as before.
- Limits, checked before the start: jpeg, png, webp or gif; 20 photos; 23,000,000 bytes per photo as
  base64 (17 MB as a file); 100,000,000 for all of them together. The types are
  [Anthropic's](https://platform.claude.com/docs/en/build-with-claude/vision). 20 is ours, because with
  more than 20 no side may be over 3,000 pixels; so is the total, under Anthropic's 128 MB per request.
- **Anthropic itself takes at most 10 MB per photo as base64 and 8,000 pixels per side. Above that we rely
  on Claude Code making the photo smaller before it sends it.** Its documentation does not say so. Seen on
  2.1.358 with photos of 12 and 22 MB as base64 and with a side of 9,856 pixels. A version that stops doing
  it gives a failed run, not a refusal before the start.
- A refusal names the photo by its position, counted from 1, and the reason, for example `photo 3: it is
  given as image/jpeg, but its bytes are image/webp`. It is a `ValidationError` where you build the request.
- The engine takes no photo as the input of a step. Build the request inside the step, from a path or an id.
- Records and errors hold no photo: the run's record has media type and size in bytes of each one.
- An order written in a photo is still text that Claude reads. Without tools it can only spoil the answer.
- Tried for real on 27 Dec 2026 (Claude Code 2.1.358, subscription, generated pictures): one photo in 1.4
  to 2 s, 12 photos of about 2.4 MB in 5 to 9 s, 20 photos of 88 MB as base64 in 12 s, one photo of 7.4 MB,
  one photo beside `WebSearch`, and a photo with a written order, which was reported and not followed.
  The 12 photos were about 40,000 tokens (Anthropic's page gives at most 4,784 for one) and took $0.16
  of the allowance with sonnet and $0.32 with opus, by Claude's own figure.
- **Not tested:** a container with the token, `paid_api_key` with photos, gif, and real photos.
- Memory for 12 such photos: about 230 MB in your process and 450 MB in Claude.

**The overage check detects a paid call; it does not prevent one.** The report comes when the model
has already worked, and its place varies: in one real run it came after the answer, in two after the
first tool call. One report is all a run gives, so a run that goes on after a "false" is not checked
again. `isUsingOverage: true` was never seen, so it is an assumption that a paid call reports it. To
prevent paid calls, switch overage off in the account.

Claude Code still tells the model the account's e-mail address. A search that contains it has already
been sent when your code can see it in `tool_uses`.

To check an answer yourself and ask once more with the reasons, put `.evaluate("check",
on_reject=Retry(1))` after the step and read `context.metadata["criticism"]` when you build the prompt.
`StructuredLLMNode` does not fit here: its console client has no tools and no lock.
`tests/test_analyzer_shape.py` shows this with four questions side by side, and how to continue after a
failure without asking the finished questions again. Mark accepted answers in a step after the
check, as it does: a fan-out's list can still hold an answer that stayed wrong after the repair try.

## Console Quickstart

Use `ConsoleLLMClient` when the job is a simple structured LLM call and does not need MCP tools,
workspace assets, or artifact salvage:

```python
from pydantic import BaseModel

from ai_workflow_engine import StructuredLLMNode, WEAK_MODEL_CLEANER
from ai_workflow_tools.cli_agents import ConsoleLLMClient, claude_p


class Verdict(BaseModel):
    status: str
    reason: str


node = StructuredLLMNode(
    name="report_verdict",
    config=object(),
    output_model=Verdict,
    prompt_template="Return a JSON verdict for: {summary}",
    input_variables=["summary"],
    llm=ConsoleLLMClient(claude_p),
    pre_parse=WEAK_MODEL_CLEANER,
)

verdict = await node.run({"summary": "all scenarios passed"})
```

`ConsoleLLMClient` accepts images: it writes them as files into a temporary working folder
that the agent reads and that is deleted when the call ends. It refuses tool-calling turns and
tool-result images before spawning a process. Use
`CliAgentCapability` when the episode needs tools, MCP, staged assets, or workspace artifacts.

## Subscription Sign-In And The Claude/Codex Switch

Written 25 Dec 2026 at Artem's request. Both console flavors run the vendor's command line, so
they use whatever sign-in that command line finds. The package adds none of its own.

**Where the sign-in comes from**

| Where the process runs | Claude (`claude_p`) | Codex (`codex_exec`) |
|---|---|---|
| macOS host, interactive user | Keychain, after `claude` sign-in. An ssh session may not see it | `~/.codex/auth.json`, after `codex login` |
| Linux container or pod, mounted folder | `/root/.claude/.credentials.json` plus `/root/.claude.json`, mounted from one shared folder | `/root/.codex/auth.json`, mounted the same way |
| Linux container or pod, token | `CLAUDE_CODE_OAUTH_TOKEN` from `claude setup-token`; locked runs accept it too | no token route used by us |
| Anywhere, API key (paid) | `ANTHROPIC_API_KEY`. Locked run: `paid_api_key=True`. Ordinary: `subscription_mode=False` | metered too; see below |

- MageQA uses the mounted folders for both (`docker-compose.yml`, `.infra-k8s/app.yaml` storage
  `claude-home` and `codex-home`). Property Deals uses the Claude token in its pod. The Telegram
  bot reads `CLAUDE_CODE_OAUTH_TOKEN` (`docker-compose.yml`).
- A host answer of "not signed in" says nothing about a container on that host: on 24 Dec 2026
  the Mac mini host said so over ssh while `/Users/ocl/.claude/.credentials.json` existed.
- Share one sign-in folder between containers, or use the token. Do not copy the credentials
  file: the copies may invalidate each other when the sign-in renews (not reproduced by us).
- A Claude run is paid only when the caller says so. With `subscription_mode=True` (the default)
  ordinary runs do not pass on `ANTHROPIC_API_KEY`, `ANTHROPIC_AUTH_TOKEN`, `ANTHROPIC_BASE_URL` or
  the Bedrock, Vertex and Foundry switches. With `subscription_mode=False` they inherit everything, and
  a key wins over a sign-in. `ConsoleChatModel` is always on the subscription. A key stored in the
  machine's own Claude settings or console login is not hidden: a locked run ignores the
  settings and refuses the console login. An API-key sign-in of Codex is metered too,
  and the command line does not report which one it used.
- `locked_subscription_run` accepts an interactive claude.ai sign-in, the token, or with
  `paid_api_key=True` the API key. It refuses Codex.
- A Codex run gives no paid-use signal that we read. A Claude stream says `isUsingOverage`, and the
  locked run stops on it. From a Codex run our code reads only a failure category such as "quota,
  rate, or capacity limit reached" (`cli_agents/usage.py`); the check below reads what is left before it. A product with a no-paid rule must
  keep any OpenAI API key out of the Codex environment itself; nothing in the package notices.
- Codex in a pod: the only route we know is a shared folder holding `auth.json`, as MageQA
  mounts it. On the Mac mini host `codex login status` says "Logged in using ChatGPT"
  (24 Dec 2026). Signing in from inside a pod is untested by us.
- Property Deals (Artem, 25 Dec 2026: "should work BOTH with claude and codex and easily
  switchable"): it takes both routes. Claude by token. Codex by its own login in its own volume
  (`CODEX_HOME=/data/codex`, device-code login by Artem; Infra's ruling, because Codex renews
  `auth.json` and the file should not be shared). A switch there re-asks every saved verdict,
  because the saved verdicts carry the model.
- MageQA signs in by folder (its lead, 25 Dec 2026): storage `claude-home` mounted at `/root/.claude`
  with `.credentials.json`, and `/root/.claude.json` projected from an input. The sign-in was made
  inside the container on 23 Dec 2026, and the last proven real run is from that day. Sharing that
  folder with a second pod is untried and not planned: they would share the lock file, and the renewed
  sign-in of one may invalidate the other's. New services use the one-year token, which worked in two
  pods on 25 Dec 2026.

**The switch**

The two flavors are one class, so a product switches with one config value:

```python
from ai_workflow_tools.cli_agents import ConsoleLLMClient, claude_p, codex_exec

FLAVORS = {"claude-p": claude_p, "codex-exec": codex_exec}
llm = ConsoleLLMClient(FLAVORS[settings.model_route], subscription_mode=True)
```

Paid, by API key: `ConsoleLLMClient(claude_p, subscription_mode=False, cli_max_budget_usd=0.50)`, or
`paid_api_key=True` on a locked run. This is always a separate choice and never a fallback.

Use these route names in every product. The Telegram bot already does: each model role is a
name in its config, and `claude-p`, `codex-exec` and `chatgpt-web` pick the client
(`services/llm_factory.py`, `register_llm_backend`). MageQA's browser agent has its own value,
`MAGEQA_BROWSER_EXECUTOR=claude_cli|codex_cli`. Codex needs `extra_argv=("--skip-git-repo-check",)`
when it runs in a temporary folder.

### Allowance check

`check_subscription_allowance` says how much of the subscription is left and refuses when it is too
little. The switches do the same before each run:

```python
from ai_workflow_tools.cli_agents import (
    CliAgentRequest, ConsoleChatModel, ConsoleLLMClient, check_subscription_allowance, claude_p, codex_exec,
)

reading = await check_subscription_allowance(codex_exec)          # floor=0.02, max_age_s=1800
reading.windows[0].name, reading.windows[0].left                  # ("weekly", 0.05)

llm = ConsoleLLMClient(codex_exec, allowance_floor=0.02)          # raises AllowanceError
chat = ConsoleChatModel(claude_p, allowance_floor=0.02)           # raises AllowanceError
request = CliAgentRequest(prompt=question, allowance_floor=0.02)  # result "failed", pre_spawn_denial
```

- `AllowanceExhausted` has `route`, `window`, `left` and `resets_at` (Unix seconds); the last three are
  `None` when the provider refuses without naming a window. A `CliAgentCapability` result carries the
  same in `metadata["allowance_error"]`, with the class name as `kind`. `AllowanceUnknown` means
  that the figure could not be read: a failed read never counts as "enough left". `AllowanceError`
  is the base of both. The switches are off by default (`None`).
- A reading is kept for 30 minutes per process and route, or until one of its windows resets. A
  refusal is kept as well, so after a manual reset pass `max_age_s=0` once or wait. `floor=0`
  still refuses when nothing is left.
- **Codex is free to ask**: `codex app-server`, about a second, no model call. **Claude's check is a
  real tiny call** (haiku unless you name a model), at most one every 30 minutes, because Claude
  says its figure only during a call. That call is not in the workflow's usage records. It loads none
  of the machine's settings, hooks, plugins or MCP servers, as in a locked run.
- **A check at the start cannot stop a run that crosses the limit on its way.** The Codex account
  holds paid credits (`extras["hasCredits"]`), and nobody has tested whether a run past 100% spends them.
- Claude may also report `usageScopes`: limits that belong to some models only (Fable has one).
  `claimed` is the scope of the model that was called, and it refuses when it is at its limit. `others`
  are limits of other models: they never refuse, the reading just carries them. A reading with a
  `claimed` scope is not kept, because it would answer for other models too.
- So the default haiku call does not see the limit of a model with its own scope, and neither do the
  switches: Claude itself then refuses the run. To ask for such a model, pass
  `check_subscription_allowance(claude_p, model="fable", max_age_s=0)`; without `max_age_s=0` a kept
  reading of another model may answer.
- The command has ended before the check returns. Codex needs a writable `CODEX_HOME` even for the
  check, and one Codex at a time per folder: it renews `auth.json` there.
- Read for real on 25 Dec 2026: Codex 0.180.0, 0.177.4 and 0.169.0, Claude Code 2.1.358. Not tried with
  `CLAUDE_CODE_OAUTH_TOKEN` or on other versions. The Claude check needs a build that knows
  `--safe-mode` and the other isolating flags. An answer of another shape is `AllowanceUnknown`.

### Codex: web search and tools

- Web search is `web_search = "disabled" | "cached" | "indexed" | "live"` in the Codex config, per run
  `extra_argv=["-c", 'web_search="live"']`. `codex exec` has no `--search` flag of its own.
- `ConsoleLLMClient(codex_exec)` sets nothing, so the documented default applies, which is cached
  search and not "off". Pass `-c web_search="disabled"` to turn it off.
- Property Deals made a real model call through `ConsoleLLMClient(codex_exec)` on 25 Dec 2026. It says
  nothing about web search.
- Documented but unproven: a `web_search` item of `codex exec --json` has `query`, `action` (a search
  with its queries, or an opened page with its `url`) and, "when available", `results`. The Codex
  source leaves the shape of `results` open, so nothing promises the page address or text of each
  result. Our code does not read these items: `tool_uses` stays empty for Codex. One real call has to
  show what arrives.
- On 0.177.4 `ConsoleLLMClient(codex_exec)` still offers the model a command shell (`exec_command`,
  `write_stdin`) and `view_image`. For untrusted prompt text pass `extra_argv=["--disable", "shell_tool",
  "--disable", "unified_exec", "--disable", "view_image"]`. Property Deals saw them disappear against a
  stand-in server. The names belong to that Codex build, and this is not a default.

## OpenAI-Compatible Provider

Products resolve secrets and deployment configuration, then inject the configured client through
their one provider door. The adapter does not read environment variables, retry, fall back to
another provider, or invent missing usage.

```python
from pydantic import SecretStr

from ai_workflow_tools.providers.openai_compatible import (
    ApiKeyAuth,
    NoAuth,
    OpenAICompatibleLLMClient,
    OpenAICompatibleProviderConfig,
)

openai_client = OpenAICompatibleLLMClient(
    OpenAICompatibleProviderConfig(
        base_url="https://api.openai.com/v1",
        model="product-approved-model",
        provider="openai",
        auth=ApiKeyAuth(api_key=SecretStr(product_secret)),
        timeout_s=60.0,
    )
)

ollama_client = OpenAICompatibleLLMClient(
    OpenAICompatibleProviderConfig(
        base_url="http://127.0.0.1:11434/v1",
        model="local-model-name",
        provider="ollama",
        auth=NoAuth(),
        timeout_s=120.0,
    )
)
```

Both clients implement the engine's `LLMCallable` and support simple or multi-turn text, input
images, tool definitions, structured tool calls, and tool-result turns. The engine owns the agent
loop, usage ledger, pricing policy, budgets, and retry decisions. The configured timeout is a total
wall-clock bound for the provider exchange and can only narrow the active engine invocation window.
Caller cancellation propagates unchanged; `401`, `429`, redirects, provider errors, malformed
output, and missing usage stay typed and visible. The adapter never follows or retries them.

OpenAI-style prompt totals include cached input, and completion totals include reasoning output.
The adapter normalizes those subsets once. If an endpoint omits or malforms usage, cost remains
typed unknown rather than `$0`. Local endpoints should normally use a provider label with no
configured rate unless the product has an explicit internal pricing policy.

Run the reusable conformance kit against the client a product actually composes:

```python
from ai_workflow_tools.testing import run_openai_compatible_provider_conformance

await run_openai_compatible_provider_conformance(make_client)
```

Tools `0.7.3` is the `engine-v0.12.4` candidate and adds the Claude quota diagnostic above.
The coherent release matrix is engine `0.12.4`, tools `0.7.3`, viewer `0.4.3`;
engine/viewer changes from the `0.12.3/0.7.2/0.4.2` baseline are release identity only.
It retains the engine requirement `>=0.12.3,<0.13`. Do not re-pin before the exact reviewed
release directory is published and independently verified.

Tools `0.7.2` belongs to the `engine-v0.12.3` baseline, requiring engine `>=0.12.3,<0.13`.
Console failures preserve bounded process capture facts and recognized CLI event/count/timing
diagnostics through engine error details; raw stdout, result bodies and private identifiers are
not copied. CLI started events are not provider acknowledgements. Do not adopt before the exact
reviewed release verifies. No timeout increase or automatic transport repair is introduced.

Tools `0.7.1` adds bounded, redacted Codex JSONL failure diagnostics shared by console and agent
capability callers, targets `ai-workflow-engine>=0.12.0,<0.13`, and belongs to the
published `engine-v0.12.2` matrix.

Tools `0.7.0` carries the provider and CLI behavior of `0.6.10` unchanged and belongs to the
`engine-v0.12.0` release matrix.

The v0.6.4 release carries the v0.6.3 provider behavior unchanged under the corrected source-only
release-evidence contract.

The v0.6.3 release carries the v0.6.2 behavior unchanged and gives the clean-checkout operational
release a unique wheel identity. It targets `ai-workflow-engine>=0.11.12,<0.12`.

The v0.6.2 release carried the v0.6.1 behavior unchanged and only re-pinned the engine floor to
`ai-workflow-engine>=0.11.11,<0.12`, because `engine-v0.11.10` was never published.

The v0.6.1 corrective release retains the v0.6.0 provider pack and additionally makes refusal and
content-filter responses typed failures with retained usage, recognizes Claude semantic errors
even when the CLI exits zero, and prevents browser-provider secrets or URLs from surviving in an
exception cause/context chain. The v0.6.0 provider pack was qualified against a local Ollama
OpenAI endpoint with
`ministral-3:8b-instruct-2512-q4_K_M` for text/tools and `qwen2.5vl:3b` for images. Text, structured
tools, a full engine-agent tool round trip, multimodal input, timeout, usage truth, and concurrent
identity isolation passed. Ollama may retain multiple large models simultaneously; capacity tests
should unload unrelated models rather than treating host memory pressure as adapter retry policy.

## Verification

The default tools tests are hermetic and fake-backed. `tests/fake_cli.py` covers the shipped
envelope, artifact, sleep/timeout, result-file, and garbage-output modes. The OpenAI-compatible
suite adds a real loopback HTTP server, five deliberately broken client negatives, malformed and
oversized response attacks, provider-status/error privacy checks, engine-window timeout, forced
cancellation, concurrency, and a public engine-agent tool round trip. The gated Ollama integration
suite is additional endpoint evidence, not a replacement for those attack tests.
