from __future__ import annotations

import asyncio
import os
import time

import httpx
import pytest
from harness import Run, calls, says
from langchain.agents.middleware import ModelRetryMiddleware
from langchain_core.messages import AIMessage

import koda.agents.specs as S
from koda.agents.graph import _build_graph
from koda.workspace import Workspace

EDIT = ("edit_file", {"path": "a.py", "old": "x = 1", "new": "x = 2"})
TEST = ("run_command", {"command": "grep -c 'x = 2' a.py"})


@pytest.fixture
def ws(tmp_path):
    (tmp_path / "a.py").write_text("x = 1\n")
    return tmp_path


class Dropped(httpx.RemoteProtocolError):
    pass


@pytest.fixture
def no_wait(monkeypatch):
    real = S._retry_model

    def quick(on_event):
        m = real(on_event)
        return ModelRetryMiddleware(max_retries=m.max_retries, retry_on=m.retry_on, on_failure="error", initial_delay=0.0, jitter=False)

    monkeypatch.setattr(S, "_retry_model", quick)


# --- one conversation from request to settled answer ---

def test_edit_check_answer(ws):
    run = Run(ws, [calls(EDIT), calls(TEST), says("고쳤다")])
    r = run()
    assert (r["answer"], r["verdict"], r["retries"]) == ("고쳤다", "pass", 0)
    assert (ws / "a.py").read_text() == "x = 2\n"
    assert [p for p in run.phases if not p.startswith("tool:")] == ["route", "edit", "verify"]
    assert "M a.py" in run.model.judged[0] and "+x = 2" in run.model.judged[0]


def test_failed_verdict_continues_the_same_conversation(ws):
    run = Run(ws, [calls(EDIT), says("끝"), calls(("write_file", {"path": "b.py", "content": "y"})), says("b.py 도 만들었다")], verdicts=["fail", "pass"])
    r = run()
    assert (r["answer"], r["verdict"], r["retries"]) == ("b.py 도 만들었다", "pass", 1)
    third = run.texts(2)
    assert "고쳐줘" in third and "끝" in third and any("수정함: a.py" in t for t in third)       # request, first answer and first edit are all still there
    assert "빠진 요구" in third[-1] and run.notes(2) == ["verify"]


def test_second_failed_verdict_ends_the_turn(ws):
    run = Run(ws, [calls(EDIT), says("끝")], verdicts=["fail"])
    r = run()
    assert (r["verdict"], r["retries"], len(run.model.judged)) == ("fail", 1, 2)


def test_retry_after_a_nudge_keeps_the_work_done_after_it(ws):
    # The measured prototype went back to the conversation from before the nudge, in which nothing had been done.
    run = Run(ws, [says("다 했습니다"), calls(EDIT), says("고쳤다"), says("확인했다")], verdicts=["fail", "pass"])
    r = run()
    assert r["answer"] == "확인했다"
    assert any("수정함: a.py" in t for t in run.texts(3)) and run.notes(3) == ["no_tool", "verify"]


# --- answers that must not stand ---

def test_claim_without_any_tool_is_sent_back_once_then_fails(ws):
    run = Run(ws, [says("테스트 10건을 추가하고 커밋했습니다.")])
    r = run()
    assert r["verdict"] == "fail" and "실행된 도구가 없고" in r["verify_detail"]
    assert "retry:도구 미사용" in run.phases and run.notes(1) == ["no_tool"] and not run.model.judged    # no model is asked whether nothing happened


def test_rejected_claim_does_not_come_back_as_the_answer(ws, no_wait):
    claim = says("테스트 10건을 추가하고 커밋했습니다.")
    with pytest.raises(httpx.TransportError):               # the server dies after koda sent the claim back
        Run(ws, [claim, Dropped("down")])()
    run = Run(ws, [claim, calls(EDIT), says(""), says(""), says("x 를 2 로 바꿨다")])
    assert run()["answer"] == "x 를 2 로 바꿨다"


