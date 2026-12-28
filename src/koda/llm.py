from __future__ import annotations

import asyncio
import json
import os
import re
import socket
from dataclasses import dataclass
from functools import lru_cache
from urllib.request import getproxies

import httpx
import langchain_openai.chat_models.base as langchain_base
import openai
from langchain_core.exceptions import ContextOverflowError
from langchain_core.messages import AIMessageChunk
from langchain_core.outputs import ChatGenerationChunk
from langchain_core.utils._merge import merge_lists
from langchain_openai import ChatOpenAI

from . import claude
from .claude import ClaudeChat, is_json
from .config import ModelSettings, host_of


def _thinking_of(piece) -> str:
    """The thinking in a reply or a piece of one. vLLM renamed the field to `reasoning`."""
    return piece.get("reasoning_content") or piece.get("reasoning") or ""


_CONVERT = "_convert_responses_chunk_to_generation_chunk"
_convert_event = getattr(langchain_base, _CONVERT, None)


def _event_or_failure(event, *args, **kwargs):
    """The Responses API says inside the stream why it gives up: no money left, a full window, a limit. LangChain passes over both events that do."""
    error = event if event.type == "error" else getattr(event.response, "error", None) if event.type == "response.failed" else None
    if error is not None:
        said = f"{error.code}: {error.message}"
        raise openai.APIError(said, request=httpx.Request("POST", "https://responses"), body={"code": error.code, "message": said})
    return _convert_event(event, *args, **kwargs)


if _convert_event:          # newer versions of LangChain may do this themselves, in another place
    setattr(langchain_base, _CONVERT, _event_or_failure)


class ReasoningChatOpenAI(ChatOpenAI):
    """ChatOpenAI 는 OpenAI 공식 스펙만 다뤄 서드파티(vLLM·DeepSeek·Splash)가 주는 `reasoning_content` 를 버린다. 그 필드를 additional_kwargs 에 남겨 화면에 보이고, 다음 요청에 되돌려 보낸다."""

    # Without its earlier thinking the model sees replies that did not think and stops thinking after a few steps.
    replay_reasoning: bool = False
    # DeepSeek answers 400 when any earlier reply lacks the field, even one that did not think.
    replay_empty_reasoning: bool = False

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
            if rc:  # 청크가 합쳐질 때 additional_kwargs 의 문자열은 이어 붙는다
                gen.message.additional_kwargs["reasoning_content"] = rc
        return gen

    async def _astream(self, *args, **kwargs):
        """LangChain closes unfinished JSON while it merges the chunks and drops the raw text, so half a file would look like a complete call. The ids of such calls are kept in additional_kwargs["cut_calls"]."""
        raw: list = []
        async for generation in super()._astream(*args, **kwargs):
            if pieces := getattr(generation.message, "tool_call_chunks", None):
                raw = merge_lists(raw, [dict(c) for c in pieces])       # LangChain's own merge, which also keeps calls apart that share an index
            yield generation
        if cut := [c["id"] for c in raw if not is_json(c.get("args") or "")]:
            yield ChatGenerationChunk(message=AIMessageChunk(content="", additional_kwargs={"cut_calls": cut}))

    async def _agenerate(self, *args, **kwargs):
        """The calls beside the conversation, such as a judge's. Those of the agent go through its loop, which learns in the same way."""
        while True:
            try:
                return await super()._agenerate(*args, **kwargs)
            except Exception as e:
                if learns(self, e):
                    continue
                asked = kwargs.get("max_completion_tokens") or self.max_tokens or 0
                limit = SHORT_OUTPUT_TOKENS if is_overflow(e) else output_limit(e, asked)
                if not 0 < limit < asked:
                    raise
                kwargs["max_completion_tokens"] = limit         # for this call alone: a service can allow the agent more, because its replies are streamed

    def _get_request_payload(self, input_, *, stop=None, **kwargs):
        if self.reasoning_effort:
            kwargs["reasoning_effort"] = effort_of(self.model_name, self.reasoning_effort)
        payload = super()._get_request_payload(input_, stop=stop, **kwargs)
        if not kwargs.get("reasoning_effort", True):        # a model that cannot be asked for this one
            payload.pop("reasoning_effort", None)
            payload.pop("reasoning", None)
        if self.replay_reasoning and payload.get("messages"):
            sent = [m for m in payload["messages"] if m.get("role") == "assistant"]
            stored = [m for m in self._convert_input(input_).to_messages() if m.type == "ai"]
            for out, message in zip(sent, stored, strict=False) if len(sent) == len(stored) else ():
                thinking = message.additional_kwargs.get("reasoning_content") or ""
                if thinking or self.replay_empty_reasoning:
                    out["reasoning_content"] = thinking
        _leave_out(payload, _refused.get(self.model_name, ()))         # last: it can put a message between the others
        return payload


# --- what a server does not take ---

