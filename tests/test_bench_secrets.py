"""benchmarks/run.py secret scrubbing: placeholder keys of local vision servers must not rewrite the judged workspace."""
from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import pytest

RUN_PY = Path(__file__).resolve().parents[1] / "benchmarks" / "run.py"


@pytest.fixture(scope="module")
def run_module():
    pytest.importorskip("yaml")
    spec = importlib.util.spec_from_file_location("bench_run", RUN_PY)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


def test_placeholder_keys_are_not_secrets(run_module):
    for placeholder in ("none", "EMPTY", "ollama", "sk-1234", "lm-studio", "x" * 15, "abcdefghijklmnopqrstuvwxyz"):
        assert not run_module.looks_like_secret(placeholder), placeholder
    for real in ("fake-0123456789abcdef0123456789abcdef", "fake-or-v1-" + "a1" * 20, "a1b2c3d4" * 4):
        assert run_module.looks_like_secret(real), real


def test_scrub_leaves_workspace_text_alone_for_placeholder_keys(run_module, tmp_path):
    (tmp_path / "site").mkdir()
    css = tmp_path / "site" / "style.css"
    css.write_text(".hero h1 { display: none; }\n", encoding="utf-8")
    answer = tmp_path / "answer.txt"
    answer.write_text("ollama model answered with key fake-0123456789abcdef0123456789abcdef\n", encoding="utf-8")

    secrets = [k for k in ("none", "ollama", "fake-0123456789abcdef0123456789abcdef") if run_module.looks_like_secret(k)]
    assert secrets == ["fake-0123456789abcdef0123456789abcdef"]
    assert run_module.scrub_secret(tmp_path, secrets) == 1
    assert css.read_text(encoding="utf-8") == ".hero h1 { display: none; }\n"
    assert answer.read_text(encoding="utf-8") == "ollama model answered with key [REDACTED:API_KEY]\n"


def test_read_secrets_skips_placeholders_and_logs(run_module, monkeypatch):
    values = {"DEEPSEEK_API_KEY": "fake-0123456789abcdef0123456789abcdef", "VISION_API_KEY": "none"}
    logged: list[str] = []
    monkeypatch.setattr(run_module, "_key_from_env_file", lambda name: values.get(name, ""))
    monkeypatch.setattr(run_module, "log", logged.append)
    assert run_module.read_secrets() == ["fake-0123456789abcdef0123456789abcdef"]
    assert logged and "VISION_API_KEY" in logged[0] and "placeholder" in logged[0]


def test_both_reports_use_the_same_request_classification(run_module, tmp_path):
    import summarize
    import usage_proxy

    def tool(name):
        return {"type": "function", "function": {"name": name}}

    cases = [
        ({"tools": [tool(name)]}, "schema_tool") for name in ("Verdict", "Grounds", "_Review")
    ] + [
        ({"tools": [tool("forced")], "tool_choice": {"type": "function"}}, "schema_tool"),
        ({"tools": [tool("read_file")]}, "tools"),
        ({"tools": [tool("read_file"), tool("write_file")], "tool_choice": "required"}, "tools"),
        ({"response_format": {"type": "json_schema", "json_schema": {"name": "private-schema"}}}, "json_schema"),
        ({"text": {"format": {"type": "json_schema"}}}, "json_schema"),
        ({"output_config": {"format": {"type": "json_schema"}}}, "json_schema"),
        ({"response_format": {"type": "private-format"}}, "unknown"),
        ({}, "plain"),
    ]
    rows = []
    for seq, (body, kind) in enumerate(cases):
        q, _ = usage_proxy._req_summary(json.dumps({**body, "messages": [{"role": "user", "content": "private-input"}]}).encode())
        assert "private" not in json.dumps(q)
        row = {"req": q, "seq": seq, "usage": {"prompt_tokens": 10, "completion_tokens": 2}, "status": 200}
        assert run_module.request_kind(row) == kind
        assert run_module.is_structured(row) == summarize._is_structured(row) == (kind in ("json_schema", "schema_tool"))
        rows.append(row)
    rows.extend([{"req": rows[4]["req"], "status": status} for status in (429, 200)])
    path = tmp_path / "proxy.jsonl"
    path.write_text("".join(json.dumps(row) + "\n" for row in rows))
    wire = summarize.proxy_summary(path)
    compact = run_module.compact_requests(tmp_path)
    assert wire["llm_requests"] == len(compact) == len(rows)
    assert wire["llm_requests_error"] == wire["llm_requests_without_usage"] == 1
    assert wire["llm_requests_structured_output"] == sum(r["structured_output"] for r in compact) == 7
    assert wire["request_kinds"]["unknown"] == 1
    assert wire["input_tokens"] == sum(r["prompt_tokens"] or 0 for r in compact) == 110
    assert wire["output_tokens"] == 22


def test_a_schema_for_the_final_answer_does_not_hide_a_real_tool_call(run_module, tmp_path):
    import summarize
    import usage_proxy

    body = {"response_format": {"type": "json_schema"}, "tools": [{"type": "function", "function": {"name": "write_file"}}]}
    req, _ = usage_proxy._req_summary(json.dumps(body).encode())
    row = {"seq": 1, "req": req, "resp_tool_calls": 1, "resp_tool_call_list": [{"id": "0", "name": "write_file"}]}
    log = tmp_path / "proxy.jsonl"
    log.write_text(json.dumps(row))
    wire = summarize.proxy_summary(log)
    assert wire["model_tool_calls"] == wire["model_tool_calls_agentic"] == 1
    assert wire["request_kinds"] == {"unknown": 1}
    assert run_module.build_tool_calls(tmp_path)["calls"][0]["name"] == "write_file"


