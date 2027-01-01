"""Traces in Langfuse, one per turn."""
from __future__ import annotations

from contextlib import ExitStack, contextmanager, suppress
from contextvars import ContextVar
from threading import Lock

import langsmith
from langchain_core.callbacks import manager
from langchain_core.messages import ToolMessage
from langchain_core.runnables.config import var_child_runnable_config
from langchain_core.tracers.context import _configure_hooks, tracing_v2_callback_var

from .credentials import redact
from .config import load_langfuse_settings

# LangChain checks two retired variables, registered callback switches and debug mode outside its tracing context.
_private: ContextVar[bool] = ContextVar("koda_private", default=False)
_legacy = ("LANGCHAIN_TRACING", "LANGCHAIN_HANDLER")
_lock = Lock()
_users = 0
_original = manager.env_var_is_set
_debug = manager.get_debug


def _host_flag(name: str) -> bool:
    if _private.get() and (name in _legacy or any(hook[-1] == name for hook in _configure_hooks)):
        return False
    return _original(name)


def _host_debug() -> bool:
    return not _private.get() and _debug()


@contextmanager
def _ignore_host_flags():
    """The host can enable debugging or register a callback after this turn has begun."""
    global _users, _original, _debug
    with _lock:
        if not _users:
            _original, _debug = manager.env_var_is_set, manager.get_debug
            manager.env_var_is_set, manager.get_debug = _host_flag, _host_debug
        _users += 1
    try:
        yield
    finally:
        with _lock:
            _users -= 1
            if not _users:
                if manager.env_var_is_set is _host_flag:
                    manager.env_var_is_set = _original
                if manager.get_debug is _host_debug:
                    manager.get_debug = _debug


@contextmanager
def private_trace():
    """Keep an embedding application's traces and credentials out of a koda request."""
    with ExitStack() as restore:
        restore.callback(_private.reset, _private.set(True))
        for variable in (var_child_runnable_config, tracing_v2_callback_var, *(hook[0] for hook in _configure_hooks)):
            restore.callback(variable.reset, variable.set(None))
        with langsmith.tracing_context(enabled=False, parent=False), _ignore_host_flags():
            yield


def _masked(data, **_):
    """The tracer sees what a tool returns before koda has masked it for the model."""
    if isinstance(data, str):
        return redact(data)[0]
    if isinstance(data, dict):
        return {k: _masked(v) for k, v in data.items()}
    if isinstance(data, (list, tuple)):
        return [_masked(v) for v in data]
    return _masked(data.content) if isinstance(getattr(data, "content", None), (str, list)) else data


def masking(handler: type) -> type:
    """The handler of langfuse, which repeats the words of a tool that has failed in a field that it does not mask."""
    class Masking(handler):
        def on_tool_end(self, output, **kwargs):
            if isinstance(output, ToolMessage):
                output = output.model_copy(update={"content": _masked(output.content)})
            return super().on_tool_end(output, **kwargs)
    return Masking


class Turn:
    """What stands in the trace of a turn once it is over."""

    answer = ""
    name = ""

    def done(self, answer: str, name: str = "") -> None:
        self.answer, self.name = answer, name


class Tracer:
    def __init__(self, handler=None, client=None, host: str = "", lacks_host: bool = False):
        """lacks_host: the keys are given and the address is not, so nothing is traced."""
        self.callbacks = [handler] if handler else []
        self.lacks_host = lacks_host
        self._client, self._url = client, host or None

    @contextmanager
    def turn(self, name: str, task: str, session_id: str = ""):
        """A trace around a turn. It goes on without one when Langfuse fails, also because another version of it works in another way."""
        turn, around, span = Turn(), ExitStack(), None
        with suppress(Exception):
            if self._client:
                from langfuse import propagate_attributes
                around.enter_context(propagate_attributes(session_id=session_id))
                span = around.enter_context(self._client.start_as_current_observation(name=name, as_type="span", input=task))
                self._url = self._client.get_trace_url()
        try:
            yield turn
        finally:
            with suppress(Exception):
                if span:
                    span.update(name=turn.name or name, output=turn.answer)
            with suppress(Exception):
                around.close()

    def flush(self) -> None:
        if self._client:
            with suppress(Exception):
                self._client.flush()

    def trace_url(self) -> str | None:
        """Of the last turn."""
        return self._url


def get_tracer(env_file: str | None = None) -> Tracer:
    settings = load_langfuse_settings(env_file)
    if not settings.enabled:
        return Tracer(lacks_host=bool(settings.public_key and settings.secret_key))
    try:
        from langfuse import Langfuse
        from langfuse.langchain import CallbackHandler

        client = Langfuse(base_url=settings.host, public_key=settings.public_key, secret_key=settings.secret_key, mask=_masked)
        handler = masking(CallbackHandler)(public_key=settings.public_key)
        return Tracer(handler, client, settings.host) if client.auth_check() else Tracer()
    except Exception:
        return Tracer()
