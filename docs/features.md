# Features

**English** · [한국어](features.ko.md) · back to the [README](../README.md)

[TUI and sessions](#tui-and-sessions) · [Tools](#tools) · [MCP](#mcp) · [Memory](#memory) · [Context budget and prompt cache](#context-budget-and-prompt-cache) · [Providers](#providers) · [Tracing (Langfuse)](#tracing-langfuse)

## TUI and sessions

- A left panel lists sessions with state glyphs: current `●`, answering (spinner), waiting for approval `◐`, failed `✕`, idle `○`. `Ctrl+B` toggles it; `n` new, `d` delete, `Enter` switch.
- Sessions run in parallel. Each session runs on its own worker (per-session worker groups in [`tui/app.py`](../src/koda/tui/app.py)): start a task, open another session and keep going. A background session keeps answering, notifies you when done and holds approval requests until you open it.
- The input box stays open during an answer. Requests typed meanwhile wait and run in order; if that turn is stopped or fails, they go back into the box.
- Approval keys: `y` for this call, `a` or `s` for the rest of the session (the question says what each covers), `n` or `Esc` for no. The question opens only after you stop typing, and a letter counts only after a short pause, so typing on doesn't answer it.
- Status line: model · approval mode · git branch · MCP tool count · context gauge. The gauge counts everything in the prompt (system prompt, memory, skills, tool schemas, history, this turn's tool output) against the budget; `/context` breaks it down.
- `/` completes commands, `@` completes workspace paths. `Ctrl+C` stops the running turn; a second press within 2 s saves and quits. A turn that is stopped or fails is stored with what it really ran, and the next turn is told.
- `/undo` takes back what the last turn itself changed; used again, the turn before. Files that you or another session changed meanwhile, or that changed since, are left alone and named. When a turn can't be taken back, koda says why, and `/undo skip` goes on to the turn before it.
- Edit diffs stay inline in color; tool steps fold into one line per turn; `reasoning_content` from DeepSeek or vLLM shows as thinking lines.
- Sessions live in `.koda/sessions/<id>.json` with the git branch and start commit; `/resume` reopens one; titles are written by the LLM after the first real turn.
- Commands: `/help` `/status` `/context` `/model` `/mcp` `/resume` `/rename` `/clear` `/compact` `/undo` `/memory` `/remember` `/thinking` `/theme` `/exit`.
- Outside the TUI, `koda run` and `koda chat` stream Rich-rendered Markdown on a TTY; `koda chat` also has `/undo`, `/memory` and `/remember`, and takes piped stdin as a batch. Stopping a batch leaves the remaining requests unrun and exits with code 130.

Full guide: [tui.md](tui.md) (Korean).

## Tools

The model decides what to call; code enforces gates, caps and the sandbox.

| | Tools |
|---|---|
| Read, no approval | `read_file` (line numbers, ranges) · `list_files` · `search_text` (text or regex, glob, capped, follows `.gitignore`) · `run_readonly_command` · `explore` · `read_artifact` · `analyze_image` · `parse_screen` · `render_page` · `screen_diff` · `skill` |
| Change, approval | `write_file` · `edit_file` · `multi_edit` · `patch_file` · `create_dir` · `delete_path` · `run_command` (commands that only print are not asked about) |

- Edits are atomic: temp file plus `os.replace`, keeping the encoding (UTF-8, UTF-16 or CP949), stray bytes that are not valid UTF-8, BOM, line endings and file mode. `multi_edit` is all-or-nothing, `patch_file` checks an anchor for drift, and a mismatch returns near-miss candidates. An edit that breaks the syntax of a Python, JSON or TOML file says so in its result.
- At the default budget, tool output over 8,000 characters is cut (16,000 for `read_file`, 12,000 for shell output, 3,000 for web search and crawl tools); the caps scale with `CONTEXT_BUDGET_TOKENS`. The redacted original stays in `.koda/artifacts/` for `read_artifact`; a cut `read_file` page names the next offset instead.
- A shell command that times out, or whose turn is cancelled, is stopped together with everything it started. A timeout returns the output so far.
- Skills: put `skills/<name>/SKILL.md` in the workspace; agents see the list and load a body on demand.

- Screen evidence: `render_page` renders a workspace HTML file or a localhost URL in headless chromium, `parse_screen` turns a capture or a render into a list of UI elements with a vision model, and `screen_diff` compares two screens in code. Results go under `.koda/renders/` and the verifier reads them. Needs the `visual` extra: [visual.md](visual.md).

What each tool may touch, and what `--yolo` changes: [safety.md](safety.md).

## MCP

```sh
koda mcp add --url https://mcp.context7.com/mcp    # global (~/.koda/mcps); --scope project for this workspace; connects before saving
koda mcp add -- npx -y @playwright/mcp@latest      # everything after -- is the stdio command
koda mcp list | remove <name> | enable|disable <name> [--here]
```

- Global `~/.koda/mcps/` and per-project `<workspace>/mcps/`; the project file overrides key by key, so one `"enabled": false` line turns a server off for one workspace.
- Keys are referenced as `${VAR}` and resolved from `.env` and the environment. Missing variables and broken files are shown in `/mcp`, not dropped silently.
- One session per server for the life of the process, so stateful servers such as Playwright keep state between calls.
- MCP calls need approval unless the tool name is listed in `KODA_MCP_AUTO_APPROVE`.

Guide: [mcp/](mcp/README.md) (Korean).

## Memory

- Three kinds in `<workspace>/.koda/memory/`: `semantic` (facts), `episodic` (what was done, with dates), `procedural` (rules to follow).
- After each turn in the TUI or `koda chat`, a judge call picks at most two items per kind (200 characters each). Most turns store nothing; saved items are announced. There is no batch extraction at session end. `koda run` only reads memory.
- A kind over 3,000 characters is consolidated by the LLM. `/remember [kind] <text>` adds one by hand.
- All three are injected into every agent's system prompt: rules as instructions, episodes as reference cases.
- Separately, the session history carries references such as "the file you just made" from turn to turn, with a record of what the last turn really ran.
- Rules you write yourself go into `AGENTS.md`, or `CLAUDE.md` where a folder has no `AGENTS.md`. koda reads them from `~/.koda` and from the repository root down to the workspace, up to 16,000 characters in all with the file closest to the workspace first in line, and gives them to every agent but answer and to the verifier.

## Context budget and prompt cache

One knob: `CONTEXT_BUDGET_TOKENS` (default 122k) scales history trimming, session compaction and tool-output caps together. The size of a prompt is the server's own count for the last reply plus an estimate, corrected for CJK text, of what was added since; the first request of a turn is an estimate that includes the measured tool schemas. Code: [`config.py`](../src/koda/config.py), [`middleware/history.py`](../src/koda/middleware/history.py).

- The 122k default is sized as ~17k system prompt and tool schemas + ~12k compacted history + ~93k tool output within a turn.
- Before each model call the prompt has to fit the budget minus 8,192 tokens kept free for the reply. When it doesn't, old steps are first shortened (a tool result keeps its first 240 characters) and then dropped, until the conversation fills 55% of what the system prompt and the tool schemas leave. The current request, the newest step and tool-call pairs stay intact, and the stored conversation is not changed. If the server still refuses a prompt as too long, koda cuts it to half and sends it once more.
- Past ~36,000 characters of history (scaled with the budget), older turns are summarized and the last 4 are kept verbatim; `/compact` does it on demand.
- Read caps: `read_file` returns up to 400 lines per call, each cut at 2,000 characters; `search_text` returns 80 hits by default, 200 at most, and of a long line only the 300 characters around the match.
- Tool schemas cost real budget: 44 tools measured about 12k tokens, 74 tools about 61k. Disable MCP servers you don't use.
- The system prompt goes static to dynamic (the date only, no clock), MCP tools load once per session and history only grows between compactions, so the prompt prefix stays cacheable until the agent changes, a memory is saved or history is compacted. Measured on DeepSeek `deepseek-flash` in three 5-turn `koda chat` sessions of read-only questions (2026-09-30): 69-74% of the prompt tokens in turns 2-5 were cache hits, a median 88% inside a turn's tool loop. A turn's first request got only 14-37% when the route had switched to another agent or a memory had been saved since ([data](../benchmarks/results/chat-cache-20260930/README.md)).

## Providers

- The model-name prefix picks the profile, so switching providers means changing `MODEL` and that provider's key. `/model` switches mid-session.
- `PRIMARY=local` uses a local server such as llama.cpp. When it is down koda says so at the start, with the address, and moves to a cloud model only with `FALLBACK_ENABLED=true`. The other way round, a missing cloud key falls back to a running local server.
- A dropped or overloaded connection repeats only the failed model call, up to four times over about half a minute.
- If `MODEL` is set in the environment but `.env` still holds another provider's official URL, koda switches to the new provider's URL and derived settings. A self-hosted URL is kept.
- A missing key stops koda at startup with instructions instead of a 401 on the first request.

Provider table and tuning variables: [configuration.md](configuration.md). Per-provider blocks and troubleshooting: [providers/](providers/README.md) (Korean).

## Tracing (Langfuse)

- Traces go to Langfuse, not to local files.
- One trace per turn, named after the session title, with the request and final answer as input and output. `session_id` groups a conversation in the Langfuse Sessions view.
- Child observations hold each agent's tool I/O and token usage per model call.
- Without keys, or if the auth check fails, tracing turns off quietly and never fails a turn. `docker compose up -d` starts a local stack at `http://localhost:28900`.