def test_words_in_front_of_a_call_are_no_answer(ws, monkeypatch):
    monkeypatch.setitem(S.AGENTS, "coder", S.AgentSpec("coder", S.make_all_tools, max_steps=1))
    first = calls(EDIT, text="먼저 파일을 보겠습니다.")
    run = Run(ws, [first, first, first, first, says("x 를 2 로 바꿨다")])
    assert run()["answer"] == "x 를 2 로 바꿨다"


def test_empty_answer_continues_with_tools(ws):
    run = Run(ws, [calls(("read_file", {"path": "a.py"})), says(""), calls(EDIT), says("고쳤다")])
    assert run()["answer"] == "고쳤다"
    assert run.notes(2) == ["empty"] and (ws / "a.py").read_text() == "x = 2\n"


def test_answer_that_stays_empty_is_reported_without_more_tools(ws):
    run = Run(ws, [calls(EDIT), says(""), says(""), says("x 를 2 로 바꿨다")])
    r = run()
    assert (r["answer"], r["verdict"]) == ("x 를 2 로 바꿨다", "pass")
    assert [o.get("tool_choice") for o in run.model.options] == [None, None, None, "none"]


def test_verifier_that_breaks_decides_nothing(ws):
    run = Run(ws, [calls(EDIT), says("끝"), RuntimeError("judge down")], verdicts=[RuntimeError("down")])
    r = run()
    assert (r["verdict"], r["retries"]) == ("unverified", 0)


# --- replies that cannot be used as they are ---

def test_cut_write_is_not_run(ws):
    whole = "<html>" + "a" * 3000
    run = Run(ws, [calls(("write_file", {"path": "a.py", "content": whole}), finish="length"), calls(("write_file", {"path": "a.py", "content": "part 1"})), says("나눠 썼다")])
    assert run()["answer"] == "나눠 썼다"
    assert (ws / "a.py").read_text() == "part 1"
    second = run.model.requests[1]
    assert "출력 한도에서 잘려" in second[-1].text and len(str(second[-2].tool_calls)) < 1000     # the cut text does not fill the context


def test_cut_replies_do_not_go_on_forever(ws):
    run = Run(ws, [calls(EDIT, finish="length")])
    run()
    assert len(run.model.requests) < 10 and (ws / "a.py").read_text() == "x = 1\n"


def test_broken_json_goes_back_to_the_model(ws):
    broken = AIMessage("", invalid_tool_calls=[{"name": "edit_file", "args": '{"path": "a.py", "old": "\\d"', "id": "bad", "error": "Invalid \\escape", "type": "invalid_tool_call"}],
                       response_metadata={"finish_reason": "tool_calls"})
    run = Run(ws, [broken, calls(EDIT), says("고쳤다")])
    assert run()["answer"] == "고쳤다"
    assert "올바른 JSON 이 아니라" in run.model.requests[1][-1].text


def test_call_with_unfinished_arguments_is_not_run_even_if_the_server_says_nothing(ws):
    half = calls(("write_file", {"path": "a.py", "content": "LIMIT = 10"}), ("read_file", {"path": "a.py"}))
    half.additional_kwargs["cut_calls"] = [half.tool_calls[0]["id"]]
    run = Run(ws, [half, says("끝")])
    run()
    assert (ws / "a.py").read_text() == "x = 1\n"
    results = [m.text for m in run.model.requests[1] if m.type == "tool"]
    assert any("잘려" in t for t in results) and any("x = 1" in t for t in results)      # the intact read of the same reply ran


def test_intact_call_next_to_a_broken_one_still_runs(ws):
    mixed = calls(EDIT)
    mixed.invalid_tool_calls = [{"name": "read_file", "args": "{", "id": "bad", "error": "x", "type": "invalid_tool_call"}]
    run = Run(ws, [mixed, says("고쳤다")])
    run()
    assert (ws / "a.py").read_text() == "x = 2\n"