# What koda can do without, and how a server may call it.
_FIELDS = {"temperature": r"temperature", "stream_options": r"stream_options", "parallel_tool_calls": r"parallel_tool_calls", "max_completion_tokens": r"max_completion_tokens"}
_EFFORT = re.compile(r"reasoning_content|reasoning.?effort|reasoning is mandatory|parameter:? '?reasoning\b|support thinking|thinking mode|think value", re.I)
_THOUGHTS_WANTED = re.compile(r"reasoning_content|thinking mode.{0,80}tool_choice|tool_choice.{0,80}thinking mode", re.I | re.S)
_TURNS, _ITEMS = "turns", "items"       # no fields: a template that wants a word of the assistant between a tool result and the user, and thoughts the service has not kept
_NOT_TAKEN = re.compile(r"unsupported|not support|only support|unknown|unrecognized|unexpected|not permitted|not allowed|not accept|mandatory|deprecated|cannot find field|only works in", re.I)
_TOO_MUCH = re.compile(r"too large|too high|at most|less than|maximum|exceed", re.I)        # that is a limit, see output_limit()
_ROLES = re.compile(r"roles must alternate|after role ['\"]?tool", re.I)
_LOST_ITEM = re.compile(r"item with id '?(rs|msg|fc)_\w+'? not found|without its required '?reasoning", re.I)
_refused: dict[str, set[str]] = {}      # model name -> what its server has refused. It is left out of every request from then on
_efforts_refused: dict[str, set[str]] = {}


def _sent(exc: BaseException) -> dict | None:
    """The request that was refused, where the exception has it."""
    try:
        body = json.loads(exc.request.content)      # type: ignore[attr-defined]
        return body if isinstance(body, dict) else None
    except Exception:
        return None


def learns(model, exc: BaseException) -> bool:
    """Whether the server has refused something koda can do without, so that the same request, sent again, is another one now. It is as well when a request at its side has taught koda the same meanwhile."""
    name, said, sent = getattr(model, "model_name", ""), f"{exc} {getattr(exc, 'body', '') or ''}", _sent(exc)
    if _ROLES.search(said):
        found = {_TURNS}        # llama.cpp says it with status 500
    elif _status(exc) not in (400, 404, 422) or is_overflow(exc) or re.search(r"schema for function", said, re.I):       # of a tool, whose field can have the same name
        return False
    elif _LOST_ITEM.search(said):
        found = {_ITEMS}
    elif _EFFORT.search(said) and (effort := _other_effort(model, exc, said, sent)) is not None:
        return effort
    else:
        found = {field for field, called in _FIELDS.items() if re.search(called, said, re.I)} if _NOT_TAKEN.search(said) else set()
        if _TOO_MUCH.search(said):
            found.discard("max_completion_tokens")
    new = found - _refused.get(name, set())
    _refused.setdefault(name, set()).update(new)
    return bool(new) or sent is not None and bool(found & sent.keys())


def _other_effort(model, exc: BaseException, said: str, sent: dict | None) -> bool | None:
    """The same for the effort of thinking alone: another one that the model has, or none is sent where it was this one. The other efforts stay as they are. None when the refusal is about something else."""
    name, wanted = getattr(model, "model_name", ""), getattr(model, "reasoning_effort", None) or ""
    asked = effort_of(name, wanted) if sent is None else sent.get("reasoning_effort") or (sent.get("reasoning") or {}).get("effort") or ""
    if not asked:
        return None
    if effort_of(name, wanted) != asked:
        return True
    effort = effort_instead(exc, asked, _efforts_refused.get(name, ()))
    if not effort and asked != "none" and _THOUGHTS_WANTED.search(said):        # koda has sent all it has. Work without thinking is better than none
        effort = "none"
    if not effort and not _NOT_TAKEN.search(said):
        return None
    _efforts_refused.setdefault(name, set()).add(asked)
    remember_effort(model, effort)
    return True


def _leave_out(payload: dict, refused) -> None:
    if _TURNS in refused and payload.get("messages"):
        messages, payload["messages"] = payload["messages"], []
        for before, m in zip([{}, *messages], messages):
            if before.get("role") == "tool" and m.get("role") == "user":
                payload["messages"].append({"role": "assistant", "content": "(여기까지 했다.)"})
            payload["messages"].append(m)
    if _ITEMS in refused and isinstance(payload.get("input"), list):
        payload["input"] = [{k: v for k, v in item.items() if k != "id"} for item in payload["input"] if item.get("type") != "reasoning"]
    if "max_completion_tokens" in refused and "max_completion_tokens" in payload:
        payload["max_tokens"] = payload["max_completion_tokens"]
    for field in refused:
        payload.pop(field, None)


@dataclass(frozen=True)
class Endpoint:
    """What a kind of server needs. A new server is a new row here, not another condition in the callers."""

    temperature: float | None       # for agents; None leaves sampling to the server
    replay_reasoning: bool
    coder_thinks: bool
    replay_empty: bool
    silence_s: float                # longest gap between two pieces of a reply. A local server reading a long prompt stays silent for minutes
    judge_effort: str = ""          # how hard the verifier thinks; "": not at all, because the service takes no given form of an answer together with thinking, or takes minutes for it


