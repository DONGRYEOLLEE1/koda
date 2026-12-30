from __future__ import annotations

from contextlib import contextmanager
from types import SimpleNamespace

import pytest
from langchain_core.messages import ToolMessage

from koda.tracing import Tracer, get_tracer, masking


def test_the_words_of_a_failed_tool_are_masked_before_they_are_traced():
    seen, secret = [], "ghp_" + "a1" * 12

    class Handler:
        def on_tool_end(self, output, **kwargs):
            seen.append(output)

    for content in (f"token {secret} was refused", [{"type": "text", "text": f"token {secret} was refused"}]):
        masking(Handler)().on_tool_end(ToolMessage(content, tool_call_id="c", status="error"), run_id=1)
        assert secret not in str(seen[-1].content) and "was refused" in str(seen[-1].content) and seen[-1].status == "error"



@pytest.mark.parametrize("given, lacks_host", [
    ("", False), ("LANGFUSE_PUBLIC_KEY=p\n", False), ("LANGFUSE_HOST=http://lf\n", False), ("LANGFUSE_PUBLIC_KEY=p\nLANGFUSE_SECRET_KEY=s\n", True),
])
def test_without_an_address_and_both_keys_nothing_is_traced(tmp_path, given, lacks_host):
    (tmp_path / ".env").write_text(given)
    tracer = get_tracer(env_file=str(tmp_path / ".env"))
    assert tracer.callbacks == [] and tracer.trace_url() is None and tracer.lacks_host is lacks_host
    with tracer.turn("제목", "질의") as turn:
        turn.done("답변")
    tracer.flush()


def _client(log, without=""):
    """What koda uses of Langfuse, but for one thing that another version may not have."""
    @contextmanager
    def start(**kw):
        log.append(("start", kw["name"], kw["input"]))
        yield SimpleNamespace(**{k: v for k, v in {"update": lambda **kw: log.append(("update", kw["name"], kw["output"]))}.items() if k != without})
        log.append(("end",))

    parts = {"start_as_current_observation": start, "get_trace_url": lambda: "http://lf/traces/t", "flush": lambda: log.append(("flush",))}
    return SimpleNamespace(**{k: v for k, v in parts.items() if k != without})


def test_a_turn_is_a_trace_with_its_request_its_title_and_its_answer():
    log = []
    tracer = Tracer(handler=object(), client=_client(log), host="http://lf")
    with tracer.turn("질의 앞부분", "질의", session_id="s1") as turn:
        turn.done("답변", name="확정 제목")
    assert log == [("start", "질의 앞부분", "질의"), ("update", "확정 제목", "답변"), ("end",)] and tracer.trace_url() == "http://lf/traces/t"
    log.clear()
    with tracer.turn("세션 제목", "질의2") as turn:
        turn.done("답변2")
    assert log[1] == ("update", "세션 제목", "답변2")


@pytest.mark.parametrize("without", ["update", "start_as_current_observation", "get_trace_url", "flush"])
def test_another_version_of_langfuse_does_not_fail_a_turn(without):
    log = []
    tracer = Tracer(handler=object(), client=_client(log, without), host="http://lf")
    with tracer.turn("제목", "질의", session_id="s1") as turn:
        turn.done("답변")
    tracer.flush()
    assert (("end",) in log) is (without != "start_as_current_observation")
    with pytest.raises(KeyError, match="of the turn"), tracer.turn("제목", "질의"):
        raise KeyError("of the turn")


def test_no_conversation_goes_to_langsmith_because_of_the_environment(monkeypatch):
    """The variables are there for an app that the user writes."""
    from langchain_core.tracers.context import _tracing_v2_is_enabled

    import koda.tracing  # noqa: F401
    for name in ("LANGSMITH_TRACING", "LANGCHAIN_TRACING_V2"):
        monkeypatch.setenv(name, "true")
    assert not _tracing_v2_is_enabled()


def test_the_older_variable_of_langchain_ends_no_request(monkeypatch):
    from langchain_core.callbacks import CallbackManager

    import koda.tracing  # noqa: F401
    monkeypatch.setenv("LANGCHAIN_TRACING", "true")
    assert CallbackManager.configure() is not None
