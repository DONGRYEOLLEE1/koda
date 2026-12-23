# Architecture

**English** · [한국어](architecture.ko.md) · back to the [README](../README.md)

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="assets/architecture-dark.svg">
    <img src="assets/architecture-light.svg" alt="koda architecture: a router sends each request to answer, reader, investigator or the edit path; on the edit path one coder with write tools works in one conversation, then code checks for an empty answer and for no tool use, and a verifier judges the snapshot diff plus the recorded tool log; each check can send the coder back once; every agent node runs the same middleware chain of call order and tool-call limit, deny gate and approval, workspace confinement, and redaction" width="860">
  </picture>
</p>

[Routing](#routing-least-privilege-first) · [The graph as Mermaid](#the-graph-as-mermaid) · [Components](#components) · [How an edit is judged](#how-an-edit-is-judged)

## Routing: least privilege first

A router sends every request to `answer`, `read`, `inspect` or `edit`. General questions get no file tools, and only `edit` gets write tools and a verifier.

- 5-node LangGraph graph in [`agents/graph.py`](../src/koda/agents/graph.py): the router and four agents. When an agent is done, the turn ends.
- Tool-call limits from 5 (answer) to 120 (coder) in [`agents/specs.py`](../src/koda/agents/specs.py). At the limit the agent gets a last call without tools to write its answer, and the run ends. An agent that insists on one call whose result never changes ends the same way.
- Read paths skip verification.
- Measured at koda @ 6d242f2 on two read-only and general questions (5 runs each, same model): a median 9,969 input tokens per run, against 17,491 for opencode and 39,380 for Hermes Agent ([benchmarks](../benchmarks/README.md)).
- On the general question of that run (f1, same in 5/5 runs) the request that answers carried a system prompt of 892 characters and 2 tools, against 9,850 characters and 10 tools for opencode and 21,004 characters and 24 tools for Hermes Agent. That is the answering request only: koda also sends a router and a title request in that turn, 3,083 vs 11,946 vs 21,946 characters over the turn. Fewer tools offered, not a measure of quality.

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="assets/bench-query-cost-dark.svg">
    <img src="assets/bench-query-cost-light.svg" alt="Chart: median cost per run on read-only and general questions (tasks e1 and f1, 10 runs per tool, one-shot runs each in a new directory): koda $0.0015, opencode $0.0031 (2.5 times, paired), Hermes Agent $0.0050 (4.6 times). With every input token cached koda would not be cheaper than opencode; on edit tasks opencode is cheaper" width="860">
  </picture>
</p>

The cost gap on these questions depends on the provider cache. Each run used a new, randomly named directory. opencode's and Hermes' prompts carry per-run content (most likely the workspace path), so the provider cache reused only their first ~1.8k / ~2.6k tokens across runs, while koda's prompts, which held no path at that commit, were cached almost whole. If every input token were cached, koda would not be cheaper than opencode on these questions. On edit tasks opencode was cheaper. Conditions and the full table: [benchmarks/README.md](../benchmarks/README.md#results-run-main-20260930).

## The graph as Mermaid

The same graph as the diagram above. The checks and the verifier run inside the coder node.

```mermaid
flowchart TD
    Q([request]) --> R{router}
    R -- answer --> A[answer<br/>no file tools]
    R -- read --> RD[reader<br/>files + read-only shell]
    R -- "inspect<br/>(parse fallback)" --> I[investigator<br/>read-only shell]
    R -- edit --> C[coder<br/>write tools + shell]
    C --> K{"checks in code<br/>empty answer? no tool used?"}
    K -- "note, once per check" --> C
    K --> V{verifier<br/>snapshot diff + tool log}
    V -- "fail: note, once" --> C
    V -- "pass, unverified or a second fail" --> D([done])
    A --> D
    RD --> D
    I --> D
```

## Components

- **Graph.** A LangGraph `StateGraph` built per turn, async end to end. Multi-turn state is the session history injected each turn, with a record of what the previous turn really ran; there is no checkpointer.
- **One conversation per request.** An agent stops when a reply holds no tool call. [`agents/turn.py`](../src/koda/agents/turn.py) then runs the checks in order: empty answer, and for the coder also no tool used and the verifier. The first that objects adds a note to the same conversation and the agent goes on from there, once per check. An answer that is empty a second time gets one more call without tools, for the report alone.
- **Agents.** Each agent is a langchain 1.x `create_agent` built from an `AgentSpec` registry: answer, reader, investigator and coder, plus `explore`. Answer holds no file or shell tools, so concept questions never start a search loop. The coder does the whole edit itself: it looks, changes, checks and reports.
- **Helpers.** Reader, investigator and coder can delegate one read-only `explore` sub-agent per turn that returns only a summary. Before the verdict, a separate reviewer reads the diff when two or more workspace files changed or the diff exceeds 2,000 characters.
- **Models.** One OpenAI-compatible client for every provider: a `ChatOpenAI` subclass that keeps `reasoning_content` and, for local servers and DeepSeek, sends it back with the later calls of the same turn. The model-name prefix picks a provider profile (base URL, reasoning style, structured-output method, API shape), and explicit environment variables win. Router, verifier, reviewer and session titles run with reasoning off at `temperature=0`. Answer, reader, investigator and explore run with it on, at `REASONING_EFFORT`; so does the coder on a local model, and elsewhere with `REASONING_CODER=on`. Agents send no temperature to a local server and 0 to other providers unless `KODA_TEMPERATURE` is set. A reply may take up to `KODA_MAX_OUTPUT_TOKENS` (32,768), less when the prompt leaves less room or the model allows less.
- **Structured output.** Router `{route}` and verifier `{reasoning, missing, verdict}` use `STRUCTURED_METHOD`: function calling on DeepSeek and unrecognized endpoints, `json_schema` on OpenAI, and grammar-constrained `json_schema` when you set it for llama.cpp. If structured output fails, both fall back to a plain reply: the router takes the first word and picks `inspect` when it is unclear, and the verifier takes `PASS` or `FAIL` alone on the first non-empty line, a `FAIL` without a reason and anything else being `unverified`.
- **Middleware, outer to inner.** Around a model call: retry of a dropped or overloaded connection (that call only, up to 4 times over about half a minute) → history trim to the token budget → a guard that sends replies cut by the output limit or holding broken tool arguments back to the model. Around a tool call: argument names → call order (reads side by side, anything else in the order written) → tool-call limit → approval gate (deny list first) → output trim and redaction → errors handed to the model as text.
- **Prompts.** Agent instructions are the Markdown files in [`src/koda/prompts/`](../src/koda/prompts); code appends the context-budget note, the skill list, the project part (workspace folder, platform, whether it is a git repository, rules from `AGENTS.md` or `CLAUDE.md`), memory and today's date. Answer gets no skills and no project part. A new agent is an `AGENTS` entry in [`agents/specs.py`](../src/koda/agents/specs.py) and a `prompts/<name>.md`, plus the node or tool in `graph.py` that calls it.

## How an edit is judged

The verifier reads the diff between two snapshots of the workspace, taken when the coder started and when it stopped, and the tool calls the runtime actually recorded. Snapshots are trees in a private git store under `.koda/checkpoints`: new untracked files count, and so does a file git ignores when an edit tool changed it. Credential files, files over 10 MB and whatever lies in an ignored folder are left out; if an edit tool changed one, the verifier gets its name without the content. The project's own repository is not touched. What changed while no tool of the turn was running is your work or another session's, so it is not judged, and secrets in the diff are masked. The coder's own summary is passed in marked as a claim, not evidence, and the project rules go along with the request.

The verdict is `pass`, `fail` or `unverified`. A `fail` has to name the unmet requirement and the evidence for it. It goes back into the coder's conversation once, and the coder may show that the objection is wrong instead of changing anything. Evidence that cannot settle the question, or a judge that cannot run, gives `unverified`, which blocks nothing. A turn with no tool calls and no changes fails without an LLM call; if its calls were refused, or the answer only asks you something, it is `unverified`. After a person declined a call, a fail is not sent back. `koda run` exits 1 on a final fail and 3 on `unverified`.

When the turn used the screen tools, the tool log ends with a screen evidence block (render, parse and diff calls with their first lines, whether a baseline render preceded the first edit, and the last diff in full), and the verifier reads it before the coder's claims about the screen ([visual.md](visual.md)).

- Code: [`checkpoint.py`](../src/koda/checkpoint.py), [`agents/toollog.py`](../src/koda/agents/toollog.py), [`agents/verify.py`](../src/koda/agents/verify.py), [`prompts/verifier.md`](../src/koda/prompts/verifier.md).
- The verdict itself is a model call on that evidence, not a guarantee.
- Pinned by tests such as `test_claim_without_any_tool_is_sent_back_once_then_fails`.

One edit turn, from routing to verdict:

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="assets/turn-lifecycle-dark.svg">
    <img src="assets/turn-lifecycle-light.svg" alt="Timeline of one edit turn: the router classifies the request and the coder calls tools in a loop, in one conversation, while koda records every call in a tool log. koda takes a snapshot of the workspace when the coder starts and again before the verdict; the tool log and the snapshot diff are the evidence. With no tool call and no change the turn fails without an LLM call; otherwise one verifier call judges the evidence as pass, fail or unverified, treating the coder's answer as a claim, and a fail goes back into the same conversation once with what is missing" width="860">
  </picture>
</p>

In the benchmark's edit tasks (koda @ 6d242f2), koda's verifier passed 5 of the 7 failed edit runs, so `koda run` exited 0 on them (false success). Details: [benchmarks/README.md](../benchmarks/README.md#results-run-main-20260930).