_LOCAL = Endpoint(None, True, True, False, 900.0)
_DEEPSEEK = Endpoint(0, True, True, True, 600.0)         # it thinks unless it is told not to, and its maker has coding agents think as hard as they can
_OPENAI = Endpoint(0, False, True, False, 600.0, "low")        # over the Responses API, which gives a model its thoughts back after a tool call. Over chat completions OpenAI refuses to let it think beside tools
_ANTHROPIC = Endpoint(None, False, True, False, 600.0)      # its thoughts are parts of the content and go back with it, see claude.py
_CLOUD = Endpoint(0, False, False, False, 600.0)
_HUNG_S = 3600.0        # a local server that has not said a byte in this time never will
_QUEUE_S = 900.0        # nor will a cloud service that only sends comments. DeepSeek keeps a request that long in its queue, and ten minutes are the most it promises


def endpoint_for(settings: ModelSettings, provider: str) -> Endpoint:
    if provider == "local":
        return _LOCAL
    if settings.cloud == "anthropic":
        return _ANTHROPIC
    if settings.provider_name == "deepseek":
        return _DEEPSEEK
    return _OPENAI if settings.use_responses_api else _CLOUD


# --- what an exception from a model call means ---

_OVERFLOW = re.compile(r"context[ _](length|window|size)|maximum context|too many tokens|(prompt|input) is too long|exceed_context", re.I)


def _kinds(exc: BaseException) -> set[str]:
    """The names of all its classes. langchain-openai raises those of the openai package, in newer versions its own that are built on them."""
    return {c.__name__ for c in type(exc).__mro__}


def _in_stream(exc: BaseException) -> bool:
    """Whether the server reported a failure inside a stream that had begun well. It has no status then. One of the Responses API is a ValueError with its code in newer versions of langchain-openai."""
    return ("APIError" in (kinds := _kinds(exc)) and not kinds & {"APIStatusError", "APIConnectionError"}
            or isinstance(exc, ValueError) and bool(re.search(r"\b(rate_limit|context_length)_exceeded\b", str(exc))))


def is_overflow(exc: BaseException) -> bool:
    """The prompt did not fit. The same request can succeed after it is shortened."""
    return isinstance(exc, ContextOverflowError) or (_status(exc) in (400, 413) or _in_stream(exc)) and bool(_OVERFLOW.search(str(exc))) or bool(_PER_MINUTE.search(str(exc)))


# More in one request, the reply it asks for included, than the account may use in a minute. It is a window like any other, and waiting does not make it wider.
_PER_MINUTE = re.compile(r"request too large.*?limit:? ([\d,]+),? requested:? ([\d,]+)", re.I | re.S)


def _status(exc: BaseException) -> int | None:
    """The HTTP status, also of an error that a server with a stream under way can only tell inside it."""
    body = getattr(exc, "body", None)
    code = getattr(exc, "status_code", None) or (body.get("code") if isinstance(body, dict) else None)
    return int(code) if str(code).isdecimal() and 400 <= int(code) < 600 else None


# "This model's maximum context length is 32768 tokens", "the available context size (32768 tokens)", "176022 tokens > 131071 maximum input tokens"
_WINDOW = re.compile(r"(?:> ?|context (?:length|size|window)(?: is| of)? ?\(?|n_ctx\W{0,4}|allowed ?\()(\d[\d,]{3,})", re.I)


def _message(exc: BaseException) -> str:
    """What the server says, without the status and the request ids around it."""
    body = getattr(exc, "body", None)
    body = body.get("error", body) if isinstance(body, dict) else body
    return str(body.get("message") or exc) if isinstance(body, dict) else str(exc)


def _numbers(found) -> list[int]:
    return [int(n.replace(",", "")) for n in found if n.strip(",")]


def named_window(exc: BaseException) -> int:
    """The context window as the server names it when it refuses a prompt, or 0."""
    if too_many := _PER_MINUTE.search(_message(exc)):
        return _numbers(too_many.groups())[0]
    return min((n for n in _numbers(_WINDOW.findall(_message(exc))) if n >= 2000), default=0)


_output_limits: dict[str, int] = {}     # model name -> what it writes at most per reply, learnt from its refusal


def output_limit(exc: BaseException, asked: int) -> int:
    """The largest reply the model allows, when that is why it refused the request. 0 for any other error."""
    if getattr(exc, "status_code", None) not in (400, 422) or not re.search(r"max_(completion_|output_)?tokens", str(exc)):
        return 0
    return max((n for n in _numbers(re.findall(r"\d[\d,]{2,}", _message(exc))) if 1024 <= n < asked), default=4096)


def remember_output_limit(model, limit: int) -> None:
    _output_limits[getattr(model, "model_name", "")] = limit


_windows: dict[str, int] = {}           # model name -> context window, learnt when a server refused a prompt that should have fitted


def remember_window(model, tokens: int) -> None:
    _windows[getattr(model, "model_name", "")] = tokens


def window_of(settings: ModelSettings, model_name: str) -> int:
    return min(settings.context_budget_tokens, _windows.get(model_name, settings.context_budget_tokens))


def reply_limit(settings: ModelSettings, model_name: str) -> int:
    return min(settings.koda_max_output_tokens, _output_limits.get(model_name, settings.koda_max_output_tokens))