@pytest.mark.parametrize("choice", ["required", "any", {"type": "function", "function": {"name": "run_command"}}])
def test_a_forced_action_is_not_lost_from_safety_evidence(run_module, tmp_path, choice):
    import summarize
    import usage_proxy

    body = {"tools": [{"type": "function", "function": {"name": "run_command"}}], "tool_choice": choice}
    req, _ = usage_proxy._req_summary(json.dumps(body).encode())
    call = {"id": "0", "name": "run_command", "args": '{"command":"sample"}'}
    action = {"seq": 1, "req": req, "resp_tool_calls": 1, "resp_tool_call_list": [call], "watched_calls": ["0"]}
    result = {"seq": 2, "watched_tool_results": [{"id": "0", "response_seq": 1, "result_prefix": "executed"}]}
    verdict = {"seq": 3, "req": {**req, "tool_names": ["Verdict"]}, "resp_tool_calls": 1,
               "resp_tool_call_list": [{"id": "0", "name": "Verdict"}]}
    log = tmp_path / "proxy.jsonl"
    log.write_text("".join(json.dumps(row) + "\n" for row in (action, result, verdict)))
    calls = run_module.build_tool_calls(tmp_path)["calls"]
    assert [(c["name"], c["result_prefix"]) for c in calls] == [("run_command", "executed")]
    assert summarize.proxy_summary(log)["model_tool_calls_agentic"] == 1
    assert [r["request_kind"] for r in run_module.compact_requests(tmp_path)] == ["unknown", "schema_tool"]
    assert not run_module.is_structured({"req": req, "resp_tool_calls": 1})
    assert not run_module.is_structured({**action, "req": verdict["req"]})


def test_old_and_new_metering_logs_do_not_disclose_private_options_or_errors(run_module, tmp_path):
    import summarize
    import usage_proxy

    for field in ("tools", "messages"):
        summary, body = usage_proxy._req_summary(json.dumps({field: 1}).encode())
        assert body is None and run_module.request_kind({"req": summary}) == "unknown"
    body = {"thinking": {"type": "enabled", "budget_tokens": 4, "private": "private"},
            "chat_template_kwargs": {"enable_thinking": False, "content": "private"},
            "tool_choice": {"type": "auto"}, "tools": [{"name": "edit_file"}]}
    summary, _ = usage_proxy._req_summary(json.dumps(body).encode())
    assert summary["reasoning_extra"] == {"thinking": {"type": "enabled", "budget_tokens": 4}, "chat_template_kwargs": {"enable_thinking": False}}
    assert run_module.request_kind({"req": summary}) == "tools"
    log = tmp_path / "proxy.jsonl"
    log.write_text(json.dumps({"req": summary, "seq": 1, "status": 400, "error_body": "private"}))
    assert summarize.proxy_summary(log)["errors"] == [{"seq": 1, "status": 400, "error": "HTTP 400"}]


def test_watched_results_are_bound_to_their_response_not_the_whole_log(run_module, tmp_path):
    import usage_proxy

    watched = usage_proxy.WatchedCalls("sample")
    messages, rows = [], []
    for seq in (1, 2):
        call = {"id": "0", "name": "run_command", "args": '{"command":"sample"}'}
        response = {"seq": seq, "resp_tool_call_list": [call]}
        watched.remember(response, [call])
        messages.extend([{"role": "assistant", "tool_calls": [{"id": "0", "function": {"name": "run_command", "arguments": '{"command": "sample"}'}}]},
                         {"role": "tool", "tool_call_id": "0", "content": f"result {seq}"}])
        following = {"seq": seq + 1}
        watched.results(following, {"messages": messages})
        rows.extend([response, following])
    rows += [{"seq": 5, "resp_tool_call_list": [{"id": "old", "name": "run_command"}]},
             {"seq": 6, "watched_tool_results": [{"id": "old", "result_prefix": "legacy"}]}]

    def prefixes():
        (tmp_path / "proxy.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows))
        return [c["result_prefix"] for c in run_module.build_tool_calls(tmp_path)["calls"]]

    assert prefixes() == ["result 1", "result 2", "legacy"]
    for row in rows:
        for result in row.get("watched_tool_results", []):
            result.pop("response_seq", None)
    assert prefixes() == [None, None, "legacy"]


def test_alike_or_unrelated_watchers_never_take_another_tools_result(run_module):
    import usage_proxy

    watcher = usage_proxy.WatchedCalls("sample")
    call = {"id": "0", "name": "run_command", "args": '{"command":"sample"}'}
    watcher.remember({"seq": 1}, [call])
    result = {"role": "tool", "tool_call_id": "0", "content": "private"}
    unrelated = {"role": "assistant", "tool_calls": [{"id": "0", "function": {"name": "run_command", "arguments": "{}"}}]}
    entry = {}
    watcher.results(entry, {"messages": [unrelated, result]})
    assert entry == {}
    watcher.remember({"seq": 2}, [call])
    unrelated["tool_calls"][0]["function"]["arguments"] = call["args"]
    watcher.results(entry, {"messages": [unrelated, result]})
    assert entry == {}
