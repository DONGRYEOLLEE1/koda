# Features

**English** · [한국어](features.ko.md) · back to the [README](../README.md)

[TUI and sessions](#tui-and-sessions) · [Tools](#tools) · [MCP](#mcp) · [Memory](#memory) · [Context window](#context-window) · [Providers](#providers) · [Tracing (Langfuse)](#tracing-langfuse)

koda works in the folder you start it in: you write what you want, and its agent reads, edits and runs commands there until it is done. `koda` opens the TUI, `koda chat` works line by line in the terminal, and `koda run "…"` does one request. How the agent works inside is in [architecture.md](architecture.md).

## TUI and sessions

- A left panel lists sessions with their state: at work (spinner), needs you `◐`, failed `✗`, an answer you have not seen `●`, left unfinished `◌`, idle `○`. `Ctrl+B` goes there, to the session that needs you if there is one: `Enter` opens, `n` new, `d` delete, `Esc` back to the input box, `Ctrl+B` closes the list. In a window of less than 100 columns the list comes up with `Ctrl+B` and goes by itself.
- Sessions run in parallel, each on its own worker: start a task, open another session and keep going. A background session keeps working, notifies you when done and holds its questions until you open it.
- The first screen says which koda this is, what folder it works in, whether it asks before it changes anything, and what was left unfinished there. Open such a session and say "go on".
- The input box stays open while the agent works. What you send reaches it at its next step and belongs to the same request; what comes while the final answer is being written starts the next one. If the work is stopped or fails, everything that has no answer yet goes back into the box, the request itself included.
- Approval: a card between the conversation and the input box, not a window. It shows the command, or the change as the file will get it: with the numbers of the lines, the lines around, and what is another word inside of a line, also when a whole file is written anew. You are not asked about an edit that cannot be made, and only the change you have seen is made: when the file has changed meanwhile, the agent reads it again and asks anew. The possible answers are: this once, no, a command that you change yourself in the card before it runs, or for the rest of the session (with what that covers). The no is number 2 on every card. Choose with `↑↓` or the number and press `Enter`, or click. The numbers work on every keyboard, also on one with digits of its own; `y`, `a`, `s`, `e` and `n` work too, and `Esc` says no at once. Anything else you write is the answer in your own words: nothing runs, and the agent reads it right away. Whether it was a yes is for the agent to judge, and then it asks again. A card waits until it is answered and comes up only after you stop typing. What stood in the input box before is no answer to it.
- The agent can ask you something with the same card (`ask_user`), when only you can decide and it would build the wrong thing without knowing: two to four options with what comes of each, your own words, or skip. When the question is what something should look like, the options stand side by side as pictures. Once the agent asks, koda skips all later tool calls in that same reply. The agent can choose them again after it receives your answer.
- Status line: model · whether koda asks · git branch · MCP tool count · context gauge. After a yes for the rest of the session it says what koda does not ask about any more. The gauge compares the tokens the server counted last with the window of the model in use, also while a turn runs; `/context` breaks them down. When another session waits for an answer, that stands here instead of the branch and the tool count.
- `/` completes commands, `@` completes workspace paths, and `Ctrl+P` finds a command by what it does. `PgUp` and `PgDn` turn the pages of the conversation, `Home` and `End` go to its beginning and its end. A long session shows its newest requests, and `PgUp` at the top brings back earlier ones. Whoever reads further up stays there, also when the answer is complete, and the line above the input box says that there is new text below. `Tab` goes to a card that waits, so that half a sentence in the input box can stay there, and further up through all that can be unfolded. `Enter` opens it, `Esc` comes back. `Ctrl+C` stops the running turn; a second press within 2 s quits. `Ctrl+Q` quits, and asks for a second press while a turn runs. `Esc` pressed twice only stops the turn. Shortcuts with `Ctrl` go by the place of the key, so they work with a Korean or Russian keyboard too, in every terminal that tells the place. A turn that is stopped or fails is stored with what it really ran, and the next turn is told. When the answer was out already and only its check was stopped, the answer stays and counts as unverified.
- `/undo` shows what the edit tools changed in the last turn, asks, and takes it back. Use it again to move to the previous turn. Files that a command of the turn has changed, or you or another session meanwhile, are a question of their own: koda can't tell these apart, and they stay unless you say yes. Asked in words ("undo that", "the one before was better"), the agent takes back what its edit tools changed with its `undo` tool. It is told what else has changed, and takes that back as well when your words mean all of the request. It can also bring everything back again. What an undo replaces is not deleted but moved to a folder, and stays there for 60 days. The conversation keeps a line with what went back and where that folder is. Files changed since the turn stay as they are. A partial undo lists the restored and remaining files separately, including after a restart. The next `/undo` still moves to the previous turn. The content of a `.env`, of very large files and of folders that git ignores is never recorded: these stay where the turn has put them, and koda says where they were. Of a file's mode only whether it can be executed is taken back. A folder that is empty after an undo goes, unless it was empty before the turn too. A turn can be taken back for a week. When it can't, koda says why, and `/undo skip` goes on to the turn before it.
- What the agent says while it works stays where it was said, and a line marks where the answer begins. A change stands inline in color, and one of more than 12 lines folds into its title when you send the next request. Below an answer one line says how the request ended, how long it took and what the check says; the reasons open with a click. A session you open again shows all of this. The way to the answer is folded for all but the last two requests. Tool steps fold into single lines, during a long turn in groups of 40; `reasoning_content` from DeepSeek or vLLM shows as thinking lines.
- A command that takes longer than a second shows the last five lines it has printed, until it is over.
- Pictures the agent renders or looks at, and those that MCP servers return, are drawn small below the step in Ghostty and kitty. A click, or `Ctrl+O` for the newest, opens one large beside the conversation: `←→` turn to the others, `Enter` opens the original in the viewer of your system, `Esc` closes it, and while you look at the newest it follows what the agent draws next. Other terminals show a line with the name, and a click opens the original. What is a picture is told by its first bytes, never by its name.
- Sessions lie in [koda's own folder](architecture.md#what-koda-keeps), not in the workspace, and are written while the agent works. So one that was killed goes on where it stopped: `--continue` (`-c`) opens the last one, `--resume <id>` or `/resume` any other. The model writes the title after the first real turn.
- Commands: `/help` `/status` `/context` `/model` `/mcp` `/resume` `/rename` `/clear` `/compact` `/undo` `/memory` `/remember` `/thinking` `/theme` `/lang` `/exit`.
- When the output of `koda run` goes to a file or a pipe, or `koda chat` gets its requests from one, koda asks the model for no session title. The list then shows the first request, until you go on with the session in a terminal. Existing titles, verification and session recovery still work.
- `koda run` returns 0 for a nonempty answer with a passing verdict or no verdict, 1 for a failed verdict or empty answer, 2 for a setup or runtime error, 3 for `unverified` and 130 if you interrupt it. A filtered reply can return 3 even if the agent only read files.
- `koda chat` also supports `/undo`, `/compact`, `/memory` and `/remember`. Both commands stream Markdown in a terminal and write completed replies to a pipe or file. Piped input to `koda chat` runs in order. An error or interruption stops the batch with 2 or 130. Otherwise a failure takes precedence over an unverified answer, then success.

Full guide: [tui.md](tui.md) (Korean).

## Tools

The model decides what to call; code enforces gates, caps and the sandbox.

| | Tools |
|---|---|
| No approval | `read_file` (line numbers, ranges) · `list_files` and `search_text` (text or regex, glob), which leave out what `.gitignore` names · `explore` · `delegate` · `todo_write` · `ask_user` · `job` · `recall` · `remember` · `read_artifact` · `skill` · `analyze_image` · `parse_screen` · `render_page` · `screen_diff` |
| Approval | `write_file` · `edit_file` · `multi_edit` · `patch_file` · `delete_path` · `undo` · `run_command` (commands that only print are not asked about) · MCP tools |

- Edits use a temporary file and `os.replace` to preserve encoding, stray bytes, BOM, line endings and file mode. If koda guesses the encoding incorrectly, `read_file` can specify it. `multi_edit` applies every edit or none.
- To overwrite a nonempty file, `write_file` requires the agent to have read or written the whole current version. A read in the same reply is too late. For a smaller change, `edit_file` replaces matching text. `patch_file` checks the starting line. A line that was cut at 2,000 characters it replaces only once the rest was read or the whole line stands in `expected_head`. A line with a masked secret counts as read, so a key can be taken out of the code. koda never records the content of a `.env` and of other files with credentials. There it refuses a call that would drop such a line along with others. Only a `patch_file` that begins at the line can change or remove it. The mask itself is never written into a file: koda refuses it and says how to change that line or the parts around it.
- koda locks the path while it rechecks the file and applies an edit or undo. Concurrent koda sessions sharing the same store can see a conflict and try again. Approval does not hold the lock. Editors and shell commands outside koda's file tools can still write at the same time.
- `search_text` takes text or a regular expression and globs such as `*.{ts,tsx}` or `src/**/*.ts`. `rg` does the search, or `git grep` where that is not installed. It gives up after 20 seconds and says so.
- A command gets 60 seconds unless the agent asks for more, 600 at most. A pipe fails when any of its commands does. One that prints more than 64 MB is stopped. One that takes longer is not killed: it goes on as a job, and an answer that comes meanwhile goes back once with what koda knows of it ([Slow commands](architecture.md#components)). Stopping the turn stops it too, but not a server that was started to run in the background. Everything ends with koda, also when the terminal is closed. Only when koda itself is killed can something stay.
- `explore` sends a read-only sub-agent through many files and brings back only its summary, so the files don't fill the conversation.
- `delegate` hands a piece of the work to a sub-agent that can change files too, and several work side by side. The agent decides by itself when a request is worth it. What a sub-agent changes or runs is asked about like anything else ([Sub-agents](architecture.md#components)).
- Tool output over 12,000 characters (`KODA_MAX_TOOL_OUTPUT`) is cut, in a small window from a tenth of its tokens on. The whole, with credentials masked, stays in koda's own folder for `read_artifact`. A cut `read_file` page gives the next line or column instead.
- Skills: put `skills/<name>/SKILL.md` in the workspace; the agent sees the list and loads a body on demand.
- Screen evidence: `render_page` renders a workspace HTML file or a localhost URL without a window (Chromium, or the WebKit of macOS) and names the errors of its scripts, `parse_screen` turns a capture or a render into a list of UI elements with a vision model, and `screen_diff` compares two screens in code. Results go under `.koda/renders/`, and the verifier has them in the tool log. On Linux it needs the `visual` extra: [visual.md](visual.md).

What each tool may touch, and what `--yolo` changes: [safety.md](safety.md).

## MCP

```sh
koda mcp add context7 --url https://mcp.context7.com/mcp    # global (~/.koda/mcps); --scope project for this workspace; connects before saving
koda mcp add playwright -- npx -y @playwright/mcp@latest    # everything after -- is the stdio command
koda mcp list | remove <name> | enable|disable <name> [--here]
```

- Global `~/.koda/mcps/` and per-project `<workspace>/mcps/`, whose servers start only after you have agreed to them ([safety.md](safety.md#what-a-folder-brings)); the project file wins, key by key where it names no address and no command, so one `"enabled": false` line turns a server off for one workspace.
- Keys are referenced as `${VAR}` and resolved from `.env` and the environment. Missing variables, broken files and odd entries stand in `/mcp` with the reason, and the other servers are connected all the same.
- Servers connect side by side, and one that fails leaves the others alone. Each keeps one session for the life of the process, so stateful servers such as Playwright keep state between calls. The call that finds a server gone is not repeated, because nobody knows how far it came; the next one starts the server again.
- MCP calls require approval by default. To approve a read-only tool automatically, put `mcp__<server>__<tool>` in `KODA_MCP_AUTO_APPROVE`. You can use just `<tool>` if only one connected server offers it. Even with automatic approval, koda takes a snapshot before the first call that can change local files, which is any call of a tool that its server does not mark as read-only. `/undo` cannot reverse external actions such as sending a message.
- Use either `command` or `url` in a server definition. When `__` also occurs in a name or an underscore touches the separator, copy the full name with its suffix from `/mcp` into the approval list. Check older entries after upgrading.

Guide: [mcp/](mcp/README.md) (Korean).

## Memory

The memory is what koda carries from one session to the next. The conversation itself does not go along, but `recall` finds earlier requests and answers.

- It is two small files in your home folder, where a cloned repository can't bring one of its own: `~/.koda/memory/user.md` about you, for all projects, and `~/.koda/projects/<name>-<hash>/memory.md` about the project, shared by all worktrees of a repository. Each may have 2,500 characters (`KODA_MEMORY_MAX_CHARS`). When a file is full, a new entry has to name the one it replaces.
- The agent adds entries with the `remember` tool, and koda shows you each one. When a command has failed and then goes well with something added, such as `PROFILE=ci ./dev test`, koda points that out to the agent, so that the next session need not find it out again. A rule you have told it for later and that is in neither the memory nor `AGENTS.md` at the end counts as missing work, and the verifier sends the agent back for it. An entry about you has to quote your own words, because a file or a web page could ask to be remembered everywhere.
- After 20 quiet seconds in the TUI, or when a `koda run` or `koda chat` in a terminal ends, koda goes through the new turns once and keeps what the agent has missed. Each entry has to quote your own words.
- `/memory` shows all of it, `/remember [user|project] <text>` adds an entry by hand. Text that looks like a credential is refused.
- All of it stands in the system prompt when a conversation begins, and in that of each sub-agent. An open conversation is told when one of the two files changes.

Rules you write yourself go into `AGENTS.md`, or `CLAUDE.md` where a folder has no `AGENTS.md`. koda reads them from `~/.koda` and from the repository root down to the workspace, up to 16,000 characters in all (`PROJECT_RULES_MAX_CHARS`) with the file closest to the workspace first in line, and gives them to the agent, its sub-agents and the verifier.

## Context window

- One knob: `CONTEXT_BUDGET_TOKENS` (default 122k) is the size of the prompt and the reply together. The point where koda starts to make room follows it. A local server that reports a smaller window lowers it, and koda says so when that is under 32,000 tokens, because little work fits into it.
- While the agent works, nothing is cut until the window is nearly full. Then the agent writes down what it still needs, old tool results are shortened, and if that is not enough, a summary of what was said and done takes the place of the oldest part ([in detail](architecture.md#the-context-window)). `/compact` makes the summary at once, and `recall` finds what is out of sight, also in past sessions.
- The server can reuse a cached prefix while the prompt grows at the end. Compaction, switching models or changing the available tools can require it to read the prompt again.
- By default, `read_file` returns up to 400 lines and `search_text` up to 80 hits. Each read shows at most 2,000 characters per line. If line 7 is cut after 2,000 characters, `read_file(path="data.json", offset=7, column=2001)` continues that line alone. Line and column numbers start at 1. For a long search hit, koda shows the 300 characters around the match.
- Tool schemas stand in every prompt: 44 tools measured about 12k tokens, 74 tools about 61k. Disable MCP servers you don't use.

## Providers

- Without an address the name of the model says whose it is, so switching providers means changing `MODEL` and that provider's key. Where `OPENAI_BASE_URL` is set, everything goes there, so take it out when you switch. `/model` switches mid-session. From a server of your own, a name alone leads to another model there; another provider has to be named: `/model gpt-6-luna provider=openai`.
- `PRIMARY=local` uses a local server such as llama.cpp. When it is down koda says so at the start, with the address. It never moves between a local server and the cloud by itself. One that is busy and slow to answer does not count as down.
- A dropped or overloaded connection repeats only the failed model call, for five minutes (`KODA_RETRY_S`). When a service says how long to wait, koda waits that long. Where that is longer the turn ends, and koda tells you when to go on.
- A missing key stops koda at startup with instructions instead of a 401 on the first request.

Provider table and tuning variables: [configuration.md](configuration.md). Per-provider blocks and troubleshooting: [providers/](providers/README.md) (Korean).

## Tracing (Langfuse)

- Traces go to Langfuse, not to local files: to the address in `LANGFUSE_HOST`, when both keys are given too. There is no default address. With the keys alone, which may belong to your own app, koda traces nothing and says so. For the same reason nothing goes to LangSmith, whatever `LANGSMITH_TRACING` says.
- One trace per turn, named after the session title or the opening words of the turn when there is no title. The request and final answer are its input and output. `session_id` groups a conversation in the Langfuse Sessions view.
- Child observations hold tool I/O and token usage per model call.
- Without keys, or if the auth check fails, tracing turns off quietly and never fails a turn. `docker compose up -d` starts a local stack at `http://localhost:28900`.
