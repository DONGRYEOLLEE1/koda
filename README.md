<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/assets/logo-dark.svg">
    <img src="docs/assets/logo-light.svg" alt="koda" width="280">
  </picture>
</p>

<p align="center"><b>A coding agent for your terminal that checks its own work.</b></p>
<p align="center">It reads, edits and runs your project in one conversation.<br>Whether the work is done is judged by the diff and by what its tools did, not by what it says.</p>

<p align="center">
  <a href="https://github.com/DONGRYEOLLEE1/koda/actions/workflows/test.yml"><img alt="tests" src="https://github.com/DONGRYEOLLEE1/koda/actions/workflows/test.yml/badge.svg"></a>
  <img alt="Python 3.13+" src="https://img.shields.io/badge/python-3.13%2B-3776ab?style=flat-square">
  <a href="LICENSE"><img alt="License: MIT" src="https://img.shields.io/badge/license-MIT-blue?style=flat-square"></a>
</p>

<p align="center"><b>English</b> · <a href="README.ko.md">한국어</a></p>

<p align="center">
  <img src="docs/assets/koda-demo.gif" width="860" alt="koda 0.6 in a terminal. Told that a monthly report leaves out the 31st, the agent searches the project, asks before it runs a command, shows the change of one line as a diff in a card, runs the tests and answers. The line below the answer says: Done, checked. Then it gives three files to three sub-agents, which work side by side, each with a line that says what it is doing.">
  <br><sub>A real session with Claude Sonnet 5.6. Only the waiting is cut short.</sub>
</p>