def test_thinking_that_used_up_the_reply_is_dropped(ws):
    run = Run(ws, [says("", finish="length", reasoning_content="생각 " * 5000), calls(EDIT), says("고쳤다")])
    assert run()["answer"] == "고쳤다"
    assert run.notes(1) == ["cut"] and not any(m.additional_kwargs.get("reasoning_content") for m in run.model.requests[1])


def test_cut_answer_is_continued_and_joined(ws):
    run = Run(ws, [says("앞부분 ", finish="length"), says("뒷부분")], route="read")
    assert run()["answer"] == "앞부분 뒷부분"


def test_cut_answer_is_joined_across_a_reply_that_was_all_thinking(ws):
    run = Run(ws, [says("앞부분 ", finish="length"), says("", finish="length", reasoning_content="생각"), says("뒷부분")], route="read")
    assert run()["answer"] == "앞부분 뒷부분"


# --- a person says no ---

def test_a_no_is_asked_for_once(ws):
    asked = []
    run = Run(ws, [calls(("run_command", {"command": "python3 -c 'print(1)'"})), says("거부되어 실행하지 않았다")], approver=lambda n, a: asked.append(n), verdicts=["fail"])
    r = run()
    assert asked == ["run_command"] and r["retries"] == 0 and r["verdict"] == "unverified"
    assert run.log.declined and "print(1)" in run.log.digest() and not run.log.calls


def test_waiting_for_an_approval_does_not_block_cancelling(ws):
    async def main():
        run = Run(ws, [calls(EDIT), says("끝")], approver=lambda n, a: time.sleep(1.5) or True)
        task = asyncio.create_task(run.go())
        await asyncio.sleep(0.8)
        task.cancel()
        t0 = time.monotonic()
        with pytest.raises(asyncio.CancelledError):
            await task
        return time.monotonic() - t0

    assert asyncio.run(main()) < 0.5
    assert (ws / "a.py").read_text() == "x = 1\n"


# --- tools ---

def test_tool_that_raises_answers_with_the_error(ws):
    (ws / "a.py").chmod(0)
    try:
        run = Run(ws, [calls(("read_file", {"path": "a.py"}), ("write_file", {"path": "../out.txt", "content": "x"})), says("못 읽었다")])
        run()
    finally:
        (ws / "a.py").chmod(0o644)
    results = [m.text for m in run.model.requests[1] if m.type == "tool"]
    assert results[0].startswith("오류: PermissionError") and "워크스페이스 밖" in results[1]


def test_calls_of_one_reply_run_in_order(ws):
    (ws / "many.txt").write_text("".join(f"line {i}\n" for i in range(12)))
    edits = [("edit_file", {"path": "many.txt", "old": f"line {i}\n", "new": f"LINE {i}\n"}) for i in range(12)]
    run = Run(ws, [calls(*edits, ("run_command", {"command": "grep -c LINE many.txt"}), ("read_file", {"path": "many.txt"})), says("끝")])
    run()
    assert (ws / "many.txt").read_text() == "".join(f"LINE {i}\n" for i in range(12))
    results = [m.text for m in run.model.requests[1] if m.type == "tool"]
    assert results[12] == "exit_code=0\n12" and results[13].count("LINE") == 12


def test_calls_run_in_order_when_every_reply_numbers_them_from_zero(ws):
    (ws / "n.txt").write_text("".join(f"line {i}\n" for i in range(6)))

    def reply(old, new):
        m = calls(*[("edit_file", {"path": "n.txt", "old": f"{old} {i}\n", "new": f"{new} {i}\n"}) for i in range(6)])
        m.tool_calls = [{**c, "id": f"call_{i}"} for i, c in enumerate(m.tool_calls)]
        return m

    Run(ws, [reply("line", "LINE"), reply("LINE", "Line"), reply("Line", "done"), says("끝")])()
    assert (ws / "n.txt").read_text() == "".join(f"done {i}\n" for i in range(6))