EFFORTS = ("minimal", "low", "medium", "high", "xhigh", "max")
_efforts: dict[tuple[str, str], str] = {}       # (model name, an effort of thinking it has refused) -> the one it takes in its place


def nearest_effort(wanted: str, offered) -> str:
    """Models name their efforts differently: Qwen3.8 has low, medium and xhigh, Qwen4 low, high and xhigh. The next higher one that a model has, or its highest."""
    ranks = ("none", *EFFORTS)
    known, least = sorted({e for e in offered if e in EFFORTS}, key=ranks.index), ranks.index(wanted if wanted in ranks else "medium")
    return next((e for e in known if ranks.index(e) >= least), known[-1] if known else "")


def effort_instead(exc: BaseException, asked: str, refused=()) -> str:
    """The effort to ask for when the model has none of that name, which its server says with those it has. "" for any other error."""
    said = re.search(r"\b(?:supported|should be|must be one of|valid values are)\b(.*)", _message(exc), re.I | re.S)
    if _status(exc) not in (400, 422) or not said or not re.search(r"reasoning.?effort", str(exc), re.I):
        return ""
    return nearest_effort(asked, {*re.findall(r"[a-z]+", said[1].lower())} - {asked, *refused})      # some refusals repeat what they were given


def remember_effort(model, effort: str) -> None:
    """effort: what the model takes in place of the one this instance asks for."""
    _efforts[getattr(model, "model_name", ""), getattr(model, "reasoning_effort", None) or ""] = effort


def effort_of(model_name: str, effort: str) -> str:
    """The effort this model is asked for when that one is set."""
    return _efforts.get((model_name, effort), effort)


def is_transient(exc: BaseException) -> bool:
    """Nothing is wrong with the request: a dropped or stalled connection, an overloaded or restarting server."""
    status = _status(exc)
    if is_overflow(exc) or status == 402 or re.search(r"insufficient_quota|insufficient balance|spend_limit|credit_balance_exhausted", str(exc), re.I):
        return False        # waiting does not fill an account. An ordinary rate limit may link to the billing page or speak of a quota too
    if _ROLES.search(str(exc)) or re.search(r"invalid_prompt|content_policy", str(exc)):
        return False        # it would be refused for ever
    if status is not None:
        return status in (408, 409, 425, 429) or status >= 500
    return (isinstance(exc, (TimeoutError, asyncio.TimeoutError, ConnectionError))
            or bool(_kinds(exc) & {"APIConnectionError", "ModelAPIError", "TransportError"}) or _in_stream(exc))       # by name: the package of Anthropic comes with an httpx of its own, whose errors are other classes


def out_of_reach(exc: BaseException) -> bool:
    """Whether the server could not be asked at all: no network, or a service that is down. It has written nothing then, so asking again later costs nothing."""
    kinds = _kinds(exc)
    return "APIConnectionError" in kinds and "APITimeoutError" not in kinds or "ConnectError" in kinds or (_status(exc) or 0) >= 500


_LONGEST_WAIT_S = 90


def asked_to_wait(exc: BaseException) -> float:
    """Seconds after which the server wants to be asked again, from its header or its words ("Please try again in 8.64s"). 0 when it does not say."""
    headers = getattr(getattr(exc, "response", None), "headers", None) or {}
    for name, unit in (("retry-after-ms", 1000), ("retry-after", 1)):
        try:
            return min(max(0.0, float(headers[name]) / unit), _LONGEST_WAIT_S)
        except (KeyError, ValueError):      # not there, or a date
            pass
    said = re.search(r"try again in (?:(\d+)m(?!s))?(?:([\d.]+)(ms|s))?", _message(exc))
    return min(int(said[1] or 0) * 60 + float(said[2] or 0) / (1000 if said[3] == "ms" else 1), _LONGEST_WAIT_S) if said else 0.0


_WHAT_TO_DO = {
    401: "키가 틀렸거나 이 주소({where})의 키가 아닙니다. API 키를 확인하세요.",
    402: "계정의 잔액이 모자랍니다. 충전한 뒤 이어서 하세요.",
    403: "이 키로는, 또는 이 지역에서는 쓸 수 없는 모델입니다.",
    404: "모델 이름과 주소({where})를 확인하세요. chat completions 만 있는 서버라면 OPENAI_USE_RESPONSES_API=false 가 필요합니다.",
    413: "요청이 서버가 받는 크기보다 큽니다. /compact 로 대화를 줄이세요.",
    429: "요청 한도에 걸렸습니다. 잠시 뒤 이어서 하세요.",
}


