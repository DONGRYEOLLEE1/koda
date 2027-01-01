from __future__ import annotations

import asyncio
from contextlib import contextmanager
from contextvars import ContextVar, copy_context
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

    from koda.tracing import private_trace
    for name in ("LANGSMITH_TRACING", "LANGCHAIN_TRACING_V2"):
        monkeypatch.setenv(name, "true")
    with private_trace():
        assert not _tracing_v2_is_enabled()


@pytest.mark.parametrize("variable", ["LANGCHAIN_TRACING", "LANGCHAIN_HANDLER"])
def test_the_older_variable_of_langchain_ends_no_request(monkeypatch, variable):
    from langchain_core.callbacks import CallbackManager

    from koda.tracing import private_trace
    monkeypatch.setenv(variable, "true")
    with private_trace():
        assert CallbackManager.configure() is not None


def test_tracing_scope_leaves_other_tasks_and_the_host_alone(monkeypatch):
    import langsmith
    from langchain_core.callbacks import manager
    from langchain_core.tracers.context import _tracing_v2_is_enabled
    from koda.tracing import private_trace

    monkeypatch.setenv("LANGCHAIN_TRACING", "true")
    original = manager.env_var_is_set
    with langsmith.tracing_context(enabled=True):
        host = copy_context()
        with private_trace():
            assert not _tracing_v2_is_enabled()
            assert host.run(_tracing_v2_is_enabled)
            with private_trace():
                assert not manager.env_var_is_set("LANGCHAIN_TRACING")
                assert host.run(manager.env_var_is_set, "LANGCHAIN_TRACING")
        assert _tracing_v2_is_enabled()
    assert manager.env_var_is_set is original


def test_an_embedded_title_does_not_reach_the_hosts_callbacks():
    from harness import ScriptedModel, says
    from langchain_core.callbacks import BaseCallbackHandler
    from langchain_core.runnables.config import var_child_runnable_config
    from langchain_core.tracers.context import collect_runs

    from koda.agent.title import make_title

    heard = []

    class Host(BaseCallbackHandler):
        def on_chat_model_start(self, serialized, messages, **kwargs):
            heard.append(messages[0][-1].content)

    host = {"callbacks": [Host()], "tags": ["outside"], "metadata": {"origin": "outside"}}
    token = var_child_runnable_config.set(host)
    try:
        with collect_runs() as collector:
            model = ScriptedModel(steps=[says("Private")])
            assert asyncio.run(make_title("Private request", model=model)) == "Private"
            assert not heard and not collector.traced_runs and var_child_runnable_config.get() is host
            asyncio.run(model.ainvoke([("system", "Host"), ("human", "Outside")]))
            assert heard == ["Outside"] and len(collector.traced_runs) == 1
    finally:
        var_child_runnable_config.reset(token)


def test_host_debug_and_extension_flags_are_local_even_on_failure(monkeypatch):
    from langchain_core.callbacks import BaseCallbackHandler, CallbackManager, manager
    from langchain_core.tracers.context import _configure_hooks

    from koda.tracing import private_trace

    switch = "TEST_HOST_CALLBACK"
    original = manager.env_var_is_set
    debug = lambda: True
    monkeypatch.setenv(switch, "true")
    monkeypatch.setattr(manager, "get_debug", debug)
    _configure_hooks.append((ContextVar("test_handler", default=None), False, BaseCallbackHandler, switch))
    try:
        host = copy_context()
        with pytest.raises(RuntimeError, match="intentional"), private_trace():
            explicit = BaseCallbackHandler()
            assert CallbackManager.configure([explicit]).handlers == [explicit]
            assert host.run(manager.env_var_is_set, switch) and host.run(manager.get_debug)
            raise RuntimeError("intentional")
        assert manager.env_var_is_set is original and manager.get_debug is debug
    finally:
        _configure_hooks.pop()


def test_host_can_enable_debug_and_tracing_while_a_turn_is_in_progress(monkeypatch):
    from langchain_core.callbacks import BaseCallbackHandler, CallbackManager, manager
    from langchain_core.globals import get_debug, set_debug
    from langchain_core.tracers.context import _configure_hooks

    from koda.tracing import private_trace

    switch = "TEST_LATE_CALLBACK"
    for name in ("LANGCHAIN_TRACING", "LANGCHAIN_HANDLER", switch):
        monkeypatch.delenv(name, raising=False)
    host, before = copy_context(), get_debug()
    original = manager.env_var_is_set, manager.get_debug
    hook = ContextVar("late_handler", default=None), False, BaseCallbackHandler, switch
    try:
        set_debug(False)
        with private_trace():
            host.run(set_debug, True)
            _configure_hooks.append(hook)
            monkeypatch.setenv(switch, "true")
            monkeypatch.setenv("LANGCHAIN_TRACING", "true")
            assert host.run(manager.get_debug) and host.run(manager.env_var_is_set, switch)
            assert host.run(manager.env_var_is_set, "LANGCHAIN_TRACING")
            assert not CallbackManager.configure().handlers
        assert (manager.env_var_is_set, manager.get_debug) == original
        assert get_debug() and manager.env_var_is_set("LANGCHAIN_TRACING")
    finally:
        if hook in _configure_hooks:
            _configure_hooks.remove(hook)
        set_debug(before)