def test_comparison_waits_for_the_render_it_reads(ws):
    from langchain.tools import tool
    seen = []

    @tool
    async def render_page(target: str) -> str:
        """render"""
        await asyncio.sleep(0.3)
        seen.append("render")
        return "렌더 완료"

    @tool
    async def screen_diff(before: str, after: str) -> str:
        """compare"""
        seen.append("compare")
        return "동등"

    run = Run(ws, [calls(("render_page", {"target": "a"}), ("screen_diff", {"before": "a", "after": "b"})), says("같다")], route="read")
    run.graph = _build_graph(run.model, run.model, Workspace(ws), lambda n, a: True, lambda t: None, lambda p: None, [render_page, screen_diff])
    run()
    assert seen == ["render", "compare"]


def test_reads_of_one_reply_run_side_by_side(ws):
    slow = ("run_readonly_command", {"command": "sleep 0.6"})
    t0 = time.monotonic()
    Run(ws, [calls(slow, slow, slow, slow), says("봤다")], route="inspect")()
    assert time.monotonic() - t0 < 2.0


def test_argument_names_of_other_harnesses_are_understood_before_the_gates_look(ws):
    # "cmd" instead of "command" must not slip past the deny list. The command is on the list and does nothing if it ever ran.
    run = Run(ws, [calls(("edit_file", {"file_path": "a.py", "old_string": "x = 1", "new_string": "x = 2"}), ("run_command", {"cmd": "sudo -n true"})), says("끝")])
    run()
    assert (ws / "a.py").read_text() == "x = 2\n"
    assert "거부됨(정적 차단)" in run.model.requests[1][-1].text


def test_gates_judge_the_argument_that_runs(ws):
    # "argv" is no argument of the tool. Next to "command" it could show the gates and the person another command than the one that runs.
    asked = []
    run = Run(ws, [calls(("run_command", {"argv": ["ls"], "command": "touch made.txt"}), ("run_command", {"argv": ["sudo", "-n", "true"]})), says("끝")], approver=lambda n, a: asked.append(a) or False)
    run()
    assert asked == [{"command": "touch made.txt"}] and "정적 차단" in run.texts(1)[-1]


def test_command_nobody_was_asked_about_cannot_write(ws, monkeypatch):
    import koda.tools.shell as shell
    if not shell.readonly_prefix(Workspace(ws)):
        pytest.skip("no sandbox on this system")
    monkeypatch.setattr(shell, "is_read_only", lambda c, r: True)       # as if the rules had a gap
    out = asyncio.run(shell.make_shell_tools(Workspace(ws))[0].ainvoke({"command": "touch gap.txt; ls; ps -p $$ -o pid="}))
    assert not (ws / "gap.txt").exists() and "a.py" in out and "not permitted" in out


# --- limits that end a run ---

def test_step_limit_ends_the_run(ws, monkeypatch):
    monkeypatch.setitem(S.AGENTS, "coder", S.AgentSpec("coder", S.make_all_tools, max_steps=12))
    n = iter(range(10_000))
    run = Run(ws, [lambda m: calls(("run_command", {"command": f"echo {next(n)}"}))])
    r = run()
    assert len(run.log.calls) == 12 and len(run.model.requests) < 25
    assert run.model.options[12].get("tool_choice") == "none" and run.notes(12) == ["limit"]
    assert any("도구 호출 9/12회" in t for t in run.texts(12))
    assert r["verdict"] is not None


def test_same_result_again_and_again_is_pointed_out_then_stopped(ws):
    run = Run(ws, [lambda m: calls(("run_command", {"command": "cat a.py"})) if len(m) < 30 else says("그만")])
    run()
    ran = [c for c in run.log.calls if c[0] == "run_command"]
    assert len(ran) == 5
    assert any("3번 연속했고 결과가 같다" in t for t in run.texts())


