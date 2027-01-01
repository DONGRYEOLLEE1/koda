"""Choose a model and build the clients for a turn."""
from __future__ import annotations

import asyncio
import time
from contextlib import suppress
from dataclasses import dataclass

import httpx

from .claude import ClaudeChat
from .config import ModelSettings, provider_of, server_origin, switch_model
from .connections import close_connections as close_connections
from .model_policy import _fingerprint, asked_to_wait, is_transient
# Keep the names that adapters and existing clients used before the split.
from .model_policy import (
    BARE as BARE, THOUGHTS as THOUGHTS, NoReply as NoReply, ask as ask, first_thought as first_thought,
    _left_out as _left_out, _unread as _unread, _windows as _windows, ends_well as ends_well,
    explain as explain, how_lost as how_lost, is_overflow as is_overflow, model_key as model_key,
    remember_window as remember_window, settings_key as settings_key, window_of as window_of,
)
from .words import phrase


def __getattr__(name: str):
    if name in {"ReasoningChatOpenAI", "ChatOpenAI", "AIMessageChunk", "ChatGenerationChunk", "_client"}:
        from . import openai_chat
        return getattr(openai_chat, name)
    raise AttributeError(name)


# --- choosing and building models ---

@dataclass(frozen=True)
class Served:
    """A model as GET /models of a local server describes it."""

    id: str = ""
    context: int = 0
    root: str = ""          # the same for one model under several names
    text_only: bool = False

    def can_read_images(self, settings: ModelSettings) -> bool:
        """Servers need not advertise modalities. Only a known text-only model rules out image calls."""
        return bool(settings.vision_model) or not self.text_only


@dataclass(frozen=True)
class Probe:
    up: bool                            # something answered at the address
    models: tuple[Served, ...] = ()


_BUSY_S = 10            # how long a server that computes may take to say what it serves
_probed: dict[str, Probe] = {}      # what each server said last


def probe(base_url: str, api_key: str = "", timeout: float = 3.0) -> Probe:
    """What a local server says of itself. One without a list of models, or a slow one, is still up."""
    headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
    key = _fingerprint((base_url.rstrip("/"), api_key))       # different accounts can see different models
    try:
        resp = httpx.get(base_url.rstrip("/") + "/models", headers=headers, timeout=httpx.Timeout(timeout, read=_BUSY_S))
    except (httpx.ConnectError, httpx.ConnectTimeout, httpx.InvalidURL):
        return Probe(up=False)
    except httpx.ReadTimeout:       # it has its hands full
        return _probed.get(key, Probe(up=True))
    except httpx.HTTPError:
        return Probe(up=True)
    if resp.status_code != 200:
        return Probe(up=True)
    models = []
    with suppress(ValueError, AttributeError, TypeError):
        for row in resp.json().get("data") or []:
            if not isinstance(row, dict) or not row.get("id"):
                continue
            context = 0
            with suppress(ValueError, AttributeError, TypeError, OverflowError):
                context = max(0, int(row.get("context_length") or row.get("max_model_len") or (row.get("meta") or {}).get("n_ctx") or 0))
            about = row.get("architecture") if isinstance(row.get("architecture"), dict) else {}
            takes = row.get("input_modalities") or about.get("input_modalities")        # Splash says it of the model, llama.cpp of its architecture
            models.append(Served(str(row["id"]), context, str(row.get("root") or row["id"]), takes == ["text"]))
    _probed[key] = Probe(up=True, models=tuple(models))
    return _probed[key]


_SMALL_WINDOW = 32_000      # the system prompt and the tools alone take 9,000


def match_local_server(settings: ModelSettings) -> tuple[ModelSettings, Served, str]:
    """(settings that fit the running server, the model it will use, a line for the user or ""). A model in the cloud is used as it is set."""
    if settings.primary != "local":
        return settings, Served(), ""
    found, name, said = probe(settings.local_base_url, settings.local_api_key), settings.local_model, ""
    if not found.up:
        return settings, Served(), phrase("server.no_local", address=settings.local_base_url)
    if not found.models:
        return settings, Served(), ""
    model = next((m for m in found.models if m.id in (name, f"{name}:latest")), None)
    if model is None:
        if len({m.root for m in found.models}) > 1:
            return settings, Served(), phrase("server.no_such_model", model=name, models=", ".join(m.id for m in found.models[:5]))
        model = found.models[0]
        if name != "local":             # the default name means "whatever is served"
            said = phrase("server.other_model", wanted=name, served=model.id)
    changes: dict = {"local_model": model.id}
    if model.context and model.context < settings.context_budget_tokens:
        changes["context_budget_tokens"] = model.context
    if 0 < model.context < _SMALL_WINDOW:
        said = ". ".join(filter(None, [said, phrase("server.small_window", n=model.context, least=_SMALL_WINDOW)]))
    return settings.model_copy(update=changes), model, said


SHORT_OUTPUT_TOKENS = 8_192         # for titles and small judgements. Some models think before the shortest answer
_TRY_AGAIN_S = (2, 4, 8, 16)        # seconds before each next try of a call beside the conversation ...
_PATIENCE_S = 60                    # ... after this, no new retry starts. An in-flight call has its own timeout
_BUDGET_FIELDS = "thinking_budget_tokens", "thinking_token_budget"          # the limit of a thought, as llama.cpp and as vLLM and Splash call it


