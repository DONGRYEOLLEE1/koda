from __future__ import annotations

import asyncio
import hashlib
import os
import re
import time
from contextlib import aclosing, suppress
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any
from urllib.parse import urlsplit
from urllib.request import getproxies

import httpx
from langchain_core.exceptions import ContextOverflowError
from langchain_core.messages import AIMessageChunk
from langchain_core.outputs import ChatGenerationChunk
from langchain_core.utils._merge import merge_lists
from langchain_openai import ChatOpenAI
from langchain_openai.chat_models._client_utils import _default_socket_options

from . import claude
from .claude import ClaudeChat, is_json
from .config import ModelSettings, WrongSettings, host_of, in_the_way, provider_of, switch_model, unsendable
from .credentials import redact
from .words import known, phrase, unforeseen


def _thinking_of(piece) -> str:
    """The thinking in a reply or a piece of one. vLLM renamed the field to `reasoning`."""
    return piece.get("reasoning_content") or piece.get("reasoning") or ""


class NoReply(Exception):
    """What has come with a 200 holds nothing of a model: another program is at the address, or the end of it is missing."""


class ReasoningChatOpenAI(ChatOpenAI):
    """ChatOpenAI knows what OpenAI documents. This adds what the other servers that speak like it need."""

    # Without its earlier thinking a model sees replies that did not think and stops thinking after a few steps, so what a server gives goes back to it.
    # DeepSeek even answers 400 when any earlier reply lacks the field, also one without a thought.
    thoughts_in_every_reply: bool = False
    auto_thinking_budget: int = 0       # only a default set by koda can be raised for a second try
    # How this server is asked for an answer in a given form: json_schema or function_calling.
    structured_method: str = "function_calling"
    # What the user should hear.
    tell: Any = None

    def with_structured_output(self, schema, *, method=None, **kwargs):
        return super().with_structured_output(schema, method=method or self.structured_method, **kwargs)

    def _create_chat_result(self, response, generation_info=None):
        result = super()._create_chat_result(response, generation_info)
        msg = getattr(response, "choices", None) and response.choices[0].message
        rc = getattr(msg, "reasoning_content", None) or _thinking_of(getattr(msg, "model_extra", None) or {})
        if rc and result.generations:
            result.generations[0].message.additional_kwargs["reasoning_content"] = rc
        return result

    def _convert_chunk_to_generation_chunk(self, chunk, default_chunk_class, base_generation_info):
        gen = super()._convert_chunk_to_generation_chunk(chunk, default_chunk_class, base_generation_info)
        choices = chunk.get("choices") or []
        if gen is not None and choices and isinstance(gen.message, AIMessageChunk):
            rc = _thinking_of(choices[0].get("delta") or {})
            if rc:          # strings in additional_kwargs are joined when the chunks are
                gen.message.additional_kwargs["reasoning_content"] = rc
        return gen

    async def _astream(self, *args, **kwargs):
        """LangChain closes unfinished JSON while it merges the chunks and drops the raw text, so half a file would look like a complete call. The ids of such calls are kept in additional_kwargs["cut_calls"]."""
        send = super()._astream

        async def opened(left_out: tuple):
            stream = send(*args, left_out=left_out, **kwargs)
            return stream, await anext(stream, None)

        stream, generation = await self._ask(opened, args[0], kwargs)
        if generation is None:
            raise NoReply
        raw: list = []
        async with aclosing(stream):
            while generation is not None:
                if pieces := getattr(generation.message, "tool_call_chunks", None):
                    raw = merge_lists(raw, [dict(c) for c in pieces])       # LangChain's own merge, which also keeps calls apart that share an index
                yield generation
                generation = await anext(stream, None)
        if cut := [c["id"] for c in raw if not is_json(c.get("args") or "")]:
            yield ChatGenerationChunk(message=AIMessageChunk(content="", additional_kwargs={"cut_calls": cut}))

    async def _agenerate(self, *args, **kwargs):
        send = super()._agenerate
        return await self._ask(lambda left_out: send(*args, left_out=left_out, **kwargs), args[0], kwargs)

    def _ask(self, send, messages, kwargs):
        said = {"temperature": self.temperature is not None, "reasoning_effort": self.reasoning_effort}
        limit = "max_output_tokens" if self.use_responses_api else "max_tokens"         # the last to go, because some models find no end without it
        extra = kwargs.get("extra_body", self.extra_body)
        optional = (*(name for name, here in said.items() if here), *(extra or ()), limit)
        kind = (model_key(self), self.temperature, self.reasoning_effort, _fingerprint(extra))
        forced = bool(kwargs.get("response_format")) or kwargs.get("tool_choice") not in (None, "auto", "none")
        return ask(send, kind, optional, forced, self.tell, first_thought(messages))

    def _get_request_payload(self, input_, *, stop=None, left_out=(), **kwargs):
        payload = super()._get_request_payload(input_, stop=stop, **kwargs)
        if "messages" in payload:           # chat completions
            payload["messages"] = self._as_wanted(payload["messages"], self._convert_input(input_).to_messages(), left_out == BARE)
            if limit := payload.pop("max_completion_tokens", None):         # OpenAI's new name for it, which many servers do not know
                payload["max_tokens"] = limit
        elif left_out == BARE or {THOUGHTS, "reasoning_effort"} & {*left_out}:         # a service refuses the thoughts of another model, and items it no longer has
            payload["input"] = [{k: v for k, v in item.items() if k != "id"} for item in payload["input"] if item.get("type") != "reasoning"]
        if left_out == BARE:
            return {k: v for k, v in payload.items() if k in _NEEDED}
        gone = {*left_out, *(("reasoning",) if "reasoning_effort" in left_out else ())}
        extra = {k: v for k, v in (payload.pop("extra_body", None) or {}).items() if k not in gone}
        return {k: v for k, v in payload.items() if k not in gone} | ({"extra_body": extra} if extra else {})

    def _as_wanted(self, sent: list[dict], told: list, bare: bool) -> list[dict]:
        """The messages with the thoughts of the model, and a word of the assistant between the result of a tool and the user, as some templates want it."""
        out, thinks = [], self.thoughts_in_every_reply
        for message, said in zip(sent, told, strict=True):
            if message["role"] == "user" and out and out[-1]["role"] == "tool":
                out.append({"role": "assistant", "content": "...", **({"reasoning_content": ""} if thinks else {})})
            if message["role"] == "assistant":
                thought = said.additional_kwargs.get("reasoning_content") or ""
                thinks = thinks or bool(thought) and not bare           # from the first one on, so that the beginning of the conversation never changes
                if thinks:
                    message["reasoning_content"] = thought
            out.append(message)
        return out


