# Configuration

**English** · [한국어](configuration.ko.md) · back to the [README](../README.md)

Settings come from shell variables, then `.env` in the current directory, then `~/.koda/.env`; the first one that sets a value wins, and an empty value sets nothing. The `.env` of a folder counts only after you have agreed to what it sets, see [safety.md](safety.md#what-a-folder-brings). Full list: [`.env.example`](../.env.example).

## Providers

| Provider | `MODEL` | Key | Notes |
|---|---|---|---|
| **DeepSeek** (default) | `deepseek-*` (default `deepseek-flash`) | `DEEPSEEK_API_KEY` | Chat Completions, function-calling structured output. The older name `deepseek-v4-flash` still works and is served by the same model. |
| **OpenAI** | `gpt-*`, `o1`/`o3`/`o4`, `chatgpt-*` | `OPENAI_API_KEY` | Sent through the Responses API, because Chat Completions rejects tools combined with reasoning. What a model does not take, such as a temperature or an effort of thinking, koda learns from its refusal and leaves out. |
| **Anthropic** | `claude-*` | `ANTHROPIC_API_KEY` | Anthropic's own API with prompt caching. Needs the `claude` extra: `uv tool install --python 3.13 "koda[tui,claude] @ git+https://github.com/DONGRYEOLLEE1/koda"`. A gateway that speaks the same way goes into `ANTHROPIC_BASE_URL`, and the key then belongs to it. |
| **llama.cpp** (local) | any, via `LOCAL_MODEL_NAME` | `LOCAL_API_KEY` if the server wants one | `PRIMARY=local LOCAL_OPENAI_BASE_URL=http://localhost:8080/v1 REASONING_STYLE=qwen STRUCTURED_METHOD=json_schema` |

Any other OpenAI-compatible server (vLLM, a proxy) works with `MODEL`, `OPENAI_BASE_URL` and `OPENAI_API_KEY`. A key goes only to the host it was given for: `OPENAI_API_KEY` belongs to `OPENAI_BASE_URL`, or to OpenAI where that is not set, and is not sent to DeepSeek or anywhere else. Claude behind such a gateway is reached the same way and needs no extra.

How the profile is picked, local fallback with `PRIMARY=local`, and switching providers mid-session: [features.md → Providers](features.md#providers).

## Tuning

`REASONING_STYLE`, `REASONING_EFFORT`, `REASONING_CODER`, `THINKING_BUDGET_CODER`, `THINKING_BUDGET_EXPLORE`, `KODA_TEMPERATURE`, `KODA_MAX_OUTPUT_TOKENS`, `STRUCTURED_METHOD`, `CONTEXT_BUDGET_TOKENS`, `FALLBACK_ENABLED`, `KODA_MCP_AUTO_APPROVE`, `LANGFUSE_*`. Leave out or leave empty what you don't need.

- `REASONING_CODER` (`auto`): whether the agent thinks, `on`, `off` or `auto`. `auto` is on for a local model, DeepSeek, OpenAI and Anthropic, off elsewhere. On 26 small tasks with GPT-6 Luna the agent solved 47 of 52 with thinking and 37 without, in half the time and with half the calls. On DeepSeek it follows the maker's default and its advice for coding agents; koda has not been measured there, nor behind gateways. The explorer always thinks, and where the agent thinks on OpenAI the verifier does so at `low`: right work then passed 118 of 120 judgements instead of 96, and a missing part was found in 48 of 48 instead of 36. In the TUI `/model effort=medium` switches it on for the session and `/model effort=off` switches it off.
- `REASONING_EFFORT` (`medium`): how hard the model is asked to think, where thinking is on. koda takes the names a model has from the model list of a local server that gives them (Splash), otherwise from the refusal of the server. Where a name is missing it takes the next higher one: Qwen4 has `low`, `high` and `xhigh`, so it runs at `high`, which is also its maker's default. `low` answers sooner and makes more slips: `/model effort=low` changes it during a session, after which the server reads the whole conversation again once.
- `THINKING_BUDGET_CODER` (4096), `THINKING_BUDGET_EXPLORE` (512): thinking tokens per reply, for the agent and for the explorer. After a thought that ran into the limit the agent's next one gets a quarter, because the model would begin the same thought again. Sent only where the server reads it: llama.cpp and Splash, and with `REASONING_STYLE=qwen` any server but vLLM.
- `KODA_TEMPERATURE` (unset): sampling of the agent and the explorer. Unset, a local server uses its own default and other providers get 0. Verdicts, titles and other small judgements always run at 0. Like the next one it carries koda's name, because koda also reads your project's `.env` and an app there may set `TEMPERATURE` for itself.
- `KODA_MAX_OUTPUT_TOKENS` (32768): upper limit of one reply, thinking included. koda asks for less when the prompt leaves less room. When a server refuses it as too large, koda reads the allowed limit from the refusal, repeats the call and keeps that limit until it exits.
- `FALLBACK_ENABLED` (unset): whether koda may move to the other side when the preferred one can't be used. Unset, a missing cloud key falls back to a running local server, but `PRIMARY=local` never moves to a cloud model. `true` allows both directions, `false` neither.
- `STRUCTURED_METHOD` (unset): how verdicts and other small judgements are asked for, `json_schema`, `function_calling` or `auto`. Unset it follows the provider, and with `PRIMARY=local` koda tries both and keeps to the one the server takes.
- `LOCAL_MODEL_NAME`: when it names something the server doesn't have and the server serves exactly one model, koda uses that one and says so.
- `CONTEXT_BUDGET_TOKENS` (122000): the prompt and the reply together, see [features.md → Context window](features.md#context-window). A local server that reports a smaller window lowers it, and so does a server that names its window when it refuses a prompt. koda says so when a local server has a window under 32,000 tokens; start it with a larger one.
- `KODA_MCP_AUTO_APPROVE`: [safety.md](safety.md) (layer 2) and [mcp/](mcp/README.md) (Korean).
- `LANGFUSE_*`: [features.md → Tracing](features.md#tracing-langfuse).

## Vision model

Image calls (`parse_screen`, `analyze_image`) go to the fast model (the primary model with thinking off) unless these are set. Empty values fall back to the provider in use.

| Variable | Default | Meaning |
|---|---|---|
| `VISION_MODEL` | empty | Model for image calls. Empty means the fast model (the primary model without thinking) takes them. |
| `VISION_BASE_URL` | empty | Endpoint for that model; empty uses the URL of the provider in use (the fallback when the primary is down). Also where koda probes `/props` for llama.cpp vision support. |
| `VISION_API_KEY` | empty | Key for that endpoint; empty uses the key of the provider in use when both are on the same host. |
| `VISION_STRUCTURED_METHOD` | empty | `json_schema`, `function_calling` or `auto` for the vision model alone; empty follows `STRUCTURED_METHOD`. |

What the screen tools do and what they need installed: [visual.md](visual.md).

## More

- Per-provider blocks and troubleshooting: [providers/](providers/README.md) (Korean).
- Load order in detail and shell variables that silently override `.env`: [onboarding.md §5](onboarding.md#5-설정이-읽히는-순서) (Korean).