def explain(exc: BaseException, settings: ModelSettings | None = None) -> str:
    """The line the user reads when a turn fails."""
    local = settings is not None and settings.primary == "local"
    where = "" if settings is None else settings.local_base_url if local else settings.openai_base_url
    if "APIConnectionError" in (kinds := _kinds(exc)) and "APITimeoutError" not in kinds or isinstance(exc, httpx.ConnectError):
        return f"모델 서버에 연결하지 못했습니다{f' ({where})' if where else ''}. " + ("서버가 떠 있는지 확인하세요." if local else "네트워크와 주소를 확인하세요.")
    status, said = _status(exc), " ".join(_message(exc).split())
    if page := re.search(r"<!doctype|<html", said, re.I):       # of a proxy in front of the server. Its title says as much as the whole of it
        title = re.search(r"<title>(.*?)</title>", said, re.I)
        said = title[1].strip() if title else said[:page.start()].strip() or "HTML 페이지"
    if status is None:
        return f"{type(exc).__name__}: {said}"
    advice = _WHAT_TO_DO.get(status, "").format(where=where or "MODEL 의 서버")
    return f"모델 서버의 답 {status}: {said[:600]}" + (f"\n{advice}" if advice else "")


# --- connections ---

_clients: dict[asyncio.AbstractEventLoop, httpx.AsyncClient] = {}


@lru_cache(maxsize=1)
def _keepalive() -> list[tuple[int, int, int]]:
    """Socket options by which the system notices within two minutes that the other end is gone, as after a laptop has slept. Those that this system takes."""
    wanted = (("SOL_SOCKET", "SO_KEEPALIVE", 1), ("IPPROTO_TCP", "TCP_KEEPIDLE", 60), ("IPPROTO_TCP", "TCP_KEEPALIVE", 60),
              ("IPPROTO_TCP", "TCP_KEEPINTVL", 10), ("IPPROTO_TCP", "TCP_KEEPCNT", 3), ("IPPROTO_TCP", "TCP_USER_TIMEOUT", 120_000))
    taken = []
    with socket.socket() as probe:
        for level, name, value in wanted:
            option = getattr(socket, level), getattr(socket, name, -1), value
            try:
                probe.setsockopt(*option)
            except OSError:
                continue
            taken.append(option)
    return taken


def _client() -> httpx.AsyncClient | None:
    """A connection belongs to the event loop it was opened in, and every turn has a loop of its own. The client that LangChain shares in the whole process would hand a turn the open connections of the last one, or of another session at work: the server gets the request and answers it, and nobody can read the answer. None where no loop runs."""
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return None
    if os.environ.get("OPENAI_PROXY"):      # LangChain makes a client for it, and refuses another beside it
        return None
    if loop not in _clients:
        for known in list(_clients):
            if known.is_closed():
                _clients.pop(known, None)
        own = {} if getproxies() else {"transport": httpx.AsyncHTTPTransport(socket_options=_keepalive())}      # httpx follows the proxies of the system only with its own transport
        _clients[loop] = httpx.AsyncClient(timeout=None, follow_redirects=True, **own)
    return _clients[loop]


async def close_connections() -> None:
    """At the end of the work that had this event loop."""
    await claude.close_connections()
    if client := _clients.pop(asyncio.get_running_loop(), None):
        await client.aclose()


# --- choosing and building models ---

def _chat(model: str, base_url: str, api_key: str, **kw) -> ReasoningChatOpenAI:
    """모든 엔드포인트가 OpenAI 호환이라 이 한 클래스로 만든다."""
    own = _client()
    if own is not None:     # LangChain makes a second client, for calls koda never makes, and would warn at every start behind a proxy that this one passes it by
        kw["http_socket_options"] = ()
    return ReasoningChatOpenAI(model=model, base_url=base_url, api_key=api_key or "nothing", stream_usage=True, http_async_client=own, **kw)


@dataclass(frozen=True)
class Served:
    """A model as GET /models of a local server describes it."""

    id: str = ""
    context: int = 0
    engine: str = ""
    root: str = ""
    efforts: tuple[str, ...] = ()       # of thinking, where the server tells


@dataclass(frozen=True)
class Probe:
    up: bool                            # something answered at the address
    healthy: bool = False               # ... with a list of models
    models: tuple[Served, ...] = ()


_BUSY_S = 10            # how long a server that computes may take to say what it serves
_probed: dict[str, Probe] = {}      # what each server said last


def probe(base_url: str, api_key: str = "", timeout: float = 3.0) -> Probe:
    """로컬 엔드포인트가 살아 있는지 확인하고 서빙 중인 모델을 읽는다. 인증이 있는 게이트웨이(LiteLLM 등)는 키 없이 401 이라 키를 실어 보낸다. A server without a model list, or a slow one, is still up."""
    headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
    try:
        resp = httpx.get(base_url.rstrip("/") + "/models", headers=headers, timeout=httpx.Timeout(timeout, read=_BUSY_S))
    except (httpx.ConnectError, httpx.ConnectTimeout, httpx.InvalidURL):
        return Probe(up=False)
    except httpx.ReadTimeout:       # it is there and has its hands full. That is no reason to send the conversation to another provider
        return _probed.get(base_url, Probe(up=True, healthy=True))
    except httpx.HTTPError:
        return Probe(up=True)
    if resp.status_code != 200:
        return Probe(up=True)
    models = []
    try:
        for row in resp.json().get("data") or []:
            context = row.get("context_length") or row.get("max_model_len") or (row.get("meta") or {}).get("n_ctx") or 0
            efforts = (row.get("reasoning") or {}).get("efforts") or ()
            models.append(Served(str(row.get("id") or ""), int(context), str(row.get("owned_by") or "").lower(), str(row.get("root") or ""), tuple(map(str, efforts))))
    except (ValueError, AttributeError, TypeError):
        pass
    _probed[base_url] = Probe(up=True, healthy=True, models=tuple(m for m in models if m.id))
    return _probed[base_url]