# --- what koda learns about a model ---

def _fingerprint(value) -> str:
    return hashlib.sha256(repr(value).encode("utf-8", "replace")).hexdigest()


def _model_key(address: str, name: str, anthropic: bool, responses: bool) -> str:
    """The same key for a client and the settings that build it. Only this opaque id belongs in a transcript."""
    if not address and not name:
        return ""
    url = urlsplit(address)
    host = url.netloc.rpartition("@")[2].lower()
    if url.scheme in ("http", "https"):
        host = host.removesuffix(":443" if url.scheme == "https" else ":80")
    path = url.path.rstrip("/")
    if anthropic:
        path = path.removesuffix("/v1")       # the client adds it itself
    protocol = "messages" if anthropic else "responses" if responses else "chat"
    return _fingerprint((url.scheme, host, path, protocol, name))


def model_key(model) -> str:
    address = getattr(model, "openai_api_base", None) or getattr(model, "base_url", "")
    return _model_key(str(address or ""), getattr(model, "model_name", ""), isinstance(model, ClaudeChat), bool(getattr(model, "use_responses_api", False)))


def settings_key(settings: ModelSettings, model_name: str) -> str:
    """model_name is the id the server actually serves, which can differ from the requested name."""
    local = settings.primary == "local"
    return _model_key(settings.local_base_url if local else settings.base_url, model_name, settings.provider == "anthropic", not local and bool(settings.use_responses_api))


# --- what a server does not take ---

BARE = ("*",)           # everything is left out but what a server has to take
THOUGHTS = "koda:thoughts"     # what the model has thought in this conversation, or another one before /model
_NEEDED = {"model", "messages", "input", "tools", "tool_choice", "stream", "store", "response_format", "text", "text_format"}
_unread: set[tuple] = set()       # the first thought of each conversation whose thoughts this server has refused
_left_out: dict[tuple, tuple] = {}          # kind of request (address, model, and how it is asked to think) -> what its server does not take, until koda ends


def first_thought(messages) -> str:
    """The signature or the id of the first thought in a conversation that only its service can read, "" when there is none."""
    blocks = (b for m in messages if isinstance(m.content, list) for b in m.content if isinstance(b, dict))
    return next((str(b.get("signature") or b.get("id") or b.get("data")) for b in blocks if b.get("type") in ("reasoning", "thinking", "redacted_thinking")), "")