def test_repeated_long_output_counts_as_the_same_result(ws):
    # Long output is stored and the model gets a reference. A new number each time would make every result look new.
    from koda.artifacts import ArtifactStore
    (ws / "big.txt").write_text("".join(f"{i:06d}\n" for i in range(9000)))
    run = Run(ws, [lambda m: calls(("run_command", {"command": "cat big.txt"}))], store=ArtifactStore(ws, "t"))
    run()
    assert len([c for c in run.log.calls if c[0] == "run_command"]) == 5 and len(list((ws / ".koda").rglob("*-run_command.txt"))) == 1


def test_model_that_repeats_one_call_for_ever_is_wound_up_early(ws):
    run = Run(ws, [lambda m: calls(("run_command", {"command": "cat a.py"}))])
    run()
    assert len([c for c in run.log.calls if c[0] == "run_command"]) == 5 and len(run.model.requests) < 20
    closing = next(i for i, o in enumerate(run.model.options) if o.get("tool_choice") == "none")
    assert closing == 8 and "되풀이해" in run.texts(closing)[-1]


def test_same_command_with_new_results_is_not_a_loop(ws):
    run = Run(ws, [lambda m: calls(("run_command", {"command": "echo x >> n.txt; wc -l < n.txt"})) if len(m) < 18 else says("끝")])
    run()
    assert len(run.log.calls) >= 8 and not any("연속" in t for t in run.texts())


# --- a server that fails ---

def test_dropped_connection_repeats_only_that_call(ws, no_wait):
    run = Run(ws, [calls(EDIT), Dropped("peer closed connection"), says("고쳤다")])
    r = run()
    assert (r["answer"], r["verdict"]) == ("고쳤다", "pass")
    assert len(run.log.calls) == 1 and "retry:Dropped" in run.phases
    assert run.texts(1) == run.texts(2)


def test_server_that_stays_down_raises(ws, no_wait):
    run = Run(ws, [calls(EDIT), Dropped("down")])
    with pytest.raises(httpx.TransportError):
        run()
    assert "수정한 파일: a.py" in run.log.digest()          # the caller can still record what happened


def test_overflow_is_shortened_and_retried(ws):
    class TooLong(Exception):
        status_code = 400

    for i in range(5):
        (ws / f"big{i}.txt").write_text(f"데이터 {i} 0123456789\n" * 380)
    reads = [calls(("read_file", {"path": f"big{i}.txt"})) for i in range(5)]
    run = Run(ws, [*reads, TooLong("This model's maximum context length is 131072 tokens"), calls(EDIT), says("고쳤다")])
    assert run()["answer"] == "고쳤다"
    size = [sum(map(len, run.texts(i)[1:])) for i in range(8)]
    assert size[6] < size[5] * 0.6 and "고쳐줘" in run.texts(6)
    assert run.texts(6)[-1] == run.texts(5)[-1]             # the newest result is still whole
    assert size[7] - size[6] < 400                          # and the next request does not start from the full history again


def test_failed_continuation_keeps_the_first_answer(ws, no_wait):
    run = Run(ws, [calls(EDIT), says("고쳤다"), Dropped("down")], verdicts=["fail"])
    r = run()
    assert (r["answer"], r["verdict"]) == ("고쳤다", "fail")


def test_empty_continuation_keeps_the_first_answer(ws):
    run = Run(ws, [calls(EDIT), says("고쳤다"), says("")], verdicts=["fail"])
    assert run()["answer"] == "고쳤다"


class Refused(Exception):
    status_code = 400


def test_window_that_counts_the_reply_too_is_met_on_the_second_try(ws):
    # vLLM refuses a request when the prompt and the reply asked for do not fit the window together.
    run = Run(ws, [], context_budget=32768)

    def server(messages):
        asked = run.model.options[-1].get("max_completion_tokens") or 32768
        if 6500 + asked > 32768:         # the real prompt is larger than the estimate
            return Refused("This model's maximum context length is 32768 tokens")
        return calls(EDIT) if not any(m.type == "tool" for m in messages) else says("고쳤다")

    run.model.steps = [server]
    assert run()["answer"] == "고쳤다"
    assert len(run.model.requests) <= 4


