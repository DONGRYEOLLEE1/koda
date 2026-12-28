# Architecture

**English** · [한국어](architecture.ko.md) · back to the [README](../README.md)

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="assets/architecture-dark.svg">
    <img src="assets/architecture-light.svg" alt="koda architecture, from top to bottom. koda, koda chat and koda run put a request into one conversation per session. The agent loop asks the model for a reply and runs the tools it calls. When a reply calls none, six checks look at the result: an empty answer, another language, a command that still runs, work that has stopped short, no work behind the answer, and a verifier that reads the diff of two snapshots, koda's own log of the tool calls and the earlier requests. The first that objects sends a note back into the same conversation. Every tool call passes limits, the deny gate, approval, the workspace sandbox and the masking of credentials. The prompt grows only at its end; when the window is nearly full, a memo, shortened old results and a record of the oldest part make room. Conversations, snapshots and memory lie in the home folder, not in the workspace" width="860">
  </picture>
</p>

[A turn](#a-turn) · [How a change is judged](#how-a-change-is-judged) · [The context window](#the-context-window) · [What koda keeps](#what-koda-keeps) · [Components](#components)

One agent with one system prompt answers, investigates, edits and runs commands. A session is one conversation with it in one folder, and a turn is one request and the work up to its answer. There is a single agent because every hand-over to another one would lose what was read and done, and give the server a new prompt to read.

The sections follow the picture from top to bottom. Its second row, what every tool call goes through, is explained in [safety.md](safety.md).

## A turn

1. Your request joins the conversation.
2. The model replies. If the reply calls tools, koda runs them, adds the results to the conversation and asks for the next reply, as often as needed.
3. A reply without a tool call means that the agent thinks it is done. koda then checks the result, in the order of the table below.
4. The first check that objects adds a note to the same conversation, and the agent goes on with everything it has read, changed and run. When none objects any more, you get the answer and the turn is stored.

| Check | Objects when | At most |
|---|---|---|
| empty | the answer has no text. If it stays empty, koda asks for the report alone, without tools | once |
| language | you wrote in Korean and the answer is in Chinese or another language, which happens with Qwen models. Not when you ask about such a language | once |
| job | a command of the turn still runs, or a program started in the background has failed. koda waits and hands over the result (**Slow commands** [below](#components)) | 3 times |
| stopped short | the agent asks in words whether a command may run although koda asks that itself; its own list still has open items; or it says that it has not done the work and has changed nothing. Not when you have asked to be asked, or have said that it is enough | once each, the list twice |
| no work | no tool was used, although the request wanted work or the answer states facts of the workspace nobody has looked at. Or the agent has only read, and the answer says that work was done | once |
| verifier | the turn has changed or run something, or should have, and the evidence shows a gap ([next section](#how-a-change-is-judged)) | once |

The last two ask the model in a call of its own, the others are plain code. When you wrote in Korean, stray words of Chinese, Japanese, Russian, Vietnamese or Thai, and English ones that are no terms, in the answer and in what the agent said on its way are put into Korean at the very end by one more short call, and what it did not get right is asked for once more. A correction that would change anything else is dropped. Words in brackets or quotes, and words that you or a file have used, are meant and stay.

Neighbouring calls of read-only tools run side by side, every other call alone and in the order written. In the TUI, what you send while the agent works reaches it before its next reply and belongs to the same request.

A request may take 400 tool calls in a row that change nothing, and 2,000 in all. When the same call, or the same round of up to six calls, keeps coming back with the same result, koda says so after the third time and refuses it after the fifth. An agent that still insists is asked for its answer.

```mermaid
flowchart TD
    Q([request]) --> M["model<br/>system prompt + conversation"]
    M -- "tool calls" --> T["limits, deny gate, approval<br/>tool, sandbox<br/>output cut and masked"]
    T -- results --> M
    M -- "no call" --> K{"checks, in order<br/>empty · language · job · stopped short · no work · verifier"}
    K -- "note into the same conversation" --> M
    K -- "no objection left" --> D([answer])
```

## How a change is judged

koda takes a snapshot of the workspace before the first call of a turn that can change files, and another one when the agent stops. The verifier is a model call without tools that reads:

- the difference between the two snapshots, with twenty lines around each change as long as it is short enough,
- the tool calls as koda has recorded them, with their output,
- the last test, lint or build, with its exit code and whether a file was edited after it,
- the earlier requests of the session, because the rules laid down there still hold and "that function" or "go on" points to them. The first one has priority. Of a long text it gets the passages that speak of the work, and a request that was broken off comes with what it had changed until then,
- the files the request names and the turn has left as they were: "fix what is in BUGS.md" asks for what that file says,
- the project rules and what koda remembers of earlier conversations,
- the agent's answer, as a claim and not as evidence.

Only the turn's own work counts. The edit tools note what they found in a file and what they left there, and for commands koda counts what changed while they ran. A file that only you or another session has changed is left out, one that both have touched is marked as such. New files count, and so do empty folders, changed file modes and files git ignores when an edit tool changed them. Credential files, files over 10 MB and whatever lies in an ignored folder are named without their content, and secrets in the diff are masked. The snapshots lie in a git store of koda's own, so the project's repository is not touched.

The verdict is `pass`, `fail` or `unverified`:

- A `fail` has to name the unmet requirement and the evidence for it. It goes back to the agent once, and the agent may also show that the objection is wrong. After a person has declined a call of the turn it is not sent back.
- `unverified` means that the evidence cannot settle the question or that the judge could not run. It blocks nothing.
- A turn that was asked for work, ran nothing and changed nothing fails without a model call. If a call was refused, or the answer asks you something, it is `unverified`.

Names are compared by code. The verifier writes down what you have called a command, an address, a key or a file and what it is called now, and when a word stands in front that neither you nor the project has ever used, as in `report low` for your `low`, the work goes back even if the verifier had nothing to object.

Green tests prove little when they were changed along with the code. So koda names, below the answer, the tests from before the request in which lines were changed or taken out, and how many, also when a command did it. It counts and does not judge: whether the change was wanted is for you to see. Added lines, lines that only moved or are indented in another way, and files that only got another name do not count, and a file you have changed at the same time is left out.

An answer that has failed is marked in the conversation, so that the next request does not build on it. When the turn used the screen tools, the verifier reads their results before the agent's claims about the screen ([visual.md](visual.md)). The verdict itself is a model call, not a guarantee. Tests such as `test_claim_without_any_tool_is_sent_back_once_then_fails` pin this behaviour.

## The context window

A model can read only so much text at once, its context window, and every request sends the whole conversation again. So the agent must not lose what it still needs, and the server should not have to read the same text twice.

Each request is the system prompt, the tool schemas and the conversation. It only grows at its end, so a server with a prompt cache reads nothing but what is new. The system prompt is written once per conversation and sent unchanged, also after a restart. When the date, the project rules, the skills, the memory or the model change, a note says so.

While the agent works, nothing is cut until the window is nearly full. At the default of 122,000 tokens that is at about 95,800, because 8,192 stay free for the reply and 18,000 for the next step. Then koda makes room, in this order:

1. **Memo.** The agent gets one reply without tools to write down what it still needs: values, decisions, what is left to do. What you have laid down is quoted letter by letter: in a memo of its own words a command `low` became `report low`, and from then on the agent followed the memo. Everything is still in the server's cache at that moment, so this costs the writing and nothing else. When a long request has collected many memos, the agent puts them together in one. After three memos in a row without a change to the project koda tells it to finish one thing at a time and to stop opening files by the dozen.
2. **Shortening.** Old tool results keep between 4,096 and 256 characters, the older the fewer, and old thoughts keep their end. The newest steps stay whole, up to 16,000 tokens.
3. **Record.** When that is not enough, a record takes the place of everything but the newest steps. It lists in order what you and the agent said, word for word, and each tool call as one line with its outcome. Code writes it, not a model, so there is nothing to wait for and nothing is reworded. It may take a quarter of the room for the conversation, in small windows more. When it grows longer it gives up detail step by step: first thoughts and the single calls of finished requests, then koda's old answers, then all but the newest of its memos. Your own words go last, and the request that is worked on stays whole, also when the work was broken off in between. The system prompt is written anew at the same time.

Between two requests koda tidies up earlier. Once about 38,000 tokens are in use, the thoughts on finished requests go, and old results are shortened if that is not enough. It does so only when it frees enough to be worth it, because the server then has to read the rest again.

Nothing is lost by this, because the conversation on disk stays whole. The `recall` tool searches it, shows an earlier step again and also finds requests and answers of past sessions in the same folder. `/compact` makes the record at once.

When a server refuses a prompt as too long and names its window, koda takes that size and keeps to it until it exits. Without a number it first asks for a shorter reply and then assumes a smaller window.

## What koda keeps

What koda keeps about a workspace lies in `~/.koda/projects/<name>-<hash>/`, a folder of its own for each workspace. In the workspace itself `grep -r` would read the conversation back to the agent, and `git clean` would delete it. Only you can look into `~/.koda/projects`. Where the home folder cannot be written, as in some containers, koda uses `.koda/` in the workspace.

| In that folder | What it holds |
|---|---|
| `sessions/<id>.jsonl` | The conversation, one line per message, written when the message is complete and before its tools run |
| `sessions/<id>.json` | The title, and the request, answer and verdict of each turn |
| `artifacts/<id>/` | Tool output that was cut, up to 2 MB each, with credentials masked |
| `checkpoints/` | The snapshots for the verifier and `/undo`, up to 1 GB |
| `undone/` | Files that `/undo` has replaced: those of the last ten times, and any other for 60 days |
| `memory.md` | The memory of the project, shared by all worktrees of a repository |
| `commands.json` | How its tests, linters and builds are run, learnt from what has worked |
| `running/` | While koda is open: the commands in the background, for the next koda should this one be killed |

When nobody has worked in a folder for 90 days, its `artifacts/` and `checkpoints/` go. The sessions, the memory and `undone/` stay.

Only rendered screens stay in the workspace, in `.koda/renders/`. Sessions that an older koda left in `<workspace>/.koda/sessions/` can still be opened once you have agreed to them ([safety.md](safety.md#what-a-folder-brings)). A folder that is renamed or moved on the same disk keeps its store: koda recognises it by the numbers the disk has given it and its files.

**A session** can go on after koda was killed, because every step is on disk before the next one begins. A call without a result gets one that says it was interrupted. `/undo` takes such a turn back too, as far as the edit tools had changed files; what a command had changed is named and stays. One koda at a time works in a session, and a second window is told so.

**The memory** is what the agent knows in the next session: short lines about you, in `~/.koda/memory/user.md` for all projects, and about this project. The agent adds one with the `remember` tool, and a review of the new turns adds what it has missed. A line about you always needs your own words as proof. How the project is tested and built koda writes down by itself: when `./dev test` has failed and `PROFILE=lab ./dev test` has worked with no edit in between, the next session begins with the second one. All of it joins the system prompt when a conversation begins, and that of each sub-agent. Limits and commands: [features.md](features.md#memory).

## Components

- **Loop.** [`agent/loop.py`](../src/koda/agent/loop.py) holds the rounds, the checks and the cuts; [`agent/run.py`](../src/koda/agent/run.py) puts an agent together for each turn. LangChain supplies the model client and the tool schemas.
- **Tool calls.** [`agent/calls.py`](../src/koda/agent/calls.py) takes every call the same way: argument names, limit, deny gate, approval, snapshot before the first change, tool, output. Each call gets exactly one result, and long output is cut with a way back to the whole. The results of one reply share the room in the window, so ten files read at once come as shorter pages.
- **Explorer.** `explore` hands a question to a read-only sub-agent with a conversation of its own, and only its summary comes back. At most 6 per request, with 30 calls each. Commands of its shell that do more than read run without write access and network; where the system has no sandbox for that, koda asks ([safety.md](safety.md)).
- **Sub-agents.** With `delegate` the agent hands a piece of the work to a sub-agent that has the same tools and a conversation of its own, and gets back its report. The agent decides when: for a list of bugs, the same change in many modules, parts that can be built apart. Up to four work side by side in the same folder, on a local server one after another, because two requests at once would each run at half the speed. The snapshot for `/undo` and the verifier is taken once, before the first change of any of them, and two never write or ask you at the same moment. What you say meanwhile reaches the agent and every sub-agent at work. At most 40 per request. With GPT-6 Luna, four long tasks scored 0.97 on average instead of 0.87 and took 17% less time with sub-agents one after another; side by side, the one with 42 bugs took 7 minutes instead of 22.
- **List of things to do.** For work with many steps the agent keeps a list with `todo_write`. You see it above the input line, it survives when the conversation is shortened, and an answer that comes while something on it is open goes back once or twice.
- **Slow commands.** A command that outlives its time limit, 60 seconds unless the agent asks for more, is not killed. It goes on as a job that the `job` tool lists, reads, waits for or stops. When the agent answers while one still runs, koda waits for it, once per command and for 10 minutes at most (20 seconds when it only reads, like `tail -f`). It stops waiting earlier when the command has done nothing for a minute, or for a few seconds when it is a server that is up, which means that it takes connections and has said where, and when you say something. What koda has given up waiting for goes on, also when you stop a later request. Nobody waits for a program that the agent started in the background, unless it is a test run or a build. What ends between two requests is told to the agent at the start of the next. All jobs end with koda ([`proc.py`](../src/koda/proc.py)).
- **Models.** Claude speaks Anthropic's own API ([`claude.py`](../src/koda/claude.py)): its thoughts go back as they came, and the cache is asked for at the end of the tools, of the system prompt and of the conversation. Every other provider gets one OpenAI-compatible client, a `ChatOpenAI` subclass that keeps `reasoning_content` and, for local servers and DeepSeek, sends it back with later calls. The model-name prefix picks a provider profile (base URL, reasoning style, structured-output method, API shape), and explicit environment variables win. The explorer thinks, and so does the agent on a local model, elsewhere with `REASONING_CODER=on`. An effort of thinking that a model has no name for becomes the next higher one it has. The verifier, titles and other small judgements run with reasoning off at `temperature=0`.
- **Broken replies.** A reply cut by the output limit or with broken tool arguments goes back to the model, so half a file is never written. A dropped or overloaded connection, or a reply the server gave up on, repeats only that call: four times within half a minute, on a local server for up to four minutes, because it may have to load its model first. When the server has already answered in this request and cannot be reached any more, koda asks again every 15 seconds for up to half an hour, so that hours of work do not end because a laptop has lost its network for some minutes. The bar says so meanwhile, and Esc or Ctrl+C ends the waiting. A wrong address still fails within half a minute.
- **Structured output.** The verifier's `{reasoning, missing, verdict}` and the other small judgements use `STRUCTURED_METHOD`: function calling on DeepSeek and unrecognized endpoints, `json_schema` on OpenAI, and grammar-constrained `json_schema` when you set it for llama.cpp. If it fails, the verifier falls back to a plain reply whose first line has to be `PASS` or `FAIL`; anything else is `unverified`.
- **Prompts.** The Markdown files in [`src/koda/prompts/`](../src/koda/prompts); `koda.md` is the agent. Code appends the skill list, the project part (workspace folder, system, git, rules from `AGENTS.md` or `CLAUDE.md`), the memory and the date, what changes least first. A new tool goes into [`tools/`](../src/koda/tools) and its `make_all_tools`, and is asked about unless it is listed in `SAFE_TOOLS`.
