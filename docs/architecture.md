# Architecture

**English** · [한국어](architecture.ko.md) · back to the [README](../README.md)

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="assets/architecture-dark.svg">
    <img src="assets/architecture-light.svg" alt="koda runs tools in a single conversation. It checks the answer against the request and tool results, and checks changes against a pair of snapshots. A failed check can send the agent back to the same conversation." width="860">
  </picture>
</p>

[A turn](#a-turn) · [How a change is judged](#how-a-change-is-judged) · [The context window](#the-context-window) · [What koda keeps](#what-koda-keeps) · [Components](#components)

One agent with one system prompt answers, investigates, edits and runs commands. A session is one conversation with it in one folder, and a turn is one request and the work up to its answer. There is a single agent because every hand-over to another one would lose what was read and done, and give the server a new prompt to read.

The sections follow the picture from top to bottom. Its second row, what every tool call goes through, is explained in [safety.md](safety.md).

## A turn

1. Your request joins the conversation. From the second request on, koda tells the model the request number. Questions count too. Messages you send while work is in progress belong to the same request. A summary keeps the number of the current request.
2. The model replies. If the reply calls tools, koda runs them, adds the results to the conversation and asks for the next reply, as often as needed.
3. A reply without a tool call means that the agent thinks it is done. koda then checks the result, in the order of the table below.
4. The first check that objects adds a note to the same conversation, and the agent goes on with everything it has read, changed and run. When none objects any more, you get the answer and the turn is stored.

| Check | Objects when | At most |
|---|---|---|
| reasoning limit | a local server reports a normal stop after using up the automatic reasoning budget. If calls remain, koda asks the agent to go on with unfinished work or to write its answer again in full, allowing more reasoning when space permits. A thought far beyond the budget does not count, because some servers pass over it | once |
| empty | the answer has no text. If the next one is empty too, the turn ends without an answer and shows what was run | once |
| language | the answer has words in letters that neither you nor anything the agent has read uses, such as Chinese ones in an answer to a request in Korean. The agent decides whether they are meant | once |
| job | a command that outlived its time limit still runs or has ended unread, or one started in the background has failed. The agent gets what is known of it (**Slow commands** [below](#components)) | once |
| unsupported answer | after no calls or only inspection, a model finds that a requested action is missing. Where no tool has come back with anything, it also objects to claims about the workspace that nothing in the session supports. Once something was read it does not, because it gets only a part of that and sent right answers back | once |
| verifier | the turn has changed or run something, and the evidence shows a gap ([next section](#how-a-change-is-judged)) | once |

Code handles the first four checks. Separate model calls judge what the request means and whether the evidence supports the answer. If the provider cuts off a reply with a content filter, koda records `unverified` and skips the checks so it does not request the filtered reply again.

Adjacent reads can run in parallel, as can adjacent `delegate` calls. Other calls run in order. An `ask_user` call ends the batch. koda records any later calls in that reply as skipped and gives the model the user's answer before it chooses the next steps. Messages you send while the agent works join the same request. Messages sent during the final answer start the next one.

A tool call ID belongs to one reply. If the model reuses it, each result stays with its own call. The TUI keeps pending questions with their session when you switch away. It drops late worker messages from a finished turn. An old approval cannot authorize a new call.

A request may make 1,000 tool calls (`KODA_MAX_CALLS`), and each of its sub-agents as many. When ten calls in a row have brought back nothing but what was there before, no call that was already made runs again, and after ten more the agent is asked for its answer. So whoever waits for something outside, such as a CI run, waits in one command with `sleep`.

```mermaid
flowchart TD
    Q([request]) --> M["model<br/>system prompt + conversation"]
    M -- "tool calls" --> T["limits, deny gate, approval<br/>tool, sandbox<br/>output cut and masked"]
    T -- results --> M
    M -- "no call" --> K{"checks, in order<br/>reasoning · empty · language · job · evidence · verifier"}
    K -- "note into the same conversation" --> M
    K -- "no objection left" --> D([answer])
```

## How a change is judged

Before the first call that can change the workspace, koda takes a snapshot. This includes approved MCP calls even when approval is automatic. Only a tool that you have listed in `KODA_MCP_AUTO_APPROVE` and that its server marks as read-only (`readOnlyHint`) is left out. A snapshot can only restore local files. When the agent stops, koda takes a second snapshot for the verifier. The verifier has no tools and reads the following evidence.

- your request, what you have added during the work, and the answer it replies to,
- the earlier requests of the session with what became of them, because the rules laid down there still hold and "that function" points to them,
- the files the request names, as the agent has read them. What an earlier turn has read counts when the agent knows all of the file and it is still the same,
- the agent's answer, as a claim and not as evidence,
- every tool call as koda has recorded it: a line with its status and its exit code, and behind it, except for reads and edits, what was typed and what came back,
- the changed files and the difference between the two snapshots, with ten lines around each change,
- the project rules, and what koda remembers. The user's rules in there hold, but a command or a setting it speaks of may have changed since, and then what has run counts,
- what the agent has read and searched, in the room that all this leaves, the newest first. A table or a summary can only be held against its sources: without them the verifier never saw a wrong number in one.

koda reads the process exit code only from the header of a shell or `job` result, and the line gives it when it is not 0, even when the tool returned normally. That can be a failure or the wanted result, as of a search that should find nothing, and a later command can mask an earlier failure, so the verifier reads the output too. A command without an exit code remains inconclusive.

A screen comparison checks the PNG and DOM against the hashes in the capture metadata. If they disagree, render again under a new name. A capture from an older version without a DOM hash can show differences, but its DOM alone cannot prove equality.

A diff that fits is shown whole, also when the list of files is cut. When it is too long, the files that the edit tools were at come first and the others share the room that is left. Only when those are too many to look at each of them, as after a build or a script that has gone through hundreds of files, changed and renamed files go before new ones, koda takes some from both ends, and a note says how many are left out. What is cut is cut at a line, so that no half of a key stays unmasked. This affects the verifier's view only. Undo still uses the full snapshot.

The [verifier](../src/koda/agent/verify.py) checks what callers rely on, including names, return values and errors. Missing external tests or an unrequested check alone do not prevent a pass.

koda uses the prompt and response schema from 0.6.3 by default. It chooses whether to ask for a closer review of callers using only the Git diff that fits in the verifier's token budget. At least two existing files must each show a nonblank line removed or replaced within a diff hunk. Multiple edits to one file or additions alone do not qualify. This heuristic selects the prompt and schema. Meeting the threshold alone says nothing about whether a caller will break. Both paths use one model call per verdict.

In that closer review, changing a test expectation alone cannot justify breaking an existing call. The request may explicitly require an API change. The verifier reports compatibility risk alongside its verdict. `none` covers supported behavior or a purely hypothetical concern. `assumption` flags an unresolved choice that matters to a plausible caller. A reasonable assumption can still pass. `regression` means the evidence shows a concrete conflict with the contract. If the verifier reports both `regression` and `pass`, koda records `unverified` without asking again or sending the work back.

All of it together has 20,000 tokens, or half of a smaller window. What is short stays whole, and what is long is cut to one size: of the calls the newest keep their output, of the requests the newest their words, and of any other text the two ends stay.

What a turn has changed is what differs between its two snapshots. The edit tools, those of sub-agents too, note what they found in a file and what they left there, so a file that nobody else was at is known to be the agent's work. Whatever else differs a command of the turn may have changed, or you, or another session in the same folder. koda cannot tell which, so it marks these files, for the verifier and for `/undo`. Only when a turn has run nothing but edit tools, whatever else differs is certainly not its work and is left out. Folders without files are not in the list. Credential files, files over 10 MB and whatever lies in an ignored folder are named without their content, and secrets in the diff are masked. The snapshots lie in a git store of koda's own, so the project's repository is not touched. Without git there are none, and the verifier has only the tool log.

The verdict is `pass`, `fail` or `unverified`:

- `pass` means the evidence available to the verifier supports completion. It compares the requested behavior with the change and checks what the recorded commands actually exercised after the edit. A passing example alone says nothing about tests the verifier could not see.
- A `fail` has to name the unmet requirement and the evidence for it in `missing`. An empty `missing` changes `fail` to `unverified`. Only a supported `fail` can send the work back to the agent, at most once, while calls remain and nobody has declined a call in this turn. The agent can fix the problem or show why the objection is wrong. In the TUI the first answer stays, with a line below it that says what was missing.
- `unverified` means koda could not confirm the result. It keeps the answer and any changes. With a nonempty answer, `koda run` returns 3.
- A supported answer after inspection, including an explanation that the requested state already holds, needs no verdict. If the agent still claims missing work after a second chance, the result is `fail`. A claim that still lacks factual support or a reported obstacle gives `unverified`. When this check cannot run, because the server is busy or gives no answer in a set form, the answer stands without a verdict, unless the check before it has found work missing. If a call was refused and no tool has run, the result is also `unverified`. If others have run, the verifier judges by what they have shown.

koda marks failed answers in the conversation. Screen tool results also count as evidence ([visual.md](visual.md)). `KODA_VERIFY=false` skips the change verifier and the check after inspection. Answers without any result of a tool and interrupted replies are still checked. See [the turn tests](../tests/test_turn_integrity.py).

If a turn stops before its check finishes, the saved answer is unverified even when no files changed. If all edits failed and no other command, server action or undo ran, koda reports `unverified` even with the change verifier off.

## The context window

A model can read only so much text at once, its context window, and every request sends the whole conversation again. So the agent must not lose what it still needs, and the server should not have to read the same text twice.

Each request is the system prompt, the tool schemas and the conversation. It only grows at its end, so a server with a prompt cache reads nothing but what is new. The system prompt is written once per conversation and sent unchanged, also after a restart. When the date, the project rules, the skills, the memory or the model change, a note says so.

koda normally reserves the smaller of 26,000 tokens and a third of the window for the next reply and tool results. In a 122,000-token cloud window it starts making room above 96,000 tokens. With `PRIMARY=local`, it caps that reserve at the larger of 8,192 tokens and one fifth of the window. A 65,536-token local window can hold a prompt of 52,429 tokens before compaction. As space runs low, koda asks for a shorter reply first. When a reply is cut off for want of that space, the agent is told to write in smaller parts. If the next one is cut off too, koda makes room before it asks again, once until something has been written.

1. **Memo.** The agent gets one reply without tools to write down what it still needs: values, decisions, what is left to do. The question names the files that go out of sight and asks for a line on each, because a small model that was only asked for what it needs wrote down how it would judge them and not what it had found, and read them all again. What you have laid down is quoted letter by letter: in a memo of its own words a command `low` became `report low`, and from then on the agent followed the memo. Everything is still in the server's cache at that moment, so this costs the writing and nothing else. When little room is left and the model has a [limit for its thoughts](configuration.md), at most half of the reply may go into the thought. A new memo takes the place of the one before, unless the output limit has cut it: then the two stand side by side. A request can need more of a project than the window holds. It is read, cut away and read again then, so when nothing has changed since the last cut, the agent hears which files it has read once more, and that sub-agents read in windows of their own.
2. **Old results.** All but the newest steps, up to 24,000 tokens of them, or 12,000 where that is not enough, lose their thoughts, and their tool results keep 1,000 characters, the two ends. That counts only when it frees half of the room for the conversation, because the server then has to read the rest again.
3. **Summary.** Otherwise a summary takes the place of everything but the newest steps: your own words, one line on what koda has seen each request do, and the newest memo. It may take a quarter of the room, and as much again for the words of the request that is worked on, which stay whole. Where that is too little, the lines on what was done go first, then all but the two ends of long texts. Every request keeps its beginning and its number, by which the agent finds the rest, for as long as there is room for that, and a long paste leaves the others half of theirs. Whatever has to be left out is counted. A request you have taken back with `/undo` is marked. The system prompt is written anew at the same time.

The results of a single step can be more than the window on their own, such as 24 files read at once. When there is little else in the conversation, only they become shorter: to forget the little in front of them would win nothing, and it can be what nobody can look up again. Small results stay whole, and of the large ones as many as there is room for, because half a file is soon taken for all of it. The others keep their two ends, and a note tells the agent that it has not seen them yet. When there is much in front of them, they wait by their ends while the agent writes its memo.

All shares are shares of what the system prompt and the tool schemas leave, because these cannot be cut.

Nothing is lost by this, because the conversation on disk stays whole. The `recall` tool searches it, shows an earlier step again and also finds requests and answers of past sessions in the same folder. What is not in the one place it looks for in the other, and says so. `/compact` makes the memo and the summary at once and keeps only the last answer beside them; a short conversation stays as it is.

When a server refuses a prompt as too long, koda first asks for a shorter reply. Then it takes half of the refused size for the window of this request, and the refused size for those that follow until it exits. After the third refusal you get to read what the server says. koda tracks window limits, stream behavior and token estimates by endpoint, protocol and model ID. Switching to another server with the same model name starts a separate estimate. After compaction koda measures the new system prompt before sizing the summary.

## What koda keeps

What koda keeps about a workspace lies in `~/.koda/projects/<name>-<hash>/`, a folder of its own for each workspace. In the workspace itself `grep -r` would read the conversation back to the agent, and `git clean` would delete it. Only you can look into `~/.koda/projects`. Where the home folder cannot be written, as in some containers, koda uses `.koda/` in the workspace.

| In that folder | What it holds |
|---|---|
| `sessions/<id>.jsonl` | The conversation, one line per message, written when the message is complete and before its tools run |
| `sessions/<id>.json` | The title, and the request, answer and verdict of each turn |
| `sessions/<id>.lock` | The lock held while saving a change, running a turn or deleting the session |
| `agents/<id>/` | A conversation for each sub-agent of the session |
| `artifacts/<id>/` | Tool output that was cut, up to 2 MB each, with credentials masked |
| `checkpoints/` | The snapshots for the verifier and `/undo`, for a week |
| `undone/` | Files that `/undo` has replaced, for 60 days |
| `memory.md` | The memory of the project, shared by all worktrees of a repository |

When nobody has worked in a folder for 90 days, its `artifacts/`, `agents/` and `checkpoints/` go. The sessions, the memory and `undone/` stay.

When koda itself breaks, you read one line that says why. The traceback goes into `~/.koda/logs/error.log`, with credentials masked, and replaces the one before.

Rendered screens stay in the workspace under `.koda/renders/`. Sessions that an older koda left in `<workspace>/.koda/sessions/` move to the project store once you have agreed to them ([safety.md](safety.md#what-a-folder-brings)). When a folder was renamed or moved on the same disk, koda knows it by the number the disk has given it, and asks whether to go on with its sessions and its memory.

**A session** can go on after koda was killed, because every step is on disk before the next one begins. koda marks calls with no result as interrupted. You can use `/undo` on these turns too. It asks separately about edits made by the tools and other changes since the turn began. A turn holds the session lock until its outcome is stored. Another window cannot delete a locked session. Other sessions can keep working.

**Recovery.** koda skips an incomplete final record. If an entry is missing in the middle, later numbered entries keep their positions so references still point to the same steps. If koda warns that it could not recover part of the log, check the files and command results before continuing. Resuming a session does not restart a command that was running when koda stopped.

**Downgrading.** koda preserves unrecognized top-level fields in the session JSON when saving. Older versions can drop these fields. Before using an older version, close the session and copy its `.json` and `.jsonl` files together.

**The memory** is what the agent knows in the next session: short lines about you, in `~/.koda/memory/user.md` for all projects, and about this project. The agent adds one with the `remember` tool, and a review of the new turns adds what it has missed. A line about you always needs your own words as proof. How the project is tested and built belongs there too. All of it joins the system prompt when a conversation begins, and that of each sub-agent. Limits and commands: [features.md](features.md#memory).

## Components

- **Loop.** [`agent/loop.py`](../src/koda/agent/loop.py) holds the rounds, the checks and the cuts; [`agent/run.py`](../src/koda/agent/run.py) puts an agent together for each turn. LangChain supplies the model client and the tool schemas.
- **Tool calls.** [`agent/calls.py`](../src/koda/agent/calls.py) takes every call the same way: limit, arguments, deny gate, approval, snapshot before the first change, tool, output. Arguments a tool does not have, or of the wrong kind, are an error that names those it has; koda guesses none. Each call gets exactly one result. Over 12,000 characters (`KODA_MAX_TOOL_OUTPUT`), in a small window over a tenth of its tokens, it keeps its two ends and a way back to the whole.
- **Temporary files.** The main agent and each worker are instructed to create their own directory for checks with `mktemp -d` under `TMPDIR`, falling back to `/tmp` only when the variable is unset or empty. If creation fails, the command stops. Later commands quote the printed path so they use the same directory.
- **Explorer.** `explore` hands a question to a read-only sub-agent with a conversation of its own, and only its summary comes back. Commands of its shell that do more than read run without write access and network; where the system has no sandbox for that, koda asks ([safety.md](safety.md)).
- **Sub-agents.** With `delegate` the agent hands a piece of the work to a sub-agent that has the tools for files, commands, screens and MCP servers and a conversation of its own, and gets back its report, with what koda itself knows below it: how the work has ended, the number of calls, and the files the edit tools have changed. A report that was finished when you stopped the turn, or when koda was killed, is not lost: the next request begins with it. The agent decides when: for a list of bugs, the same change in many modules, parts that can be built apart. Up to four work side by side in the same folder (`KODA_AGENTS_AT_ONCE`), on a local server one after another, because two requests at once would each run at half the speed. The snapshot for `/undo` and the verifier is taken once, before the first change of any of them, and two never write or ask you at the same moment. What you say meanwhile reaches the agent and every sub-agent at work. With GPT-6 Luna, four long tasks scored 0.97 on average instead of 0.87 and took 17% less time with sub-agents one after another; side by side, the one with 42 bugs took 7 minutes instead of 22.
- **List of things to do.** For work with many steps the agent keeps a list with `todo_write`. You see it above the input line, and it survives when the conversation is shortened.
- **Slow commands.** A command that outlives its time limit, 60 seconds (`KODA_COMMAND_TIMEOUT`) unless the agent asks for more and 600 at most, is not killed. It goes on as a job that the `job` tool lists, reads, waits for or stops. When the agent answers while such a job still runs or has ended unread, or when a command started in the background has failed, the answer goes back once with what koda knows of it. The agent waits with `job` when it needs the result, and answers again when the command is meant to go on, like a server. What ends between two requests is told at the start of the next. When you stop a turn, the commands that have only become slow stop with it, and those that were started in the background or that an answer has left running go on. All jobs end with koda ([`proc.py`](../src/koda/proc.py)).
- **Connections.** A turn shares its [HTTP clients for model requests](../src/koda/connections.py) with its sub-agents. Parallel turns have separate clients even on the same event loop. Ending or cancelling one turn closes only its own clients.
- **Models.** Claude speaks Anthropic's own API ([`claude.py`](../src/koda/claude.py)): its thoughts go back as they came, and the cache is asked for at the end of the tools, of the system prompt and of the conversation. Every other provider gets one OpenAI-compatible client, a `ChatOpenAI` subclass that keeps the thoughts a server gives (`reasoning_content`) and sends them back with later calls. What koda has to know of a provider is one row of `PROVIDER_PROFILES` in [`config.py`](../src/koda/config.py): address, API shape, how an answer in a given form is asked for. The address picks the row, and the name of the model does where no address is given. A model comes in two variants: as you have set it, for the agent, the explorer and the sub-agents, and without thinking for titles and small judgements. The verdict is thought about a little where the provider gives an answer in a given form while the model thinks, on OpenAI and Anthropic, and elsewhere comes from the second variant. A request that is refused goes out again with less in it, first without its optional fields one after the other; what has helped holds for requests of its kind until koda ends.
- **Broken replies.** A reply cut by the output limit or with broken tool arguments goes back to the model, so half a file is never written. A dropped or overloaded connection, or a reply the server gave up on, repeats only that call: after 2, 4, 8, 16 and then every 30 seconds, or when the server asks for it, for five minutes (`KODA_RETRY_S`). The first failure and the waiting are shown, and Esc or Ctrl+C ends it. A reply that says the same thing over and over for 4,000 characters is broken off and asked for again, up to three times in a row.
- **Structured output.** The verifier normally returns `{reasoning, verdict, missing}`. Only the [closer review of callers](#how-a-change-is-judged) uses `{reasoning, risk, verdict, missing}`. An omitted `risk` defaults to `none` and an omitted `missing` to an empty string. For this and other structured replies koda uses `json_schema` on OpenAI, Anthropic and local servers, and function calling elsewhere. `STRUCTURED_METHOD` overrides the default. With `json_schema`, llama.cpp constrains the reply to fit the schema. If the verifier cannot run, koda records `unverified` and shows the server's explanation.
- **Prompts.** The Markdown files in [`src/koda/prompts/`](../src/koda/prompts); `koda.md` is the agent. Everything koda gives the model to read is in English, the descriptions and results of the tools too, whatever language you and your screen use, and the agent answers in the language of your request. Code appends the skill list, the project part (workspace folder, system, git, rules from `AGENTS.md` or `CLAUDE.md`), the memory and the date, what changes least first, and at the very end once more in which language to answer (`language.md`), because a small model slips into the language of its prompt. A new tool goes into [`tools/`](../src/koda/tools) and its `make_all_tools`, and is asked about unless it is listed in `SAFE_TOOLS`. When it cannot do its work it raises LangChain's `ToolException` with the reason: the status of the result says that a call has failed, and no code reads that from its words.
- **Words on the screen.** What koda itself says to you, from the label of a step to the help, stands in one file for each language, [`src/koda/words/`](../src/koda/words), and the code holds the keys. A new language is a new file with the same keys, and a test compares them. A text that is missing there comes from the English one. What both the model and you hear of, such as the reason why a command is stopped, has a text for each: the model's in `prompts/`, yours in these files ([`facts.py`](../src/koda/facts.py)).
