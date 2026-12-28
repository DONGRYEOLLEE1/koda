# Features

**English** · [한국어](features.ko.md) · back to the [README](../README.md)

[TUI and sessions](#tui-and-sessions) · [Tools](#tools) · [MCP](#mcp) · [Memory](#memory) · [Context window](#context-window) · [Providers](#providers) · [Tracing (Langfuse)](#tracing-langfuse)

koda works in the folder you start it in: you write what you want, and its agent reads, edits and runs commands there until it is done. `koda` opens the TUI, `koda chat` works line by line in the terminal, and `koda run "…"` does one request. How the agent works inside is in [architecture.md](architecture.md).

## TUI and sessions

- A left panel lists sessions with state glyphs: current `●`, answering (spinner), waiting for approval `◐`, failed `✕`, idle `○`. `Ctrl+B` toggles it; `n` new, `d` delete, `Enter` switch.
- Sessions run in parallel, each on its own worker: start a task, open another session and keep going. A background session keeps working, notifies you when done and holds its approval requests until you open it.
- The input box stays open while the agent works. What you send reaches it at its next step and belongs to the same request; what comes too late starts the next one. If the work is stopped or fails, everything that has no answer yet goes back into the box, the request itself included. An answer to a first part is kept.
- Approval: one letter and then `Enter`. `y` is for this call, `a` or `s` for the rest of the session (the question says what each covers), `n` for no; `Esc` says no at once, and the buttons take the mouse. A question waits until it is answered. It opens only after you stop typing, and the letter has to stand alone after a short pause. So typing on doesn't answer it, and what you typed past it goes into the input box.
- Status line: model · approval mode · git branch · MCP tool count · context gauge. The gauge compares the tokens the server counted last with the window of the model in use, also while a turn runs; `/context` breaks them down. When another session waits for an approval, that stands here instead of the branch and the tool count.
- `/` completes commands, `@` completes workspace paths. `Ctrl+C` stops the running turn; a second press within 2 s quits. `Esc` pressed twice only stops the turn. A turn that is stopped or fails is stored with what it really ran, and the next turn is told. When the answer was out already and only its check was stopped, the answer stays and counts as unverified.
- `/undo` shows what the last turn itself changed, asks, and takes it back; used again, the turn before. Asked in words ("undo that", "the one before was better"), the agent does the same with its `undo` tool, and can bring it back again. What it replaces is not deleted but moved to a folder that koda names; the newest ten of these stay, any other for 60 days. Files that you or another session changed meanwhile, or that changed since, are left alone and named. A file that a command of this turn and somebody else wrote to at the same moment goes back as a whole; the replaced version is in that folder. The content of a `.env`, of very large files and of folders that git ignores is never recorded: what the turn has moved of these goes back to its place with the content it has now, and what it has changed, replaced or deleted is named. When a turn can't be taken back, koda says why, and `/undo skip` goes on to the turn before it.
- Edit diffs stay inline in color; tool steps fold into single lines, during a long turn in groups of 40; `reasoning_content` from DeepSeek or vLLM shows as thinking lines.
- Sessions lie in [koda's own folder](architecture.md#what-koda-keeps), not in the workspace, and are written while the agent works. So one that was killed goes on where it stopped: `--continue` (`-c`) opens the last one, `--resume <id>` or `/resume` any other. The model writes the title after the first real turn.
- Commands: `/help` `/status` `/context` `/model` `/mcp` `/resume` `/rename` `/clear` `/compact` `/undo` `/memory` `/remember` `/thinking` `/theme` `/exit`.
- Outside the TUI, `koda run` and `koda chat` stream Rich-rendered Markdown on a TTY. In a pipe or a file, where nothing can be taken back, each reply is written when it is complete. `koda chat` also has `/undo`, `/compact`, `/memory` and `/remember`, and takes piped stdin as a batch. A batch ends at a request that breaks off, names the ones it did not run and exits with code 2, or 130 when you stopped it. At its end the worst result counts: 1 for a failed verdict or an empty answer, 3 for a change the verifier could not confirm, else 0.

Full guide: [tui.md](tui.md) (Korean).

## Tools

The model decides what to call; code enforces gates, caps and the sandbox.

| | Tools |
|---|---|
| No approval | `read_file` (line numbers, ranges) · `list_files` and `search_text` (text or regex, glob), which leave out what `.gitignore` names · `explore` · `delegate` · `todo_write` · `job` · `recall` · `remember` · `read_artifact` · `skill` · `analyze_image` · `parse_screen` · `render_page` · `screen_diff` |
| Approval | `write_file` · `edit_file` · `multi_edit` · `patch_file` · `create_dir` · `delete_path` · `undo` · `run_command` (commands that only print are not asked about) · MCP tools |

- Edits are atomic: temp file plus `os.replace`, keeping the encoding (UTF-8, UTF-16 or CP949), stray bytes that are not valid UTF-8, BOM, line endings and file mode. `multi_edit` is all-or-nothing, `patch_file` has to name the line it expects at that place, and a mismatch returns the nearest real lines. `write_file` replaces a file only when the agent has seen it and nobody has changed it since. An edit that breaks the syntax of a Python, JSON or TOML file says so in its result.
- `search_text` takes text or a regular expression and globs such as `*.{ts,tsx}` or `src/**/*.ts`. It gives up after 20 seconds, and it says when it did or when it left out files over 2 MB.
- A command gets 60 seconds unless the agent asks for more. One that takes longer is not killed: it goes on as a job, and an answer waits for it as long as that makes sense ([Slow commands](architecture.md#components)). Stopping the turn stops it too, but not a server that is up. Everything ends with koda, also when the terminal is closed. Only when koda itself is killed can something stay, and the next start in this folder names it.
- `explore` sends a read-only sub-agent through many files and brings back only its summary, so the files don't fill the conversation.
- `delegate` hands a piece of the work to a sub-agent that can change files too, and several work side by side. The agent decides by itself when a request is worth it. What a sub-agent changes or runs is asked about like anything else ([Sub-agents](architecture.md#components)).
- At the default budget, tool output over 8,000 characters is cut (16,000 for `read_file`, `recall` and `read_artifact`, 12,000 for shell output, 3,000 for web search and crawl tools). The whole, with credentials masked, stays in koda's own folder for `read_artifact`; a cut `read_file` page names the next offset instead.
- Skills: put `skills/<name>/SKILL.md` in the workspace; the agent sees the list and loads a body on demand.
- Screen evidence: `render_page` renders a workspace HTML file or a localhost URL without a window (Chromium, or the WebKit of macOS) and names the errors of its scripts, `parse_screen` turns a capture or a render into a list of UI elements with a vision model, and `screen_diff` compares two screens in code. Results go under `.koda/renders/` and the verifier reads them. On Linux it needs the `visual` extra: [visual.md](visual.md).

What each tool may touch, and what `--yolo` changes: [safety.md](safety.md).

## MCP

```sh
koda mcp add --url https://mcp.context7.com/mcp    # global (~/.koda/mcps); --scope project for this workspace; connects before saving
koda mcp add -- npx -y @playwright/mcp@latest      # everything after -- is the stdio command
koda mcp list | remove <name> | enable|disable <name> [--here]
```

- Global `~/.koda/mcps/` and per-project `<workspace>/mcps/`, whose servers start only after you have agreed to them ([safety.md](safety.md#what-a-folder-brings)); the project file overrides key by key, so one `"enabled": false` line turns a server off for one workspace.
- Keys are referenced as `${VAR}` and resolved from `.env` and the environment. Missing variables, broken files and odd entries stand in `/mcp` with the reason, and the other servers are connected all the same.
- Servers connect side by side, and one that fails leaves the others alone. Each keeps one session for the life of the process, so stateful servers such as Playwright keep state between calls. A server that ends by itself is opened again once. The call that found out is not repeated, because nobody knows how far it came.
- MCP calls need approval unless the tool name is listed in `KODA_MCP_AUTO_APPROVE`.

Guide: [mcp/](mcp/README.md) (Korean).

## Memory

The memory is what koda carries from one session to the next. The conversation itself does not go along, but `recall` finds earlier requests and answers.

- It is two small files in your home folder, where a cloned repository can't bring one of its own: `~/.koda/memory/user.md` about you, for all projects (1,500 characters), and `~/.koda/projects/<name>-<hash>/memory.md` about the project (2,500 characters, shared by all worktrees of a repository). An entry is one sentence of up to 200 characters. When a file is full, a new entry has to name the one it replaces.
- The agent adds entries with the `remember` tool, and koda shows you each one. An entry about you has to quote your own words, because a file or a web page could ask to be remembered everywhere.
- After 20 quiet seconds in the TUI, or when an interactive `koda chat` ends, koda goes through the new turns once and keeps what the agent has missed. Each entry has to quote your own words. When a request holds something like "from now on", the TUI looks after two seconds, and `koda run` does so before it ends.
- How the project is tested, linted and built koda learns without a model, from the commands and their exit codes. It keeps the line that has worked and beside it the plain one that has not, with the reason, for the last six kinds of checks. A project's own script counts too (`./dev test`, `scripts/lint.sh`). A newer way takes the place of the older, and a command that is gone is forgotten. Delete `commands.json` in the folder of the project to begin anew.
- `/memory` shows all of it, `/remember [user|project] <text>` adds an entry by hand. Text that looks like a credential is refused.
- All of it stands in the system prompt when a conversation begins, and in that of each sub-agent. An open conversation is told when one of the two files changes.

Rules you write yourself go into `AGENTS.md`, or `CLAUDE.md` where a folder has no `AGENTS.md`. koda reads them from `~/.koda` and from the repository root down to the workspace, up to 16,000 characters in all (less in a small window) with the file closest to the workspace first in line, and gives them to the agent, the explorer and the verifier.

## Context window

- One knob: `CONTEXT_BUDGET_TOKENS` (default 122k) is the size of the prompt and the reply together. The point where koda starts to make room and the caps on tool output scale with it. A local server that reports a smaller window lowers it, and koda says so when that is under 32,000 tokens, because little work fits into it.
- While the agent works, nothing is cut until the window is nearly full. Then the agent writes down what it still needs, old tool results are shortened, and if that is not enough, a record of what was said and done takes the place of the oldest part ([in detail](architecture.md#the-context-window)). `/compact` makes the record at once, and `recall` finds what is out of sight, also in past sessions.
- The prompt only grows at its end and the tool list stays the same, so a server's prompt cache holds until room has to be made or an MCP server is switched.
- Read caps: `read_file` returns up to 400 lines per call, each cut at 2,000 characters; `search_text` returns 80 hits by default, 200 at most, and of a long line only the 300 characters around the match.
- Tool schemas stand in every prompt: 44 tools measured about 12k tokens, 74 tools about 61k. Disable MCP servers you don't use.

## Providers

- The model-name prefix picks the profile, so switching providers means changing `MODEL` and that provider's key. `/model` switches mid-session.
- `PRIMARY=local` uses a local server such as llama.cpp. When it is down koda says so at the start, with the address, and moves to a cloud model only with `FALLBACK_ENABLED=true`. One that is busy and slow to answer does not count as down. The other way round, a missing cloud key falls back to a running local server.
- A dropped or overloaded connection repeats only the failed model call: four times within half a minute, on a local server for up to four minutes.
- If `MODEL` is set in the environment but `.env` still holds another provider's official URL, koda switches to the new provider's URL and derived settings. A self-hosted URL is kept.
- A missing key stops koda at startup with instructions instead of a 401 on the first request.

Provider table and tuning variables: [configuration.md](configuration.md). Per-provider blocks and troubleshooting: [providers/](providers/README.md) (Korean).

## Tracing (Langfuse)

- Traces go to Langfuse, not to local files.
- One trace per turn, named after the session title, with the request and final answer as input and output. `session_id` groups a conversation in the Langfuse Sessions view.
- Child observations hold tool I/O and token usage per model call.
- Without keys, or if the auth check fails, tracing turns off quietly and never fails a turn. `docker compose up -d` starts a local stack at `http://localhost:28900`.