[Install](#install) · [Quick start](#quick-start) · [How a request runs](#how-a-request-runs) · [How well it works](#how-well-it-works) · [Principles](#principles) · [Architecture](#architecture) · [Documentation](#documentation)

## Install

```sh
curl -fsSL https://raw.githubusercontent.com/DONGRYEOLLEE1/koda/main/install.sh | sh
```

This installs [uv](https://docs.astral.sh/uv/) if it is missing, then koda on a Python 3.13 of its own. Run it again to upgrade. It works on macOS and Linux, and on Windows inside WSL2.

Claude models need one more package. This installs koda with it:

```sh
uv tool install --python 3.13 "koda[tui,claude] @ git+https://github.com/DONGRYEOLLEE1/koda"
```

A fixed version, an install without the screen, from a clone, and how to remove koda: [docs/install.md](docs/install.md).

<!-- CODESPACES: after the repo is public, add
[![Open in GitHub Codespaces](https://github.com/codespaces/badge.svg)](https://codespaces.new/DONGRYEOLLEE1/koda?quickstart=1)
(.devcontainer/ asks for DEEPSEEK_API_KEY as a recommended secret; compute is billed to the visitor's account.) -->

## Quick start

```sh
export DEEPSEEK_API_KEY=sk-...
cd your-project
koda
```

DeepSeek is the default. Another model needs its name and its key:

| Model | Set |
|---|---|
| DeepSeek | `DEEPSEEK_API_KEY` |
| OpenAI | `MODEL=gpt-6-luna` and `OPENAI_API_KEY` |
| Claude | `MODEL=claude-sonnet-5-6` and `ANTHROPIC_API_KEY` |
| Your own server (llama.cpp, vLLM) | `PRIMARY=local` and `LOCAL_OPENAI_BASE_URL=http://localhost:8080/v1` |

Write these as lines into `~/.koda/.env` and they stay. `/model` changes the model in the middle of a conversation. More: [docs/configuration.md](docs/configuration.md#providers).

- `koda -c` continues the last session of the folder, even after koda was killed.
- `koda run "add a sub() function to calc.py and test it" --yolo` does one request without a screen and without asking. The exit code tells how it ended: `0` done, `1` failed the check or no answer, `2` a wrong setting or a crash, `3` could not be confirmed, `130` stopped by you.
- koda answers in the language of your request. The screen is in English or Korean, after the language of your system, and `/lang` switches it.

## How a request runs

| | On the screen | Behind it |
|---|---|---|
| **1** | Your request in a box | It joins the conversation of the session. Every step is on disk before the next one begins, so koda can continue from there even after it was killed. |
| **2** | `Look around · Read 5 · Search 1` | Reading and searching need no permission and run side by side. |
| **3** | A card with a command or a diff | Before the agent changes or runs something you approve it, refuse it, change the command yourself, or answer in your own words. koda takes a snapshot of the folder before the first change. |
| **4** | The diff, and the last lines of a running command | A slow command goes on in the background. What you write meanwhile reaches the agent at its next step. |
| **5** | `3 sub-agents · 3 working` | Large work only: the agent hands out the pieces that do not depend on each other. Up to four run at once, and each says what it is doing and when it needs you. |
| **6** | `✓ Done · 32s · checked` | koda looks at the result before you get it. Is there an answer? Does a command still run? Was anything done at all? Do the diff and the log of the tools fit the request? What is missing goes back into the same conversation, once. |

The last line can also say `could not be confirmed` or `did not pass the check`, and a click on it shows the reason. `/undo`, or "undo that" in your own words, takes back what a request has changed.

## How well it works

koda 0.6.1, measured on 2026-12-30 with 30 tasks, each done twice with each model. Nobody helped, and every result was judged by tests or checks that the agent never saw.

| | Claude Haiku 5.5 | Claude Sonnet 5.6 |
|---|---:|---:|
| 16 real bug fixes, twice each | 31 of 32 | 30 of 32 |
| 14 everyday requests, twice each | 26 of 28 | 28 of 28 |
| One program over 14 requests, checks passed of 121 | 119, 117 | 121, 121 |
| Time per task, median | 67 s | 51 s |
| Cost per task, mean | $0.02 | $0.17 |

- **Bug fixes:** real ones from click, tenacity, tomlkit, sqlite-utils, mistune, more-itertools, boltons and parse. The agent gets the code from before the fix and a description of the fault, and the tests of the real fix judge. A run without an answer after 20 minutes counts as failed. Both misses of Sonnet are of that kind, with the change itself done right.
- **Everyday requests:** renaming a function, taking out a feature, project rules, files in old encodings, a script that cannot succeed, questions about the code, new programs in one file, and requests that build on each other. Every task: [benchmarks/](benchmarks/README.md#koda-061-on-30-tasks).
- **Long conversation:** one program for a warehouse, built and changed over 14 requests, with rules from the beginning that hold until the end.

The tasks are our own choice and the numbers are small, so they say what you can expect and are no ranking. The check at the end is no guarantee either: the three wrong results of Haiku had all passed it. This version has not been measured with DeepSeek, the default model, and not been compared with other tools. An [older comparison](benchmarks/README.md#koda-010-opencode-and-hermes) with opencode and Hermes Agent is of koda 0.1.0, which was built differently and did worse than both in edits.

## Principles

- **One agent, one conversation.** No planner, router or reviewer stands in between, because every hand-over loses what was read. The same agent answers, investigates, edits and runs. A sub-agent gets a piece of the work and brings back a report.
- **Code holds the facts, the model judges the meaning.** Which files changed, exit codes and sizes are computed. What a person or a program has meant is never decided by a list of words, so koda works the same in every language.
- **A claim is not evidence.** The verifier reads the difference between two snapshots and koda's own record of the tools. The agent's summary counts as a claim. The verdict is a model call as well, so it is a check and not a guarantee.
- **You decide.** koda asks before it changes a file or runs a command that does more than print, until you allow that for the session. Some commands never run, not even with `--yolo`, such as `sudo` or `curl … | sh`. What a cloned repository brings along, its MCP servers, addresses and keys, counts only after you have seen it and agreed. [Safety model](docs/safety.md)
- **Nothing gets lost.** When the context window is nearly full, the agent writes down what it still needs, and a summary takes the place of the oldest part. The conversation on disk stays whole, and the agent can look up every earlier step.
- **Made for daily work.** No rule in koda is there for a benchmark or for one model.

## Architecture

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/assets/architecture-dark.svg">
    <img src="docs/assets/architecture-light.svg" alt="koda architecture, from top to bottom. koda, koda chat and koda run put a request into one conversation per session. The agent loop asks the model for a reply and runs the tools it calls. When a reply calls none, five checks look at the result: an empty answer, another language, a command that still runs, an answer without a single tool call, and a verifier that reads the diff of two snapshots, koda's own log of the tool calls and the earlier requests. The first that objects sends a note back into the same conversation. Every tool call passes limits, the deny gate, approval, the workspace sandbox and the masking of credentials. The prompt grows only at its end; when the window is nearly full, a memo, shortened old results or a summary of the oldest part make room. Conversations, snapshots and memory lie in the home folder, not in the workspace" width="860">
  </picture>
</p>

The loop asks the model for a reply and runs the tools it calls, until a reply calls none. Then the checks look at the result. The prompt only grows at its end, so the server's prompt cache holds.

| Part | Where | What it does |
|---|---|---|
| Loop | [`agent/loop.py`](src/koda/agent/loop.py) | Asks the model, runs the tools, checks the result |
| Tool calls | [`agent/calls.py`](src/koda/agent/calls.py) | Takes every call the same way: limits, deny gate, approval, snapshot, tool, output |
| Verifier | [`agent/verify.py`](src/koda/agent/verify.py) | Judges a change by the diff and the log |
| Context | [`agent/context.py`](src/koda/agent/context.py) | Makes room when the window is nearly full |
| Sub-agents | [`agent/crew.py`](src/koda/agent/crew.py) | Hands out pieces of the work and collects the reports |
| Session | [`transcript.py`](src/koda/transcript.py), [`checkpoint.py`](src/koda/checkpoint.py) | Keeps the conversation and the snapshots for the verifier and `/undo` |
| Prompts and words | [`prompts/`](src/koda/prompts), [`words/`](src/koda/words) | What the model reads, in English, and what you read, in English or Korean |
| Screen | [`tui/`](src/koda/tui) | The terminal interface, made with Textual |

Each check, how a change is judged, the context window and what koda keeps where: [docs/architecture.md](docs/architecture.md).

## More it can do

- **Sessions side by side.** One works in the background while you use another, and says when it needs you. [Features](docs/features.md#tui-and-sessions)
- **Memory and rules.** What you tell it for the future stays for the next session. Rules in `AGENTS.md` or `CLAUDE.md` and skills in `skills/` are read as well. [Memory](docs/features.md#memory)
- **Web pages.** The agent draws a page, presses its buttons, reads the errors of its scripts and compares two screens. On macOS nothing has to be installed for it. [Screen evidence](docs/visual.md)
- **MCP servers.** `koda mcp add` connects one, for all projects or for this one. [MCP](docs/features.md#mcp)

## Documentation

| Topic | Guides |
|---|---|
| Getting started | [Install](docs/install.md) · [Onboarding](docs/onboarding.md) (Korean) · [TUI guide](docs/tui.md) (Korean) |
| How it works | [Features](docs/features.md) · [Architecture](docs/architecture.md) · [Safety model](docs/safety.md) · [Screen evidence](docs/visual.md) |
| Configuration | [Settings and providers](docs/configuration.md) · [Per-provider setup](docs/providers/README.md) (Korean) · [MCP](docs/mcp/README.md) (Korean) |
| Development | [Development](docs/development.md) · [Benchmarks](benchmarks/README.md) |

What each guide covers: [docs/README.md](docs/README.md).

## License

MIT. See [LICENSE](LICENSE).
