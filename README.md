<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/assets/logo-dark.svg">
    <img src="docs/assets/logo-light.svg" alt="koda" width="184">
  </picture>
</p>

<p align="center"><strong>A terminal coding agent that checks its work against the diff and tool logs.</strong></p>

<p align="center">
  <a href="#quick-start">Quick start</a> ·
  <a href="docs/README.md">Docs</a> ·
  <a href="benchmarks/README.md#koda-061-on-30-tasks">Benchmarks</a> ·
  <a href="README.ko.md">한국어</a>
</p>

<p align="center">
  <img src="docs/assets/koda-demo.gif" width="760" alt="koda finds a missing day in a monthly report, shows the proposed fix for approval, then runs the tests.">
  <br><sub>Fixing a report that skipped December 31. Recorded with Claude Sonnet 5.6, with pauses shortened.</sub>
</p>

## Quick start

Install with [uv](https://docs.astral.sh/uv/) and Git on macOS, Linux or WSL2. [Other ways to install](docs/install.md)

```sh
uv tool install --python 3.13 "koda[tui,claude] @ git+https://github.com/DONGRYEOLLEE1/koda"
```

Open a terminal in your project folder. Pick one setup and run the commands inside.

<details>
<summary><strong>OpenAI</strong></summary>

```sh
export MODEL=gpt-6-luna
export OPENAI_API_KEY="your-api-key"
koda
```

</details>

<details>
<summary><strong>Anthropic</strong></summary>

```sh
export MODEL=claude-sonnet-5-6
export ANTHROPIC_API_KEY="your-api-key"
koda
```

</details>

<details>
<summary><strong>Local server</strong> · llama.cpp or vLLM</summary>

Start a server with a model that supports tool calls. Use its address below.

```sh
export PRIMARY=local
export LOCAL_OPENAI_BASE_URL=http://localhost:8080/v1
koda
```

</details>

Save the settings in [`~/.koda/.env`](docs/configuration.md#providers) to reuse them. Type `/model` to switch models during a session.

## Try it in your project

> Find the tests for this project and run them. If one fails, explain why before changing anything.

Review the proposed diff or edit a command before it runs. After a change, koda compares the diff and tool logs with your request. If it finds a missed requirement, it gets one more try.

- **Pick up where you left off.** Run `koda -c` in the same folder to resume your last session.
- **Take a change back.** Type `/undo` to review which files you can restore.
- **Ask a one-off question.** Run `koda run "Where does this project load its configuration?"` from the shell.

## Models and benchmarks

Performance work on koda mainly used `qwen4`, `muse-glimmer-1.5`, `gpt-6-luna`, `haiku-5.5` and `sonnet-5.6`. The [30-task evaluation for koda 0.6.1](benchmarks/README.md#koda-061-on-30-tasks) covers Haiku and Sonnet. It includes cases where koda's own check missed an error.

[Features](docs/features.md) · [Safety](docs/safety.md) · [Architecture](docs/architecture.md) · [Development](docs/development.md) · [MIT license](LICENSE)