def test_model_that_writes_less_per_reply_gets_what_it_can(ws, monkeypatch):
    import koda.llm as L
    monkeypatch.setattr(L, "_output_limits", {})
    run = Run(ws, [Refused("max_tokens is too large: 32768. This model supports at most 16384 completion tokens, whereas you provided 32768."), calls(EDIT), says("고쳤다")])
    assert run()["answer"] == "고쳤다"
    assert [o.get("max_completion_tokens") for o in run.model.options] == [None, 16384, 16384] and list(L._output_limits.values()) == [16384]


def filled(ws, n):
    """n steps that each read a file, with the size of the prompt as a server would count it."""
    (ws / "f.txt").write_text("데이터 0123456789\n" * 200)
    out = []
    for i in range(n):
        m = calls(("read_file", {"path": "f.txt", "offset": 1 + i}))
        m.usage_metadata = {"input_tokens": 4000 + 3000 * i, "output_tokens": 50, "total_tokens": 4050 + 3000 * i}
        out.append(m)
    return out


def test_retry_after_a_trim_does_not_cut_again(ws, no_wait):
    run = Run(ws, [*filled(ws, 12), Dropped("x"), Dropped("x"), Dropped("x"), says("끝")], route="read", context_budget=42000)
    run()
    after = [run.texts(i) for i in range(12, 16)]
    assert after[0] == after[1] == after[2] == after[3] and len(after[0]) > 10


def test_trim_keeps_recent_steps_and_what_the_agent_was_sent_back_for(ws):
    # Tool schemas of MCP servers can fill half the window, and no trim can make them smaller.
    from langchain.tools import tool

    def big(i):
        @tool(f"external_{i}")
        def t(x: str) -> str:
            """external"""
            return x
        t.description = "설명 " * 700
        return t

    steps = [calls(EDIT), says("했다"), *filled(ws, 9), says("다시 했다")]
    run = Run(ws, steps, verdicts=["fail", "pass"], context_budget=42000)
    run.graph = _build_graph(run.model, run.model, Workspace(ws), lambda n, a: True, lambda t: None, run.phases.append, [big(i) for i in range(14)], tool_log=run.log, context_budget=42000)
    run()
    last = run.texts(-1)
    assert sum("데이터 0123456789" in t and "줄였다" not in t for t in last) >= 2       # whole results of the newest steps
    assert any("빠진 요구" in t for t in last) and "고쳐줘" in last


def test_cancel_stops_the_command_and_leaves_a_record(ws):
    async def main():
        run = Run(ws, [calls(EDIT), calls(("run_command", {"command": "sleep 41.17"})), says("끝")])
        task = asyncio.create_task(run.go())
        await asyncio.sleep(1.5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        return run

    run = asyncio.run(main())
    assert not os.popen("pgrep -f '[s]leep 41.17'").read().strip()
    assert "수정한 파일: a.py" in run.log.digest() and "도중에 멈춘 호출" in run.log.digest() and "sleep 41.17" in run.log.digest()


# --- what the model is told ---

def test_previous_turn_is_vouched_for_by_koda(ws):
    history = [{"role": "user", "content": "a.py 봐줘"}, {"role": "assistant", "content": "x 는 1 이다"}]
    run = Run(ws, [calls(EDIT), says("고쳤다")], history=history, record="읽기·검색 1회", task="그 값을 2 로")
    run()
    first = run.texts(0)
    assert first[-3:-1] == ["a.py 봐줘", "x 는 1 이다"]
    assert first[-1].startswith("[koda 기록") and "읽기·검색 1회" in first[-1] and first[-1].endswith("그 값을 2 로")
    judged = run.model.judged[0]
    assert "x 는 1 이다" in judged and "koda 기록" not in judged


def test_read_routes_have_no_write_tools_and_no_verdict(ws):
    run = Run(ws, [calls(EDIT), says("바꿀 수 없다")], route="inspect")
    r = run()
    assert r.get("verdict") is None and (ws / "a.py").read_text() == "x = 1\n"