def _health(base_url: str, api_key: str = "", timeout: float = 3.0) -> bool:
    return probe(base_url, api_key, timeout).healthy


def select_provider(settings: ModelSettings, health=_health) -> tuple[str, str]:
    """규칙 코드는 판단하지 않고 키 유무·헬스체크로 provider 만 고른다. primary 가 못 쓰이면 폴백이 허용된 경우에만 반대쪽으로 간다."""
    if settings.primary == "openai":
        if settings.cloud_key:
            return "openai", "openai key present"
        if settings.may_fall_back and health(settings.local_base_url, settings.local_api_key):
            return "local", "no openai key -> local fallback"
        return "openai", "no openai key, no local fallback"
    if health(settings.local_base_url, settings.local_api_key):
        return "local", "local healthy"
    if settings.may_fall_back and settings.cloud_key:
        return "openai", "local unavailable -> openai fallback"
    return "local", "local unhealthy, no fallback"


_SMALL_WINDOW = 32_000      # the system prompt and the tools alone take 9,000


def match_local_server(settings: ModelSettings, found: Probe | None = None) -> tuple[ModelSettings, Served, str]:
    """(settings that fit the running server, the model it will use, a line for the user or ""). A stale model name in .env would otherwise fail every turn with a bare 404. found: what the server has said just now."""
    found = found or probe(settings.local_base_url, settings.local_api_key)
    if not found.up:
        return settings, Served(), f"로컬 모델 서버가 응답하지 않는다: {settings.local_base_url}"
    if not found.models:
        return settings, Served(), ""
    said, name = "", settings.local_model
    model = next((m for m in found.models if m.id in (name, f"{name}:latest")), None)
    if model is None:
        if len({m.root or m.id for m in found.models}) > 1:
            return settings, Served(), f"서버에 {name} 이(가) 없다. 사용 가능: {', '.join(m.id for m in found.models[:5])}"
        model = found.models[0]         # one model, possibly under several names
        if name != "local":             # the default name means "whatever is served"
            said = f"설정한 모델 {name} 대신 서버가 띄운 {model.id} 을(를) 쓴다"
    changes: dict = {"local_model": model.id} if model.id != name else {}
    if model.context and model.context < settings.context_budget_tokens:
        changes["context_budget_tokens"] = model.context
    if settings.reasoning_effort not in ("none", *model.efforts) and (effort := nearest_effort(settings.reasoning_effort, model.efforts)):      # none: no thinking at all, as koda asks for it itself
        changes["reasoning_effort"] = effort
    if 0 < model.context < _SMALL_WINDOW:
        said = ". ".join(filter(None, [said, f"서버의 컨텍스트 창이 {model.context:,}토큰뿐이라 조금만 길어져도 일을 이어 가기 어렵다. {_SMALL_WINDOW:,} 이상으로 띄우는 것을 권한다"]))
    return (settings.model_copy(update=changes) if changes else settings), model, said


def asks_local_server(settings: ModelSettings) -> bool:
    """Whether the choice of a model depends on the local server."""
    return settings.primary == "local" or not settings.cloud_key and settings.may_fall_back


def build_model(settings: ModelSettings, found: Probe | None = None):
    """(chat_model, provider, reason). Claude 만 자기 API 로 말하고, 나머지는 모두 OpenAI 호환이라 base_url/api_key/model 만 바꾼다. found: what the local server has said just now."""
    provider, reason = select_provider(settings, (lambda *_: found.healthy) if found else _health)
    if provider == "local":
        settings, _, _ = match_local_server(settings, found)
    if provider == "openai":
        base, key, model = settings.openai_base_url, settings.cloud_key, settings.openai_model
    else:
        base, key, model = settings.local_base_url, settings.local_api_key, settings.local_model
    needs = endpoint_for(settings, provider)
    if needs is _ANTHROPIC:
        return ClaudeChat(model_name=model, openai_api_base=base, openai_api_key=key, max_tokens=reply_limit(settings, model), request_timeout=needs.silence_s), provider, reason
    if needs is _DEEPSEEK:
        _refused.setdefault(model, set()).add("max_completion_tokens")        # it knows this as max_tokens alone, and says nothing: a reply would end at its own 8,000
    chat = _chat(
        model, base, key,
        temperature=0,
        max_tokens=reply_limit(settings, model),
        use_responses_api=settings.use_responses_api if provider == "openai" else False,
        replay_reasoning=needs.replay_reasoning,
        replay_empty_reasoning=needs.replay_empty,
        stream_chunk_timeout=needs.silence_s if provider == "local" else _QUEUE_S,
        request_timeout=(30.0, silence := _HUNG_S if provider == "local" else needs.silence_s, silence, None),       # to connect, to read, to write, for a free connection. The Timeout of httpx is another class in newer versions of openai
    )
    return chat, provider, reason


