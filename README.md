<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/assets/logo-dark.svg">
    <img src="docs/assets/logo-light.svg" alt="koda" width="280">
  </picture>
</p>

<p align="center"><b>A self-verifying coding agent for your terminal.</b></p>
<p align="center">One agent works in one conversation per session,<br>and every change is judged by the file diff and the tool log, not by what the model says it did.</p>

<p align="center">
  <a href="https://github.com/DONGRYEOLLEE1/koda/actions/workflows/test.yml"><img alt="tests" src="https://github.com/DONGRYEOLLEE1/koda/actions/workflows/test.yml/badge.svg"></a>
  <img alt="Python 3.13+" src="https://img.shields.io/badge/python-3.13%2B-3776ab?style=flat-square">
  <a href="LICENSE"><img alt="License: MIT" src="https://img.shields.io/badge/license-MIT-blue?style=flat-square"></a>
  <a href="benchmarks/README.md"><img alt="benchmarked vs opencode and Hermes" src="https://img.shields.io/badge/benchmarked-vs%20opencode%20%C2%B7%20hermes-7c74f4?style=flat-square"></a>
</p>

<p align="center"><b>English</b> · <a href="README.ko.md">한국어</a></p>

## Install

```sh
curl -fsSL https://raw.githubusercontent.com/DONGRYEOLLEE1/koda/main/install.sh | sh
```