async def ask(send, kind: tuple, optional: tuple, forced: bool, tell=None, thought: str = ""):
    """What send(left_out) returns for the first request that the server takes. After each refusal an optional field goes, the one it names or else the next,
    and at last all that a server need not take. What has helped holds for every request of this kind.

    forced: a form of the answer is asked for. It can be what was refused, so nothing is learnt then, and there are no steps in between.
    thought: see first_thought(). The thoughts go first, and for this conversation alone.
    """
    left_out, refused = _left_out.get(kind, ()), None
    key = (kind, _fingerprint(thought)) if thought else None
    if key and left_out != BARE:
        optional = (THOUGHTS, *optional)
        left_out += (THOUGHTS,) * (key in _unread)
    while True:
        try:
            answer = await send(left_out)
            break
        except Exception as e:
            if _status(e) not in (400, 422) or is_overflow(e):
                raise
            refused = refused or e
            if left_out == BARE:
                raise refused
            rest = [name for name in optional if name not in left_out and not forced]
            named = [name for name in rest if name in str(e)]
            left_out = (*left_out, (named or rest)[0]) if rest else BARE
    if refused and not forced:
        if key and THOUGHTS in left_out:
            _unread.add(key)
        if learnt := tuple(name for name in left_out if name != THOUGHTS):
            _left_out[kind] = learnt
        if tell:
            what = phrase("server.all_options") if left_out == BARE else ", ".join(phrase("server.thoughts") if name == THOUGHTS else name for name in left_out)
            tell(phrase("server.left_out", what=what, answer=_message(refused)[:200]))
    return answer


# --- what an exception from a model call means ---

# What services call a prompt that does not fit, and how those say it that have no name for it.
_TOO_LONG_CODES = {"context_length_exceeded", "exceed_context_size_error", "request_too_large"}
_TOO_LONG = re.compile("|".join((
    r"context.?(length|window|size|limit)",
    r"(prompt|input) is too long",
    r"(prompt|input) (length|exceeds)",
    r"token count .{0,20}exceeds",
    r"model token limit",
    r"request too large",       # for the tokens an account may use in a minute. Waiting never helps
)), re.I)
# Errors with these names stay the same however often one asks, whatever their status is.
_NO_CREDIT = {"insufficient_quota", "billing_hard_limit_reached", "credit_balance_exhausted"}
_FINAL_CODES = _NO_CREDIT | {"invalid_prompt", "content_policy_violation"}


def _kinds(exc: BaseException) -> set[str]:
    """The names of all its classes. langchain-openai raises its own, which are built on those of the openai package."""
    return {c.__name__ for c in type(exc).__mro__}


def _error(exc: BaseException) -> dict:
    """The error as the service describes it."""
    body = getattr(exc, "body", None)
    error = body.get("error", body) if isinstance(body, dict) else None
    return error if isinstance(error, dict) else {}


_IN_A_STREAM = re.compile(r"ResponseError\(.*?message=(['\"])(.*?)\1, ")         # what LangChain raises for a failure that the Responses API tells inside a stream


def _message(exc: BaseException) -> str:
    """What the server says, without the status and the request ids around it."""
    told = _IN_A_STREAM.search(str(exc)) if isinstance(exc, ValueError) else None
    return told[2] if told else str(_error(exc).get("message") or exc)


def _codes(exc: BaseException) -> set[str]:
    """The names the service has for the error. LangChain makes a ValueError of an event of the Responses API, with the name at the front of its text."""
    named = {str(_error(exc).get(field)) for field in ("code", "type")}
    return named | set(re.findall(r"\w+", str(exc)[:100])) if isinstance(exc, ValueError) else named


def _status(exc: BaseException) -> int | None:
    """The HTTP status, also of an error that a server with a stream under way can only tell inside it."""
    code = getattr(exc, "status_code", None) or _error(exc).get("code")
    return int(code) if str(code).isdecimal() and 400 <= int(code) < 600 else None


def is_overflow(exc: BaseException) -> bool:
    """The prompt did not fit. The same request can succeed after it is shortened."""
    if isinstance(exc, ContextOverflowError) or _status(exc) == 413 or _codes(exc) & _TOO_LONG_CODES:
        return True
    return _status(exc) in (None, 400, 422, 429) and bool(_TOO_LONG.search(_message(exc)))


ends_well: dict[str, bool] = {}         # whether this model's server said how its last reply ended
_windows: dict[str, int] = {}           # a context window learnt when a server refused a prompt that should have fitted


def remember_window(model, tokens: int) -> None:
    _windows[model_key(model)] = tokens


def window_of(settings: ModelSettings, model_name: str) -> int:
    return min(settings.context_budget_tokens, _windows.get(settings_key(settings, model_name), settings.context_budget_tokens))


def is_transient(exc: BaseException) -> bool:
    """Nothing is wrong with the request: a dropped or stalled connection, an overloaded or restarting server."""
    if is_overflow(exc) or _codes(exc) & _FINAL_CODES:
        return False
    if (status := _status(exc)) is not None:
        return status in (408, 409, 425, 429) or status >= 500
    # What a server says inside a stream that had begun well has no status. By name, because the package of Anthropic has errors of its own.
    broke = isinstance(exc, (TimeoutError, ConnectionError)) or bool(_kinds(exc) & {"APIError", "ModelAPIError", "TransportError"})
    return broke or bool(_codes(exc) & {"rate_limit_exceeded", "server_is_overloaded", "slow_down"})


