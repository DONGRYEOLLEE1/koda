# Configuration

**English** · [한국어](configuration.ko.md) · back to the [README](../README.md)

Settings come from shell variables, then `.env` in the current directory, then `~/.koda/.env`; the first one that sets a value wins, and an empty value sets nothing. koda does not start with a line for one of its settings that it cannot read, such as one with a quote that is not closed. The `.env` of a folder counts only after you have agreed to what it sets, see [safety.md](safety.md#what-a-folder-brings). Full list: [`.env.example`](../.env.example).

Within one source, the current name wins over an older alias. For example, a trusted project's `OPENAI_MODEL_NAME` now overrides `MODEL` in the home file. If the project sets both, its `MODEL` wins. An empty Langfuse key in the project disables tracing even if a home key exists.

## Providers

| Provider | `MODEL` | Key | Notes |
|---|---|---|---|
| **DeepSeek** (default) | `deepseek-*` (default `deepseek-flash`) | `DEEPSEEK_API_KEY` | Chat Completions. The older name `deepseek-v4-flash` still works and is served by the same model. |
| **OpenAI** | `gpt-*`, `o1`/`o3`/`o4`, `chatgpt-*` | `OPENAI_API_KEY` | Sent through the Responses API, because Chat Completions rejects tools combined with reasoning. The model's thoughts travel with each request, encrypted. OpenAI keeps requests for a while unless told otherwise: [openai.md](providers/openai.md). |
| **Anthropic** | `claude-*` | `ANTHROPIC_API_KEY` | Anthropic's own API with prompt caching. Needs the `claude` extra: `uv tool install --python 3.13 "koda[tui,claude] @ git+https://github.com/DONGRYEOLLEE1/koda"`. A gateway that speaks the same way goes into `ANTHROPIC_BASE_URL`, and the key then belongs to it. |
| **llama.cpp** (local) | any, via `LOCAL_MODEL_NAME` | `LOCAL_API_KEY` if the server wants one | `PRIMARY=local LOCAL_OPENAI_BASE_URL=http://localhost:8080/v1`. What Qwen needs to stop thinking: [providers/llama.cpp.md](providers/llama.cpp.md) (Korean). |

Any other OpenAI-compatible server (vLLM, a proxy) works with `MODEL`, `OPENAI_BASE_URL` and `OPENAI_API_KEY`. Where an address is given it says who serves the model, whatever the model is called; a name that is not in the table needs one. A key goes only to the host it was given for: `OPENAI_API_KEY` belongs to `OPENAI_BASE_URL`, or to OpenAI where that is not set, and `DEEPSEEK_API_KEY` to DeepSeek alone. Claude behind such a gateway is reached the same way and needs no extra.

If a later settings file points to a different model or tracing server, supply that server’s keys with its address. Keys inherited from the earlier server do not carry over. When you switch models, cloud keys and server options follow only the same scheme, host and port. An explicit local model switch may keep `LOCAL_API_KEY` when only the port of a loopback address changes. For a separate image server on another port, set its own key.

`PRIMARY=local` and switching providers mid-session: [features.md → Providers](features.md#providers).

## Tuning

`REASONING_EFFORT`, `THINKING_BUDGET`, `THINKING_OFF`, `EXTRA_BODY`, `KODA_TEMPERATURE`, `KODA_MAX_OUTPUT_TOKENS`, `MODEL_SILENCE_S`, `KODA_RETRY_S`, `STRUCTURED_METHOD`, `CONTEXT_BUDGET_TOKENS`, `KODA_VERIFY`, `KODA_MAX_CALLS`, `KODA_AGENTS_AT_ONCE`, `KODA_MAX_TOOL_OUTPUT`, `KODA_MCP_AUTO_APPROVE`, `KODA_COMMAND_TIMEOUT`, `KODA_SANDBOX`, `KODA_WRITABLE`, `KODA_THEME`, `KODA_LANG`, `PROJECT_RULES_MAX_CHARS`, `KODA_MEMORY_MAX_CHARS`, `LANGFUSE_*`. Leave out or leave empty what you don't need.

When a server refuses a request (400 or 422), koda sends it again with less in it: first the optional fields go, one after the other and the one that the refusal names before the rest, and then everything but what a server has to take. What has helped holds for such requests until koda ends, and koda shows you what is left out and what the server had said.

- `REASONING_EFFORT` (unset): how hard the model is asked to think, in the word its server has for it, such as `low`, `high` or `max`. Unset it is `medium` on OpenAI and Anthropic, with `low` for the verdict, and elsewhere nothing is sent, so the model thinks as its maker has set it. `default` sends nothing anywhere, and `none` switches thinking off. What you set holds for the verdict too. During a session `/model effort=high` changes it and `/model effort=off` is `none`; the server reads the whole conversation again once after that.
- `THINKING_BUDGET` limits reasoning per reply for the main agent and sub-agents. The default is 4,096 tokens for `PRIMARY=local` and no limit elsewhere. If a local server reports a normal stop at the automatic limit, koda can ask once per turn whether work remains. That follow-up can raise the limit to 8,192 tokens if there is room. Where the server does not count reasoning apart, as llama.cpp does not, koda takes what the rest of the reply leaves of its total. For a [memo](architecture.md#the-context-window) the limit goes down to half of the reply when little room is left. Set `THINKING_BUDGET` explicitly to keep a fixed limit, or set it to `0` to remove the limit. A budget set in `EXTRA_BODY` also disables the automatic increase.
- `THINKING_OFF` (`{"reasoning_effort": "none"}`): what a request says, as JSON, to switch thinking off. koda asks for titles and other small judgements that way. Servers differ in it: Qwen on llama.cpp takes `{"chat_template_kwargs": {"enable_thinking": false}}`.
- `EXTRA_BODY` (`{}`): fields, as JSON, that go with every request to the main model as they are, for what only your server knows, such as `{"top_k": 20}`.
- `KODA_TEMPERATURE` (unset): sampling of the agent. Unset, nothing is sent and the server uses its own, because at 0 some models repeat the same call and others refuse it. Titles and small judgements run at 0 where a server takes that. Like the next one it carries koda's name, because koda also reads your project's `.env` and an app there may set `TEMPERATURE` for itself.
- `KODA_MAX_OUTPUT_TOKENS` (32000): upper limit of one reply, thinking included. koda asks for less when the prompt leaves less room, and for 8,192 at most where the answer is a title or a verdict without thinking. A server that refuses this limit gets none, so give the one it takes.
- `MODEL_SILENCE_S` (900): after so many seconds without a sign of the model server koda takes the connection for dead and asks again. Raise it for a local server that reads long prompts slowly.
- `KODA_RETRY_S` (300): how many seconds koda goes on asking a model server that does not answer or is overloaded. A server at home may have to load its model first, and a laptop leaves its network for some minutes. 0 ends the turn at the first failure.
- `STRUCTURED_METHOD` (unset): how verdicts and other answers in a given form are asked for, `json_schema` or `function_calling`. Unset it is `json_schema` on OpenAI, Anthropic and local servers, `function_calling` elsewhere. If the server rejects the output format, try the other method.
- `LOCAL_MODEL_NAME`: when it names something the server doesn't have and the server serves exactly one model, koda uses that one and says so.
- `CONTEXT_BUDGET_TOKENS` (122000): the prompt and the reply together, see [features.md → Context window](features.md#context-window). A local server that reports a smaller window lowers it. When a server refuses a prompt that should have fitted, or has a small limit per minute, set the right size here. koda says so when a local server has a window under 32,000 tokens; start it with a larger one.
- `KODA_VERIFY` defaults to `true`. Set it to `false` to skip the [change verifier](architecture.md#how-a-change-is-judged) and the short check of answers that come from reading. koda still checks answers that no tool has come back for, and reports interrupted replies.
- `KODA_MAX_CALLS` (1000): tool calls one request may make, and each of its sub-agents by itself. It stops a run that got lost; lower it for runs that nobody watches.
- `KODA_AGENTS_AT_ONCE` (unset): sub-agents that work side by side. Unset, it is 4, and 1 with a local server, where two requests at once would each run at half the speed.
- `KODA_MAX_TOOL_OUTPUT` (12000): characters of a tool result that reach the model, at most a tenth of `CONTEXT_BUDGET_TOKENS`. The whole stays readable with `read_artifact`.
- `KODA_MCP_AUTO_APPROVE` lists read-only tools that can run without asking. koda still takes a snapshot before such a call, unless the server marks the tool as read-only (`readOnlyHint`). See [safety.md](safety.md) and [mcp/](mcp/README.md) (Korean).
- `KODA_COMMAND_TIMEOUT` (60): seconds until a shell command goes on in the background as a job. The agent can ask for up to 600 in a call.
- `KODA_SANDBOX` (`on`): the guard of the operating system around shell commands, see [safety.md](safety.md) (layer 3). `off` where every command fails, as in some containers.
- `KODA_WRITABLE` (empty): further folders that a command you have approved may write to on Linux, separated as in `PATH`: `~/.gem:~/.composer`. koda knows the stores of the common package managers; with another one an installation ends with `Read-only file system`.
- `PROJECT_RULES_MAX_CHARS` (16000): characters of the rule files (`AGENTS.md`, `CLAUDE.md`), all of them together. In a window of 32,000 tokens long rules can take a third of the room; lower it there.
- `KODA_MEMORY_MAX_CHARS` (2500): characters that what koda remembers of you, and what it remembers of the project, may have each. All of it stands in every prompt.
- `KODA_THEME` (`koda-dark`): the colors of the TUI. `/theme <name>` writes it into `~/.koda/.env`, so the choice lasts.
- `KODA_LANG` (the language of the system): the language of koda's own words on the screen and in `--help`, `en` or `ko`. koda takes the first of these that is set: `KODA_LANG` in the environment, `KODA_LANG` in `~/.koda/.env`, `LC_ALL`, `LC_MESSAGES`, `LANG`. Any other language gives English. `/lang <name>` writes it into `~/.koda/.env`, and it counts from the next start. The `.env` of a project does not set it. The answers of the agent follow the language of your request, whatever stands here. A script that reads the words of `koda run` sets `KODA_LANG` for that call, because it can run in an environment without a language, as `cron` does. The exit codes are the same everywhere.
- `LANGFUSE_*`: [features.md → Tracing](features.md#tracing-langfuse).

## Vision model

Image calls use the main model with thinking off unless you set `VISION_MODEL`. If the local server explicitly reports text-only input and no vision model is set, koda omits `parse_screen` and `analyze_image`. See [screen evidence](visual.md#tools).

| Variable | Default | Meaning |
|---|---|---|
| `VISION_MODEL` | empty | Model for image calls. Set this to use a different model for images. |
| `VISION_BASE_URL` | empty | Endpoint for that model; empty uses that of the main model. As with the main model, the address says who serves it. |
| `VISION_API_KEY` | empty | Key for the image endpoint. If empty, koda uses the key for that address. Set `VISION_BASE_URL` explicitly to keep the vision key bound to that endpoint when switching the main model to another server. |
| `VISION_STRUCTURED_METHOD` | empty | `json_schema` or `function_calling` for the vision model alone; empty follows `STRUCTURED_METHOD` at the same scheme, host and port as the main model. Elsewhere the provider sets the default. |

What the screen tools do and what they need installed: [visual.md](visual.md).

## More

- Per-provider blocks and troubleshooting: [providers/](providers/README.md) (Korean).
- Load order in detail and shell variables that silently override `.env`: [onboarding.md §5](onboarding.md#5-설정이-읽히는-순서) (Korean).