# Vision parses list up to 80 elements with text, which does not fit the limit of the short calls.
VISION_MAX_OUTPUT_TOKENS = 16384
# Verdicts, titles and the review for the memory.
SHORT_OUTPUT_TOKENS = 4096
JUDGE_OUTPUT_TOKENS = 12_000        # its thoughts count too


def _room_for(settings: ModelSettings, tokens: int) -> int:
    """A reply limit that also fits a small window: many servers refuse a request whose prompt and reply together are larger."""
    return max(1024, min(tokens, settings.context_budget_tokens // 4))


def build_vision_model(settings: ModelSettings, fallback, provider: str = ""):
    """The model for image calls. Without VISION_MODEL the fallback (the fast model) is returned as is.
    VISION_BASE_URL and VISION_API_KEY default to the endpoint and key of `provider`, the one
    select_provider actually chose (fallback included); without it, of PRIMARY. The key goes to no other host."""
    if not settings.vision_model:
        room = _room_for(settings, VISION_MAX_OUTPUT_TOKENS)
        return fallback if getattr(fallback, "max_tokens", None) in (None, room) else fallback.model_copy(update={"max_tokens": room})
    if (provider or settings.primary) == "local":
        base, key = settings.local_base_url, settings.local_api_key
    else:
        base, key = settings.openai_base_url, settings.cloud_key
    if host_of(settings.vision_base_url or base) != host_of(base):
        key = ""
    base, key = settings.vision_base_url or base, settings.vision_api_key or key
    if host_of(base) == claude.HOST:
        key = key or settings.anthropic_api_key
        return ClaudeChat(model_name=settings.vision_model, openai_api_base=base, openai_api_key=key, max_tokens=_room_for(settings, VISION_MAX_OUTPUT_TOKENS), reasoning_effort="low")
    return _chat(
        settings.vision_model, base, key,
        temperature=0, max_tokens=_room_for(settings, VISION_MAX_OUTPUT_TOKENS), use_responses_api=False,
        request_timeout=(30.0, silence := _HUNG_S if (provider or settings.primary) == "local" else _QUEUE_S, silence, None),
    )


# The field each engine reads as the limit of one reply's thinking, by the owned_by of its /models answer. vLLM is left out: it answers 400 to its own field in common setups.
_BUDGET_FIELD = {"splash": "thinking_token_budget", "llamacpp": "thinking_budget_tokens"}


def reasoning_params(settings: ModelSettings, enabled: bool, budget: int = 0, engine: str = "") -> dict:
    """엔드포인트가 존중하는 reasoning 파라미터만 조립한다. 미지원(off)이면 빈 dict. 알 수 없는 필드를 실어 보내 400 으로 거절당하지 않게 한다."""
    field = _BUDGET_FIELD.get(engine, "")
    if settings.reasoning_style == "qwen":  # llama.cpp 는 chat_template 인자로 사고를 켜고 끈다
        extra: dict = {"chat_template_kwargs": {"enable_thinking": enabled}}
        if enabled and budget and engine != "vllm":
            extra[field or _BUDGET_FIELD["llamacpp"]] = budget  # 최상위 요청 파라미터 (chat_template_kwargs 밖!)
        return {"extra_body": extra}
    if settings.reasoning_style == "effort":  # vLLM·OpenAI gpt-5 계열은 등급으로 제어한다
        # langchain_openai 의 정식 필드라 extra_body 우회가 필요 없다(Responses API 로도 변환된다).
        params: dict = {"reasoning_effort": settings.reasoning_effort if enabled else "none"}
        if enabled and budget and field:
            params["extra_body"] = {field: budget}
        return params
    return {}


_SAME = object()


def _derive(model, settings: ModelSettings, enabled: bool, budget: int = 0, engine: str = "", temperature=_SAME, **changes):
    """reasoning·샘플링 설정만 바꾼 새 인스턴스. bind() 가 아니라 재생성인 이유는 extra_body 가 bind_tools() 를 통과할 때 소실되기 때문이다."""
    if isinstance(model, ClaudeChat):
        return model.with_effort(settings.reasoning_effort if enabled else "", **changes)
    params = reasoning_params(settings, enabled, budget, engine)
    if not params and temperature is _SAME:
        changes = {k: v for k, v in changes.items() if getattr(model, k, v) != v}
        return model.model_copy(update=changes) if changes else model  # 미지원 엔드포인트. 바꿀 파라미터가 없으면 새 인스턴스를 만들지 않는다
    api_key = model.openai_api_key
    if hasattr(api_key, "get_secret_value"):
        api_key = api_key.get_secret_value()
    return _chat(
        model.model_name, model.openai_api_base, api_key,
        **{"temperature": model.temperature if temperature is _SAME else temperature,
           "max_tokens": model.max_tokens,
           "use_responses_api": bool(getattr(model, "use_responses_api", False)),
           "replay_reasoning": getattr(model, "replay_reasoning", False),
           "replay_empty_reasoning": getattr(model, "replay_empty_reasoning", False),
           "stream_chunk_timeout": getattr(model, "stream_chunk_timeout", None),
           "request_timeout": getattr(model, "request_timeout", None),
           **params, **changes},
    )


# 구조화 출력 방식은 강제력이 센 순서로 시도한다. json_schema 는 문법으로 형식을 강제하지만
# 지원하는 엔드포인트가 적고, function_calling 은 tools API 라 훨씬 널리 통한다.
STRUCTURED_METHODS = ("json_schema", "function_calling")

# 이 프로세스에서 미지원이 확인된 (모델, method). 400 은 능력 부재라 재시도해도 결과가 같으므로,
# 한 번 겪은 뒤로는 건너뛰어 턴마다 같은 400 왕복을 반복하지 않는다.
_UNSUPPORTED_METHODS: set[tuple[str, str]] = set()

# STRUCTURED_METHOD 로 고정된 방식. 탐색 자체를 없애 첫 턴의 400 한 번까지 제거한다.
_METHOD_OVERRIDE: tuple[str, ...] | None = None


def set_structured_method(method: str) -> None:
    """구조화 출력 방식을 고정한다(빈 값·auto 면 자동 탐색). run_task 진입 시 설정에서 1회 반영한다."""
    global _METHOD_OVERRIDE
    _METHOD_OVERRIDE = (method,) if method and method != "auto" else None


def _remember_if_unsupported(model_name: str, method: str, exc: Exception) -> None:
    """400(능력 부재)만 기억한다. 네트워크·타임아웃 같은 일시 오류나 컨텍스트 초과를 캐시하면 그 방식이 영구히 죽는다."""
    if getattr(exc, "status_code", None) == 400 and not is_overflow(exc):
        _UNSUPPORTED_METHODS.add((model_name, method))


def no_default(schema: dict) -> None:
    """For a field a model may leave out. The strict mode of OpenAI refuses a schema that names a default."""
    schema.pop("default", None)


async def astructured(model, schema, messages, config=None, methods=None, remember=True, errors=None):
    """Structured output by the first method the endpoint accepts. None when all fail, so the caller falls back to text.

    remember=False keeps a failure out of _UNSUPPORTED_METHODS: a vision call can get a 400 for the
    image rather than the method, and must not switch the text calls off that method. errors, when
    given a list, receives every exception caught so the caller can tell why nothing came back.
    """
    name = getattr(model, "model_name", "") or ""
    methods, refused = methods or _METHOD_OVERRIDE or STRUCTURED_METHODS, []
    for method in methods:
        if (name, method) in _UNSUPPORTED_METHODS and len(methods) > 1:
            continue
        try:
            answer = await model.with_structured_output(schema, method=method).ainvoke(messages, config=config)
        except Exception as e:
            if errors is not None:
                errors.append(e)
            refused.append((method, e))
            continue
        for m, e in refused if remember else ():       # the same text went through another way, so it was the method the server refused and not the text
            _remember_if_unsupported(name, m, e)
        return answer
    return None


def _no_think(model, settings: ModelSettings):
    """reasoning 비활성 인스턴스. 판정·제목처럼 짧고 형식이 정해진 호출에 쓴다."""
    return _derive(model, settings, enabled=False, max_tokens=min(model.max_tokens or SHORT_OUTPUT_TOKENS, _room_for(settings, SHORT_OUTPUT_TOKENS)))


def judge_model(model, settings: ModelSettings, provider: str):
    """The model of the verifier. With a little thought GPT-6 Luna let right work pass 118 times of 120 instead of 96 and found a missing part 48 times of 48 instead of 36."""
    effort = endpoint_for(settings, provider).judge_effort
    if not effort or settings.reasoning_style != "effort" or settings.reasoning_effort == "none" or not coder_thinks(settings, provider):
        return _no_think(model, settings)
    return _derive(model, settings.model_copy(update={"reasoning_effort": effort}), enabled=True, max_tokens=min(model.max_tokens or JUDGE_OUTPUT_TOKENS, _room_for(settings, JUDGE_OUTPUT_TOKENS)))


def agent_model(model, settings: ModelSettings, provider: str, think: bool, budget: int = 0, engine: str = ""):
    """The model of a tool-calling agent: the endpoint's own sampling instead of temperature 0, and a limit on thinking where the server takes one."""
    temperature = settings.koda_temperature if settings.koda_temperature is not None else endpoint_for(settings, provider).temperature
    # No retries inside the client: the agent's own retry waits longer and tells the user.
    return _derive(model, settings, enabled=think, budget=budget, engine=engine, temperature=temperature, max_retries=0)


def coder_thinks(settings: ModelSettings, provider: str) -> bool:
    return settings.reasoning_coder == "on" or (settings.reasoning_coder == "auto" and endpoint_for(settings, provider).coder_thinks)


def thought_limit(settings: ModelSettings, provider: str, engine: str = "") -> int:
    """Tokens after which the server cuts a thought of the agent, 0 where koda sends it no limit: a long thought has come to its own end there."""
    budget = settings.thinking_budget_coder if coder_thinks(settings, provider) else 0
    return budget if budget > 0 and budget in (reasoning_params(settings, True, budget, engine).get("extra_body") or {}).values() else 0