def how_lost(exc: BaseException) -> str:
    """What has become of a call that is tried again, for the event `lost`: silent, unreached, cut, or the status the server has answered with and what it says."""
    kinds = _kinds(exc)
    if kinds & {"APITimeoutError", "StreamChunkTimeoutError", "TimeoutError"}:
        return "silent"
    if kinds & {"APIConnectionError", "ConnectError"}:
        return "unreached"
    said = redact(" ".join(str(_error(exc).get("message") or "").split())[:200])[0]
    return ", ".join(filter(None, [str(status), said])) if (status := _status(exc)) else "cut"


def asked_to_wait(exc: BaseException) -> float:
    """Seconds after which the server wants to be asked again, as its headers say. 0 when they do not."""
    headers = getattr(getattr(exc, "response", None), "headers", None) or {}
    for name, unit in (("retry-after-ms", 1000), ("retry-after", 1)):
        with suppress(KeyError, ValueError):      # not there, or a date
            return max(0.0, float(headers[name]) / unit)
    return 0.0


def explain(exc: BaseException, settings: ModelSettings | None = None) -> str:
    """The line the user reads when a turn fails."""
    kinds, where = _kinds(exc), redact(settings.in_use[1])[0] if settings else ""
    if isinstance(exc, WrongSettings):         # somebody has changed them while koda was open
        return str(exc)
    if isinstance(exc, NoReply):
        return phrase("server.no_reply", where=where or phrase("server.of_the_model"))
    if settings and (wrong := unsendable(settings)):
        return wrong
    if wrong := in_the_way(exc):
        return wrong
    if kinds & {"APITimeoutError", "StreamChunkTimeoutError"}:
        return phrase("server.silent")
    if kinds & {"APIConnectionError", "ConnectError"}:
        local = settings is not None and settings.primary == "local"
        return phrase("server.not_reached_local" if local else "server.not_reached", where=f" ({where})" if where else "")
    status, said = _status(exc), redact(" ".join(_message(exc).split())[:600])[0]           # a service can repeat the key it refuses
    if status is None:
        return unforeseen(exc) if isinstance(exc, OSError) else f"{type(exc).__name__}: {said}"
    number = 402 if _codes(exc) & _NO_CREDIT else status
    named = status == 400 and _error(exc).get("message")            # it can have many causes, and the server has just said which
    advice = phrase(f"server.advice.{number}", where=where or phrase("server.of_the_model")) if known(f"server.advice.{number}") and not named else ""
    if wait := asked_to_wait(exc):
        advice = phrase("server.later", at=f"{datetime.now() + timedelta(seconds=wait):%H:%M}")
    return phrase("server.answered", status=status, answer=said) + (f"\n{advice}" if advice else "")


# --- connections ---

_clients: dict[asyncio.AbstractEventLoop, httpx.AsyncClient] = {}


def _client() -> httpx.AsyncClient | None:
    """A connection belongs to the event loop it was opened in, and every turn has a loop of its own. None where no loop runs.

    The client that LangChain shares in the whole process would hand a turn the open connections of another one, whose answers nobody can read.
    """
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return None
    if os.environ.get("OPENAI_PROXY"):      # LangChain makes a client for it, and refuses another beside it
        return None
    if loop not in _clients:
        for older in list(_clients):
            if older.is_closed():
                _clients.pop(older, None)
        # With LangChain's options the system notices that the other end is gone. httpx follows the proxies of the system only with its own transport.
        own = {} if getproxies() else {"transport": httpx.AsyncHTTPTransport(socket_options=_default_socket_options())}
        _clients[loop] = httpx.AsyncClient(timeout=None, follow_redirects=True, **own)
    return _clients[loop]


async def close_connections() -> None:
    """At the end of the work that had this event loop."""
    await claude.close_connections()
    if client := _clients.pop(asyncio.get_running_loop(), None):
        await client.aclose()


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
_PATIENCE_S = 60                    # ... and all the time it may take, because the user waits for the answer meanwhile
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
    more = {"max_tokens": _room_for(settings, SHORT_OUTPUT_TOKENS) if quick else settings.koda_max_output_tokens, "tell": tell, **({"max_retries": 0} if quick else {}), **more}
    if settings.provider == "anthropic":
        return ClaudeChat(model_name=model, base_url=base, api_key=key, reasoning_effort=effort, silence_s=silence, **more)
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
        same = host_of(base) == host_of(main)           # or neither the key nor what is set for the main server goes along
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