def thinking_for(model, room: int, longer: bool = False) -> dict:
    """Options for one reply of at most `room` tokens, half of which stay free for what it says. Only a limit that is set already changes.
    longer: the thought before this one was ended at the limit that koda sets by itself, so this one may be twice as long."""
    extra, usual = getattr(model, "extra_body", None) or {}, getattr(model, "auto_thinking_budget", 0)
    limits = {name: min(2 * usual if longer and usual else extra[name], room // 2) for name in _BUDGET_FIELDS if isinstance(extra.get(name), int)}
    return {"extra_body": {**extra, **limits}} if any(extra[name] != limit for name, limit in limits.items()) else {}


def _room_for(settings: ModelSettings, tokens: int) -> int:
    """A reply limit that also fits a small window: many servers refuse a request whose prompt and reply together are larger."""
    return max(1024, min(tokens, settings.koda_max_output_tokens, settings.context_budget_tokens // 4))


def build_model(settings: ModelSettings, tell=None, quick: bool = False, **more):
    """The model as the user has set it. tell: hears what the user should.
    quick: for titles and small judgements. It does not think, has a short limit, and gives the same answer to the same question. structured() asks
    it again, so its client does not: five tries of three requests each would make the user wait for minutes."""
    model, base, key = settings.in_use
    effort, silence = "none" if quick else settings.effort, settings.silence_s
    # A host's LangChain cache and console callbacks may serve unrelated conversations.
    more = {
        "cache": False, "verbose": False, "tell": tell,
        "max_tokens": _room_for(settings, SHORT_OUTPUT_TOKENS) if quick else settings.koda_max_output_tokens,
        **({"max_retries": 0} if quick else {}), **more,
    }
    if settings.provider == "anthropic":
        return ClaudeChat(model_name=model, base_url=base, api_key=key, reasoning_effort=effort, silence_s=silence, **more)
    from .openai_chat import ReasoningChatOpenAI, _client
    automatic = settings.primary == "local" and effort != "none" and settings.thinking_budget is None and not set(_BUDGET_FIELDS).intersection(settings.extra_body)
    if effort == "none":
        extra = {**settings.extra_body, **settings.thinking_off}
        effort = extra.pop("reasoning_effort", "")
    else:
        extra = {**dict.fromkeys(_BUDGET_FIELDS if settings.budget else (), settings.budget), **settings.extra_body}
    if own := _client():        # LangChain makes one too, for calls koda never makes, and would warn behind a proxy that its own passes it by
        more |= {"http_async_client": own, "http_socket_options": ()}
    return ReasoningChatOpenAI(
        model=model, base_url=base, api_key=key or "nothing", stream_usage=True,
        temperature=0 if quick and settings.row.get("takes_temperature", True) else settings.koda_temperature,
        reasoning_effort=effort or None,
        extra_body=extra or None,
        auto_thinking_budget=settings.budget if automatic else 0,
        use_responses_api=settings.primary != "local" and settings.use_responses_api,
        thoughts_in_every_reply=provider_of(model) == "deepseek",         # it refuses a conversation in which a reply lacks the field for its thoughts, even an empty one
        structured_method=settings.structured_method,
        stream_chunk_timeout=silence,
        request_timeout=(30.0, silence, silence, None),         # to connect, to read, to write, for a free connection
        **more)


def build_judge(settings: ModelSettings, tell=None):
    """The model for verdicts. Where an answer in a given form can be had from a model that thinks, it does: a little, or as the user has set it."""
    if not (effort := settings.row.get("judge_effort")):
        return build_model(settings, tell, quick=True)
    return build_model(settings.model_copy(update={"reasoning_effort": settings.reasoning_effort or effort}), tell, max_retries=0)


def build_vision_model(settings: ModelSettings, tell=None):
    """The model for image calls: VISION_MODEL or the main one, without thinking and with room for a long answer."""
    if settings.vision_model:
        _, main, key = settings.in_use
        base = settings.vision_base_url or main
        same = server_origin(base) == server_origin(main)           # or neither the key nor what is set for the main server goes along
        there = switch_model(settings, settings.vision_model, settings.provider if same else settings.who(base), base,
                             settings.vision_api_key or (key if same else ""))
        settings = there.model_copy(update={"structured_method": settings.vision_structured_method or there.structured_method})
    return build_model(settings, tell, quick=True, max_tokens=_room_for(settings, settings.koda_max_output_tokens))


def no_default(schema: dict) -> None:
    """For a field a model may leave out. The strict mode of OpenAI refuses a schema that names a default."""
    schema.pop("default", None)


async def structured(model, schema, messages, config=None):
    """An answer in the form of the schema. A call beside the conversation is made again while the server is away for a moment, or a dropped line would
    cost a verdict. The conversation itself waits much longer, see Loop._ask()."""
    ask, began = model.with_structured_output(schema), time.monotonic()
    for wait in _TRY_AGAIN_S:
        try:
            return await ask.ainvoke(messages, config=config)
        except Exception as e:
            pause = max(wait, asked_to_wait(e))
            if not is_transient(e) or time.monotonic() - began + pause > _PATIENCE_S:
                raise
            await asyncio.sleep(pause)
    return await ask.ainvoke(messages, config=config)


async def astructured(model, schema, messages, config=None):
    """The same, None when the server or the model gives none."""
    with suppress(Exception):
        return await structured(model, schema, messages, config)
    return None
