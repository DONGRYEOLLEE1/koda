"""Request negotiation, model identity and error classification shared by the two clients.

Window and option observations live for the process. The request key includes the endpoint,
protocol and model. A refusal of signed thoughts applies only to the matching conversation.
"""
from __future__ import annotations

import hashlib
import json
import re
from contextlib import suppress
from datetime import datetime, timedelta
from urllib.parse import urlsplit

from langchain_core.exceptions import ContextOverflowError

from .config import ModelSettings, WrongSettings, in_the_way, unsendable
from .credentials import redact
from .words import known, phrase, unforeseen


def is_json(text: str) -> bool:
    try:
        json.loads(text or "{}", strict=False)      # the rule LangChain reads calls by: a raw line break inside a string is a slip, not a cut
        return True
    except ValueError:
        return False


class NoReply(Exception):
    """What has come with a 200 holds nothing of a model: another program is at the address, or the end of it is missing."""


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
    return _model_key(str(address or ""), getattr(model, "model_name", ""), getattr(model, "_llm_type", "") == "claude", bool(getattr(model, "use_responses_api", False)))


def settings_key(settings: ModelSettings, model_name: str) -> str:
    """model_name is the id the server actually serves, which can differ from the requested name."""
    local = settings.primary == "local"
    return _model_key(settings.local_base_url if local else settings.base_url, model_name, settings.provider == "anthropic", not local and bool(settings.use_responses_api))


# --- what a server does not take ---

BARE = ("*",)           # everything is left out but what a server has to take
THOUGHTS = "koda:thoughts"     # what the model has thought in this conversation, or another one before /model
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
