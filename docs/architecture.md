# Architecture

**English** · [한국어](architecture.ko.md) · back to the [README](../README.md)

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="assets/architecture-dark.svg">
    <img src="assets/architecture-light.svg" alt="koda architecture: koda, koda chat and koda run put a request into one conversation per session. The agent loop asks the model for a reply and runs the tools it calls. A reply without a call is a stop, where four checks look at the result: an empty answer, a command that still runs, no tool used, and a verifier that reads the diff of two snapshots and koda's own log of the tool calls. The first that objects sends a note back into the same conversation. Every tool call passes limits, the deny gate, approval, the workspace sandbox and the masking of credentials. The prompt grows only at its end; when the window is nearly full, a memo, shortened old results and a record of the oldest part make room" width="860">
  </picture>
</p>

[A turn](#a-turn) · [The loop as Mermaid](#the-loop-as-mermaid) · [The context window](#the-context-window) · [How a change is judged](#how-a-change-is-judged) · [Components](#components)

One agent with one system prompt works in one conversation per session. It answers, investigates, edits and runs commands. There is a single agent because every hand-over to another one would lose what was read and done, and give the server a new prompt to read.

## A turn

A round asks the model for a reply and runs the tools it calls. Neighbouring calls of read-only tools run side by side, every other call alone and in the order written. In the TUI, what you send while the agent works reaches it before its next reply.

A reply without a tool call is a stop. The checks then look at the result in order, and the first that objects adds a note to the same conversation, where the agent goes on with everything it has read, changed and run.

| Check | Objects when | At most |
|---|---|---|
| empty | the answer has no text. If it stays empty, koda asks for the report alone, without tools | once |
| job | a command that outlived its time limit still runs. koda waits for it, up to 10 minutes, and hands over the result | 3 times |
| no tool | the turn used no tool, and a short model call finds that the request wanted work, or that the answer states facts of the workspace nobody has looked at | once |
| verifier | the turn changed or ran something, or should have, and the evidence shows a gap ([below](#how-a-change-is-judged)) | once |

A request may take 400 tool calls. When the same call, or the same round of up to six calls, keeps coming back with the same result, koda says so after the third time and refuses it after the fifth. An agent that still insists is asked for its answer.

## The loop as Mermaid

```mermaid
flowchart TD
    Q([request]) --> M["model<br/>system prompt + conversation"]
    M -- "tool calls" --> T["limits, deny gate, approval<br/>tool, sandbox<br/>output cut and masked"]
    T -- results --> M
    M -- "no call: a stop" --> K{"checks, in order<br/>empty · job · no tool · verifier"}
    K -- "note into the same conversation" --> M
    K -- "no objection left" --> D([answer])
```

## The context window

Each request to the model is the system prompt, the tool schemas and the conversation, and it only grows at its end, so a server with a prompt cache reads nothing twice. The system prompt is written once per conversation and sent unchanged, also after a restart. A new date, changed project rules or skills are told in a note.

Nothing is cut until the window is nearly full. At the default of 122,000 tokens that is at about 95,800, because 8,192 tokens stay free for the reply and 18,000 for the next step. Then koda makes room, in this order:

1. **Memo.** The agent gets one reply without tools to write down what it still needs: values, decisions, what is left to do. Everything is still in the server's cache at that moment, so this costs the writing and nothing else.
2. **Shortening by age.** Old tool results keep 4,096 characters down to 256, the older the fewer. The newest steps, up to 16,000 tokens, stay whole.
3. **Record.** When that is not enough, a record takes the place of everything but the newest steps: what you and the agent said, word for word, and each tool call as one line. Code writes it, not a model, so it costs no waiting and does not drift. In a very long session it gives up detail step by step. The system prompt is written anew at the same time.

The `recall` tool searches the whole conversation, shows an earlier step again (its first 6,000 characters) and finds requests and answers of past sessions in the same workspace. `/compact` makes the record at once.

When a server refuses a prompt as too long and names its window, koda takes that size and keeps to it until it exits. Without a number it first asks for a shorter reply and then assumes a smaller window.

The conversation itself is never cut. `.koda/sessions/<id>.jsonl` gets one line per message, when the message is complete and before its tools run; shortening and records are further lines. A killed koda therefore goes on where it stopped: calls without a result get one that says they were interrupted. One koda at a time works in a session, and a second window is told so.

## How a change is judged

koda takes a snapshot of the workspace before the first call of a turn that can change files, and another at the stop. The verifier reads the difference, the tool calls koda recorded with their output, and the last test, lint or build with its exit code and whether a file was edited after it. The agent's answer is passed along as a claim, not evidence, and the project rules go with the request.

Only the turn's own work counts. The edit tools note what they found in a file and what they left there. A file that you or another session changed meanwhile is left out, and one that both have touched is marked as such. For commands it counts what changed while they ran. Snapshots are trees in a private git store under `.koda/checkpoints`, so the project's own repository is not touched. New untracked files count, and so does a file git ignores when an edit tool changed it. Credential files, files over 10 MB and whatever lies in an ignored folder are named without their content, and secrets in the diff are masked.

The verdict is `pass`, `fail` or `unverified`. A `fail` has to name the unmet requirement and the evidence for it, and the agent may show that the objection is wrong instead of changing anything. Evidence that cannot settle the question, or a judge that cannot run, gives `unverified`, which blocks nothing. A turn that was asked for work, ran nothing and changed nothing fails without a model call; if a call was refused or the answer asks you something, it is `unverified`. After a person has declined a call, a fail is not sent back. An answer that has failed is marked in the conversation, so that the next request does not build on it.

When the turn used the screen tools, the tool log ends with a screen evidence block, and the verifier reads it before the agent's claims about the screen ([visual.md](visual.md)).

- The verdict itself is a model call on that evidence, not a guarantee.
- Pinned by tests such as `test_claim_without_any_tool_is_sent_back_once_then_fails`.

## Components

- **Loop.** [`agent/loop.py`](../src/koda/agent/loop.py) holds the rounds, the checks and the cuts; [`agent/run.py`](../src/koda/agent/run.py) puts an agent together for each turn. LangChain supplies the model client and the tool schemas.
- **Tool calls.** [`agent/calls.py`](../src/koda/agent/calls.py) takes every call the same way: argument names, limit, deny gate, approval, snapshot before the first change, tool, output. Each call gets exactly one result, and long output is cut with a way back to the whole.
- **Explorer.** `explore` hands a question to a read-only sub-agent with a conversation of its own, and only its summary comes back. At most 6 per request, with 30 calls each.
- **Slow commands.** A command that outlives its time limit is not killed. It goes on as a job that the `job` tool lists, reads, waits for or stops. All jobs end with koda ([`proc.py`](../src/koda/proc.py)).
- **Models.** One OpenAI-compatible client for every provider: a `ChatOpenAI` subclass that keeps `reasoning_content` and, for local servers and DeepSeek, sends it back with later calls. The model-name prefix picks a provider profile (base URL, reasoning style, structured-output method, API shape), and explicit environment variables win. The explorer thinks, and so does the agent on a local model, elsewhere with `REASONING_CODER=on`. The verifier, titles and other small judgements run with reasoning off at `temperature=0`.
- **Broken replies.** A reply cut by the output limit or with broken tool arguments goes back to the model, so half a file is never written. A dropped or overloaded connection repeats only that call: four times within half a minute, on a local server for up to four minutes, because it may have to load its model first.
- **Structured output.** The verifier's `{reasoning, missing, verdict}` and the other small judgements use `STRUCTURED_METHOD`: function calling on DeepSeek and unrecognized endpoints, `json_schema` on OpenAI, and grammar-constrained `json_schema` when you set it for llama.cpp. If it fails, the verifier falls back to a plain reply whose first line has to be `PASS` or `FAIL`; anything else is `unverified`.
- **Prompts.** The Markdown files in [`src/koda/prompts/`](../src/koda/prompts); `koda.md` is the agent. Code appends the skill list, the project part (workspace folder, system, git, rules from `AGENTS.md` or `CLAUDE.md`), the memory and the date, what changes least first. A new tool goes into [`tools/`](../src/koda/tools) and its `make_all_tools`, and is asked about unless it is listed in `SAFE_TOOLS`.