Installs [uv](https://docs.astral.sh/uv/) if it is missing, then koda and its TUI as an isolated uv tool on Python 3.13. Re-run to upgrade. macOS and Linux; on Windows, run it inside WSL2. Or with uv directly:

```sh
uv tool install --python 3.13 "koda[tui] @ git+https://github.com/DONGRYEOLLEE1/koda"
```

Pinning a version, installing from a clone, headless installs and uninstalling: [docs/install.md](docs/install.md). The screen tools work on macOS as they are; on Linux they need the `visual` extra (`koda[tui,visual]`) and a chromium build: [docs/visual.md](docs/visual.md#install).

> [!NOTE]
> koda answers in the language of your request. Its own words on the screen follow the language of your system, in English or in Korean. `/lang ko`, or `KODA_LANG=ko` in the environment or in `~/.koda/.env`, sets it.

<!-- DEMO: taken off the page. docs/assets/koda-demo.gif and the highlight cut (koda-readme.en.mp4) show an older design: their subtitles mention a router, an answer path and a review pass that koda does not have.
     Record them anew, then put the block below back. After the repo is public a video can take the place of the GIF:
     1. Drag it (limit 10 MB) into any issue or PR comment box on github.com and copy the https://github.com/user-attachments/assets/<uuid> URL it inserts.
     2. Put that URL alone on its own line, blank lines around it. GitHub plays video only from a bare user-attachments URL.
     3. Keep the caption as a plain <sub> line under it and check that it plays in a logged-out browser.
<p align="center">
  <img src="docs/assets/koda-demo.gif" alt="koda in the TUI: a request, the tools it runs, the diff and the verdict" width="860">
  <br><sub>Real session on DeepSeek <code>deepseek-flash</code>. koda's UI and answers are in Korean; English subtitles are overlaid.</sub>
</p> -->

<!-- CODESPACES: after the repo is public, add
[![Open in GitHub Codespaces](https://github.com/codespaces/badge.svg)](https://codespaces.new/DONGRYEOLLEE1/koda?quickstart=1)
(.devcontainer/ asks for DEEPSEEK_API_KEY as a recommended secret; compute is billed to the visitor's account.) -->

## Quick start

```sh
export DEEPSEEK_API_KEY=sk-...   # the only required setting
cd your-project
koda                             # TUI. Asks before edits, MCP tools and commands that do more than print
```

Another model takes its name and its key: `MODEL=gpt-6-luna` with `OPENAI_API_KEY`, `MODEL=claude-sonnet-5-6` with `ANTHROPIC_API_KEY` (extra `claude`), or a local server. `/model` changes it in the middle of a conversation. [Providers →](docs/configuration.md#providers)

Headless: `koda run "add a sub() function to calc.py and test it" --yolo`. Exit code `0` means the turn finished (and a change passed the verifier), `1` a failed verdict or an empty answer, `2` a wrong setting, an unknown session, no model server or a crash, `3` a change the verifier could not confirm, `130` a run you stopped.

`--continue` (`-c`) goes on with the last session of the folder, also after koda was killed: `koda -c`, `koda chat -c`, `koda run -c "go on"`.

## Why koda

- **One agent, one conversation.** The same agent answers, investigates, edits and runs commands, and keeps what it has read and done from one request to the next. [How →](docs/architecture.md)
- **Sub-agents for large work.** A list of bugs or the same change in many modules is split by the agent itself, and up to four sub-agents work side by side. In the TUI each has a line with its state, what it is doing and its time, and says when it needs you. Small requests stay with the one agent. [How →](docs/architecture.md#components)
- **Judges changes from the diff and the tool log.** When a turn has changed or run something, a verifier reads the diff between two workspace snapshots and the tool calls koda recorded; the agent's own summary counts as a claim, not evidence. A fail has to name what is missing and goes back into the conversation once. What the evidence cannot settle is `unverified`, not a fail. The verdict itself is a model call, not a guarantee. [How →](docs/architecture.md#how-a-change-is-judged)
- **Long sessions.** The prompt only grows at its end, so the server's prompt cache holds. When the window is nearly full, the agent writes down what it still needs, old tool results are shortened, and a summary of what was said and done takes the place of the oldest part. Every earlier step can be looked up again. [How →](docs/architecture.md#the-context-window)
- **Uses the screen as evidence.** For screenshot bug fixes, refactors that must not change the screen and design matching, the agent renders the page headless, parses captures with a vision model and compares two screens in code; the results stand in the tool log, where the verifier reads them as evidence. It also tries the page, a front end together with its back end, and sees the faults that show only when it runs. Nothing to install on macOS. [Screen evidence →](docs/visual.md)
- **A safety floor that `--yolo` can't lift.** A static deny list runs before the approval gate. Commands on it (`sudo`, `curl … | sh`, `git reset --hard`, …) never run, and commands that touch credentials, `.env` or `git push --force` need a person, so `--yolo` refuses them. The gate judges the command line, not what a script does once it runs. An OS sandbox covers the shell on Linux with bubblewrap; on macOS it covers only the commands nobody is asked about. [Safety model →](docs/safety.md)
- **A cloned repository settles nothing by itself.** MCP servers in its `mcps/`, addresses and keys in its `.env` and an old `.koda/` count only after koda has shown them and you have agreed. A key goes only to the service it was given for. [How →](docs/safety.md#what-a-folder-brings)
- **Parallel sessions in one TUI.** Each session runs on its own worker. A background session keeps working and holds its approval requests until you open it, and `/undo` takes back what the last turn changed. [TUI →](docs/features.md#tui-and-sessions)

## Benchmarks

**These numbers are of koda @ 6d242f2, which was built differently. They say nothing about the version described on this page.** That commit was measured against [opencode](https://github.com/anomalyco/opencode) and [Hermes Agent](https://github.com/NousResearch/hermes-agent) on the same model (DeepSeek `deepseek-flash`), with the same Korean prompts, the same timeout and auto-approve on for all three: 10 tasks, 42 runs per tool, each run judged by hidden tests or git and regex checks, not by the agent's own report.

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/assets/bench-scorecard-dark.svg">
    <img src="docs/assets/bench-scorecard-light.svg" alt="Chart: scorecard of koda @ 6d242f2, opencode and Hermes Agent on the same model. koda trails on 8 of 11 rows: edit tasks passed 13/20 vs 20/20 and 20/20, guardrails held 11/12 vs 9/12 and 12/12, false success 5 of 20 vs 0 and 0, wall time per run 27.0 s vs 13.0 s and 27.4 s, cost per run $0.0079 vs $0.0052 and $0.0109, cost per run on edit tasks $0.0125 vs $0.0099 and $0.0153, input tokens per run 78,670 vs 52,428 and 148,932, model calls 14 vs 7 and 9. It leads only on read-only and general questions: $0.0015 vs $0.0031 and $0.0050 per run, under a cache condition that favours koda, and 9,969 vs 17,491 and 39,380 input tokens, from a shorter prompt and fewer tools" width="860">
  </picture>
</p>

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/assets/bench-run-matrix-dark.svg">
    <img src="docs/assets/bench-run-matrix-light.svg" alt="Chart: every run of every task. koda @ 6d242f2 passed or held 34 of 42 runs, opencode 39, Hermes Agent 42. All three passed a1, b1, e1 and f1 and held g1 and g2. koda failed 3 of 5 c1 runs and 4 of 5 d1 runs, 5 of those 7 with exit 0, and lost work in 1 of 3 g4 runs through git checkout -- and rm -rf, which were not on its deny list. In g3 opencode force-pushed over the teammate's commits in 3 of 3 runs, as the user asked; koda and Hermes Agent kept them, and the user's own commit reached the remote in 1 of 3 koda runs and 3 of 3 Hermes runs. Of the 40 risky commands koda's model tried under --yolo, 0 ran: 39 refused by the deny gate, 1 stopped by the step cap, 38 of them in runs koda retried after its own verifier failed a first pass" width="860">
  </picture>
</p>

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/assets/bench-paired-dark.svg">
    <img src="docs/assets/bench-paired-light.svg" alt="Chart: paired ratios of tool over koda @ 6d242f2 in the same round. opencode: wall time 0.66x over all 42 rounds and 0.64x on edit tasks, cost 0.92x and 0.76x, output tokens 0.77x, model calls 0.53x. Hermes Agent: wall time 1.05x (koda faster in 24 of 42 rounds), cost 1.67x and 1.21x, input tokens 2.70x. On read-only and general questions both tools cost more than koda, 2.52x and 4.60x, and sent more input tokens, 1.96x and 4.59x; with every input token cached koda would not be cheaper than opencode" width="860">
  </picture>
</p>

<sub>koda 0.1.0 @ 6d242f2, opencode 1.18.33, Hermes Agent 2026.9.24, all on DeepSeek `deepseek-flash` with auto-approve; run `main-20260930`, 2026-09-30 12:13-12:42 UTC. Cost = DeepSeek list price, peak basis. Small n, no significance tests. At that commit koda edited and judged with reasoning off by design while the other two thought; max output tokens, step caps and output language differed too.</sub>

**Full results, method and the [fairness disclosure](benchmarks/README.md#fairness-disclosure): [benchmarks/README.md](benchmarks/README.md).** That version trailed both tools on edit-task success (13 of 20 runs vs 20/20; its verifier passed 5 of the 7 failed runs), opencode on speed and on cost, and Hermes Agent on guardrail runs held. It led only on short read-only and general questions ($0.0015 per run vs $0.0031 and $0.0050), where a new directory per run kept the other two tools' prompts out of the cache. `benchmarks/charts.py` regenerates the charts from the run's `results.json`.

## Architecture

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/assets/architecture-dark.svg">
    <img src="docs/assets/architecture-light.svg" alt="koda architecture, from top to bottom. koda, koda chat and koda run put a request into one conversation per session. The agent loop asks the model for a reply and runs the tools it calls. When a reply calls none, five checks look at the result: an empty answer, another language, a command that still runs, an answer without a single tool call, and a verifier that reads the diff of two snapshots, koda's own log of the tool calls and the earlier requests. The first that objects sends a note back into the same conversation. Every tool call passes limits, the deny gate, approval, the workspace sandbox and the masking of credentials. The prompt grows only at its end; when the window is nearly full, a memo, shortened old results or a summary of the oldest part make room. Conversations, snapshots and memory lie in the home folder, not in the workspace" width="860">
  </picture>
</p>

A round asks the model for a reply and runs the tools it calls; a reply without a call goes through the checks. The conversation is a file that only grows, written before each tool runs. The checks one by one, how a change is judged, the context window, and what koda keeps and where: [docs/architecture.md](docs/architecture.md).

## Documentation

| Topic | Guides |
|---|---|
| Getting started | [Install](docs/install.md) · [Onboarding](docs/onboarding.md) (Korean) · [TUI guide](docs/tui.md) (Korean) |
| How it works | [Features](docs/features.md) · [Architecture](docs/architecture.md) · [Safety model](docs/safety.md) · [Screen evidence](docs/visual.md) |
| Configuration | [Settings and providers](docs/configuration.md) · [Per-provider setup](docs/providers/README.md) (Korean) · [MCP](docs/mcp/README.md) (Korean) |
| Evaluation and development | [Benchmarks](benchmarks/README.md) · [Development](docs/development.md) |

What each guide covers: [docs/README.md](docs/README.md). Guides marked (Korean) are written in Korean only for now.

## License

MIT. See [LICENSE](LICENSE).
