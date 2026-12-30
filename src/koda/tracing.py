"""Traces in Langfuse, one per turn."""
from __future__ import annotations

from contextlib import ExitStack, contextmanager, suppress

import langsmith
from langchain_core.callbacks import manager
from langchain_core.messages import ToolMessage

from .artifacts import redact
from .config import load_langfuse_settings

# LangChain sends whole conversations to LangSmith wherever LANGSMITH_TRACING is set, and there it is meant for an app that the user writes.
langsmith.configure(enabled=False)
# And with LANGCHAIN_TRACING, the name of this variable in older versions, it refuses every request.
manager.env_var_is_set = lambda name: False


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
