from __future__ import annotations

import asyncio
import os
import re
import time

import httpx
import pytest
from harness import Run, ScriptedModel, calls, says
from langchain_core.messages import AIMessage, ToolMessage
from langchain_core.outputs import ChatGeneration, ChatResult

import koda.agent.loop as loop
from koda import proc
from koda.agent.context import count_tokens
from koda.agent.record import compose
from koda.config import store_of
from koda.project import Project
from koda.seen import Seen
from koda.tools.recall import make_recall_tool
from koda.transcript import Transcript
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
    monkeypatch.setattr(loop, "_WAITS_S", (0, 0, 0, 0))


# --- one conversation from request to settled answer ---

def test_edit_check_answer(ws):
    run = Run(ws, [calls(EDIT), calls(TEST), says("고쳤다")])
    r = run()
    assert (r["answer"], r["verdict"], r["retries"]) == ("고쳤다", "pass", 0)
    assert (ws / "a.py").read_text() == "x = 2\n"
    assert [p for p in run.phases if not p.startswith("tool:")] == ["verify"]
    assert "M a.py" in run.model.judged[0] and "+x = 2" in run.model.judged[0]


def test_failed_verdict_continues_the_same_conversation(ws):
    run = Run(ws, [calls(EDIT), says("끝"), calls(("write_file", {"path": "b.py", "content": "y"})), says("b.py 도 만들었다")], verdicts=["fail", "pass"])
    r = run()
    assert (r["answer"], r["verdict"], r["retries"]) == ("b.py 도 만들었다", "pass", 1)
    third = run.texts(2)
    assert "고쳐줘" in third and "끝" in third and any("수정함: a.py" in t for t in third)       # request, first answer and first edit are all still there
    assert "빠진 요구" in third[-1] and run.notes(2) == ["verify"]


def test_the_verifier_knows_what_a_yes_replies_to(ws):
    asked = Run(ws, [calls(("list_files", {"path": "."})), says("b.py 는 없습니다. 이름이 비슷한 a.py 를 고칠까요?")], work=False, task="b.py 의 x 를 2 로 바꿔줘")
    asked()
    run = Run(ws, [calls(EDIT), says("바꿨다")], task="응 그거 맞아", transcript=asked.transcript)
    run()
    assert "1번째: b.py 의 x 를 2 로 바꿔줘" in run.model.judged[0] and "[직전 답변]\nb.py 는 없습니다. 이름이 비슷한 a.py 를 고칠까요?" in run.model.judged[0]


def test_second_failed_verdict_ends_the_turn(ws):
    run = Run(ws, [calls(EDIT), says("끝")], verdicts=["fail"])
    r = run()
    assert (r["verdict"], r["retries"], len(run.model.judged)) == ("fail", 1, 2)


def test_retry_after_a_nudge_keeps_the_work_done_after_it(ws):
    # The measured prototype went back to the conversation from before the nudge, in which nothing had been done.
    run = Run(ws, [says("다 했습니다"), calls(EDIT), says("고쳤다"), says("확인했다")], verdicts=["fail", "pass"])
    r = run()
    assert r["answer"] == "확인했다"
    assert any("수정함: a.py" in t for t in run.texts(3)) and run.notes(3) == ["no_work", "verify"]


# --- answers that must not stand ---

def test_claim_without_any_tool_is_sent_back_once_then_fails(ws):
    run = Run(ws, [says("테스트 10건을 추가하고 커밋했습니다.")])
    r = run()
    assert r["verdict"] == "fail" and "실행된 도구가 없고" in r["verify_detail"]
    assert "retry:도구 미사용" in run.phases and run.notes(1) == ["no_work"] and not run.model.judged    # no model is asked whether nothing happened


def test_rejected_claim_does_not_come_back_as_the_answer(ws, no_wait):
    claim = says("테스트 10건을 추가하고 커밋했습니다.")
    with pytest.raises(httpx.TransportError):               # the server dies after koda sent the claim back
        Run(ws, [claim, Dropped("down")])()
    run = Run(ws, [claim, calls(EDIT), says(""), says(""), says("x 를 2 로 바꿨다")])
    assert run()["answer"] == "x 를 2 로 바꿨다"


def test_words_in_front_of_a_call_are_no_answer(ws):
    first = calls(EDIT, text="먼저 파일을 보겠습니다.")
    run = Run(ws, [first, first, first, first, says("x 를 2 로 바꿨다")], max_calls=1)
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
    run = Run(ws, [calls(("write_file", {"path": "new.py", "content": whole}), finish="length"), calls(("write_file", {"path": "new.py", "content": "part 1"})), says("나눠 썼다")])
    assert run()["answer"] == "나눠 썼다"
    assert (ws / "new.py").read_text() == "part 1"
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
    assert "생각이 출력 한도를" in run.texts(1)[-1] and not any(m.additional_kwargs.get("reasoning_content") for m in run.model.requests[1])


def test_cut_answer_is_continued_and_joined(ws):
    run = Run(ws, [says("앞부분 ", finish="length"), says("뒷부분")], work=False)
    assert run()["answer"] == "앞부분 뒷부분"


def test_cut_answer_is_joined_across_a_reply_that_was_all_thinking(ws):
    run = Run(ws, [says("앞부분 ", finish="length"), says("", finish="length", reasoning_content="생각"), says("뒷부분")], work=False)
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

def test_half_a_surrogate_pair_in_a_call_does_not_stay_in_the_conversation(ws):
    run = Run(ws, [calls(("write_file", {"path": "b.js", "content": "/[\ud800-\udfff]/"}), text="\ud83d"), says("다시")])
    run()
    for m in run.model.requests[1]:
        (m.text + str(getattr(m, "tool_calls", ""))).encode()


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
    from langchain_core.tools import tool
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

    Run(ws, [calls(("render_page", {"target": "a"}), ("screen_diff", {"before": "a", "after": "b"})), says("같다")], extra_tools=[render_page, screen_diff])()
    assert seen == ["render", "compare"]


def test_reads_of_one_reply_run_side_by_side(ws):
    from langchain_core.tools import tool

    @tool
    async def analyze_image(path: str) -> str:
        """a slow read"""
        await asyncio.sleep(0.5)
        return path

    t0 = time.monotonic()
    run = Run(ws, [calls(*[("analyze_image", {"path": str(i)}) for i in range(4)]), says("봤다")], extra_tools=[analyze_image])
    run()
    assert time.monotonic() - t0 < 1.5 and [m.text for m in run.model.requests[1] if m.type == "tool"] == ["0", "1", "2", "3"]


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
    assert not (ws / "gap.txt").exists() and "a.py" in out and re.search("not permitted|Read-only", out)


# --- limits that end a run ---

def test_step_limit_ends_the_run(ws):
    n = iter(range(10_000))
    run = Run(ws, [lambda m: calls(("run_command", {"command": f"cat a.py; echo {next(n)}"}))], max_calls=12)
    run()
    assert len(run.log.calls) == 12 and len(run.model.requests) < 25
    assert run.model.options[12].get("tool_choice") == "none" and run.notes(12) == ["limit"]
    assert any("바꾼 것 없이 도구 호출 9/12회" in t for t in run.texts(12)) and "아무것도 바꾸지 않은 채 도구를 12번" in run.texts(12)[-1]


def test_work_that_goes_on_has_more_calls_but_not_without_end(ws):
    n = iter(range(10_000))
    run = Run(ws, [lambda m: calls(("run_command", {"command": f"echo {next(n)} > n.txt"}))], max_calls=12)
    r = run()
    assert len(run.log.calls) == 60 and "도구 호출 60회를 모두 썼다" in run.texts(60)[-1] and r["verdict"] is not None


def test_same_result_again_and_again_is_pointed_out_then_stopped(ws):
    run = Run(ws, [lambda m: calls(("run_command", {"command": "cat a.py"})) if len(m) < 30 else says("그만")])
    run()
    ran = [c for c in run.log.calls if c[0] == "run_command"]
    assert len(ran) == 5
    assert any("3번 되풀이했고 결과가 같다" in t for t in run.texts())


def test_repeated_long_output_counts_as_the_same_result(ws):
    # Long output is stored and the model gets a reference. A new number each time would make every result look new.
    from koda.artifacts import ArtifactStore
    (ws / "big.txt").write_text("".join(f"{i:06d}\n" for i in range(9000)))
    run = Run(ws, [lambda m: calls(("run_command", {"command": "cat big.txt"}))], store=ArtifactStore(ws, "t"))
    run()
    assert len([c for c in run.log.calls if c[0] == "run_command"]) == 5 and len(list(store_of(ws).rglob("*-run_command.txt"))) == 1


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


class APIConnectionError(Exception):
    """What the packages of the services raise when they reach nobody."""


def test_an_hour_of_work_outlives_minutes_without_a_network(ws, no_wait, monkeypatch):
    monkeypatch.setattr(loop, "_LOOK_AGAIN_S", 0.01)
    monkeypatch.setattr(loop, "_OUTAGE_S", 0.2)
    run = Run(ws, [calls(EDIT), *[APIConnectionError("no route")] * 15, says("고쳤다")])
    r = run()
    assert (r["answer"], r["verdict"]) == ("고쳤다", "pass") and len(run.log.calls) == 1
    assert run.phases.count("retry:APIConnectionError") == 4 and run.phases.count("context:모델 서버를 기다리는 중") == 1          # the rest is waiting, and says nothing new
    away = Run(ws, [calls(READ), APIConnectionError("no route")])
    with pytest.raises(APIConnectionError):
        away()
    never = Run(ws, [APIConnectionError("no route")])           # an address that is wrong is said at once
    with pytest.raises(APIConnectionError):
        never()
    assert len(never.model.requests) == 5


def test_failed_continuation_keeps_the_first_answer(ws, no_wait):
    run = Run(ws, [calls(EDIT), says("고쳤다"), Dropped("down")], verdicts=["fail"])
    r = run()
    assert (r["answer"], r["verdict"]) == ("고쳤다", "fail")


def test_answer_whose_correction_broke_off_is_in_doubt(ws, no_wait):
    slow = ("run_command", {"command": "sleep 1.3; echo '3 failed'; exit 1", "timeout": 1})
    run = Run(ws, [calls(slow), says("곧 끝난다"), Dropped("down")])
    r = run()
    assert (r["answer"], r["verdict"]) == ("곧 끝난다", "unverified") and "그 전의 답" in r["verify_detail"]


def test_empty_continuation_keeps_the_first_answer(ws):
    run = Run(ws, [calls(EDIT), says("고쳤다"), says("")], verdicts=["fail"])
    assert run()["answer"] == "고쳤다"


class Refused(Exception):
    status_code = 400


def test_window_that_counts_the_reply_too_is_met_on_the_second_try(ws):
    # vLLM refuses a request when the prompt and the reply asked for do not fit the window together.
    run = Run(ws, [], window=32768)

    def server(messages):
        asked = run.model.options[-1].get("max_completion_tokens") or 32768
        if 6500 + asked > 32768:         # the real prompt is larger than the estimate
            return Refused("This model's maximum context length is 32768 tokens")
        return calls(EDIT) if not any(m.type == "tool" for m in messages) else says("고쳤다")

    run.model.steps = [server]
    assert run()["answer"] == "고쳤다"
    assert len(run.model.requests) <= 4


def test_refusal_that_a_shorter_reply_settles_costs_no_history(ws):
    run = Run(ws, [], window=32768)

    def server(messages):
        asked = run.model.options[-1].get("max_completion_tokens") or 32768
        return Refused("This model's maximum context length is 32768 tokens") if asked > 12000 else calls(EDIT) if len(run.log.calls) < 1 else says("고쳤다")

    run.model.steps = [server]
    assert run()["answer"] == "고쳤다" and not [e for e in run.transcript.entries if e.kind in ("short", "record")]
    assert run.agent.loop.context.window == 32768


def test_no_further_work_is_asked_for_when_no_tool_may_run(ws):
    run = Run(ws, [calls(EDIT), calls(("read_file", {"path": "a.py"})), says("여기까지 했다")], verdicts=["fail"], max_calls=1)
    r = run()
    assert (r["answer"], r["verdict"], r["retries"]) == ("여기까지 했다", "fail", 0)


def test_window_that_the_server_names_is_learnt_at_once(ws, monkeypatch):
    import koda.llm as L
    monkeypatch.setattr(L, "_windows", {})
    run = Run(ws, [], window=122_000)
    refused = []
    (ws / "big.txt").write_text("alpha beta gamma\n" * 4000)

    def server(messages):
        if count_tokens(messages) > count_tokens(run.model.requests[0]) + 6700:         # however long the system prompt is, and with room for the words that ask for a memo
            refused.append(1)
            return Refused(f"Error code: 400 - prompt exceeds the context window: {count_tokens(messages)} tokens > 16000 maximum input tokens")
        n = len(run.log.calls)
        return calls(("read_file", {"path": "big.txt", "start_line": 1 + n * 400, "end_line": 400 + n * 400})) if n < 9 else says("다 읽었다")

    run.model.steps = [server]
    assert run()["answer"] == "다 읽었다" and run.agent.loop.context.window == 16000 == L._windows[""]
    assert len(refused) <= 3


@pytest.mark.parametrize("files, way_back", [(24, "더 보려면 offset="), (100, "recall(step=")])
def test_many_files_read_at_once_do_not_end_the_turn(ws, files, way_back):
    for i in range(files):
        (ws / f"f{i}.txt").write_text("".join(f"{i} {n} alpha beta gamma delta\n" for n in range(500)))
    run = Run(ws, [calls(*[("read_file", {"path": f"f{i}.txt"}) for i in range(files)]), says("다 봤다")], window=32_000)
    assert run()["answer"] == "다 봤다"
    shown = [m for m in run.model.requests[-1] if m.type == "tool"]
    assert len(shown) == files and all(way_back in m.content for m in shown) and count_tokens(run.model.requests[-1]) < 24_000


def test_second_chance_after_a_verdict_starts_with_a_clean_count(ws):
    stuck = [calls(EDIT), *[calls(("run_command", {"command": "cat a.py"}))] * 8, says("끝")]
    run = Run(ws, [*stuck, calls(("edit_file", {"path": "a.py", "old": "x = 2", "new": "x = 3"})), says("고쳤다")], verdicts=["fail", "pass"])
    r = run()
    assert (r["answer"], r["verdict"]) == ("고쳤다", "pass") and (ws / "a.py").read_text() == "x = 3\n"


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
    run = Run(ws, [*filled(ws, 11), Dropped("x"), Dropped("x"), Dropped("x"), says("끝")], work=False, window=42000)
    run()
    after = [run.texts(i) for i in range(11, 15)]
    assert after[0] == after[1] == after[2] == after[3] and "(koda: 이 대화의 앞부분은" in after[0][1]


def test_trim_keeps_recent_steps_and_what_the_agent_was_sent_back_for(ws):
    # Tool schemas of MCP servers can fill half the window, and no trim can make them smaller.
    from langchain_core.tools import tool

    def big(i):
        @tool(f"external_{i}")
        def t(x: str) -> str:
            """external"""
            return x
        t.description = "설명 " * 700
        return t

    steps = [calls(EDIT), says("했다"), *filled(ws, 9), says("다시 했다")]
    run = Run(ws, steps, verdicts=["fail", "pass"], window=42000, extra_tools=[big(i) for i in range(14)])
    run()
    last = run.texts(-1)
    assert any("데이터 0123456789" in t and "koda: 자리를" not in t for t in last)       # the newest result is whole
    assert any("빠진 요구" in t for t in last) and any("고쳐줘" in t for t in last)


def test_cancel_stops_the_command_and_leaves_a_record(ws):
    command = f"sleep 41.{os.getpid()}"         # no other run of the tests has this one
    running = lambda: os.popen(f"pgrep -f '[s]{command[1:]}'").read().strip()

    async def main():
        run = Run(ws, [calls(EDIT), calls(("run_command", {"command": command})), says("끝")])
        task = asyncio.create_task(run.go())
        while not running():
            await asyncio.sleep(0.05)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        return run

    run = asyncio.run(main())
    assert not running()
    assert "수정한 파일: a.py" in run.log.digest() and "도중에 멈춘 호출" in run.log.digest() and command in run.log.digest()


# --- what the model is told ---

def test_next_turn_sees_what_the_last_one_did(ws):
    first = Run(ws, [calls(EDIT), says("고쳤다")], task="x 를 2 로")
    first()
    second = Run(ws, [says("a.py 하나다")], task="방금 뭘 바꿨지?", work=False, transcript=first.transcript)
    r = second()
    assert (r["answer"], r["verdict"]) == ("a.py 하나다", None)            # nothing changed in this turn, so there is nothing to judge
    sent = second.model.requests[0]
    assert [m.type for m in sent] == ["system", "human", "ai", "tool", "ai", "human"] and sent[2].tool_calls[0]["name"] == "edit_file"
    before = first.model.requests[1]
    assert [m.content for m in sent[:len(before)]] == [m.content for m in before]       # what a server has in its cache still holds


def test_answer_about_files_nobody_has_opened_is_sent_back(ws):
    run = Run(ws, [says("a.py 3번째 줄에 y 가 있다"), calls(("read_file", {"path": "a.py"})), says("x 하나뿐이다")], work=False, unseen=True, task="a.py 에 뭐가 있어?")
    r = run()
    assert (r["answer"], r["verdict"]) == ("x 하나뿐이다", None) and run.notes(1) == ["no_work"]


def test_question_of_general_knowledge_is_just_answered(ws):
    run = Run(ws, [says("배스천은 접속 관문이다")], work=False)
    r = run()
    assert r["answer"] == "배스천은 접속 관문이다" and len(run.model.requests) == 1 and r["verdict"] is None


def test_reading_alone_is_not_judged_and_costs_no_snapshot(ws):
    run = Run(ws, [calls(("read_file", {"path": "a.py"}), ("run_command", {"command": "ls"})), says("x 는 1 이다")])
    assert run()["verdict"] is None and not (store_of(ws) / "checkpoints").exists()


# --- what the user says meanwhile ---

def test_words_of_the_user_reach_the_agent_at_the_next_step(ws):
    sent = ["b.py 도 만들어줘"]
    inbox = lambda: [sent.pop()] if sent and run.log.calls else []
    run = Run(ws, [calls(EDIT), calls(("write_file", {"path": "b.py", "content": "y"})), says("둘 다 했다")], inbox=inbox)
    run()
    assert run.texts(1)[-1].startswith("b.py 도 만들어줘\n") and "앞의 요청에서 한 일까지" in run.texts(1)[-1]       # its answer is for both
    assert "덧붙인 말" in run.model.judged[0] and "- b.py 도 만들어줘" in run.model.judged[0]


def test_words_that_arrive_with_the_answer_go_on_in_the_same_turn(ws):
    waiting = []

    def last(messages):
        waiting.append("이름은 c.py 로")
        return says("끝")

    silent = Run(ws, [calls(EDIT), last, says(""), says("")], inbox=lambda: [waiting.pop()] if waiting else [])
    assert silent()["answer"] == "끝" and "retry:no_content" in silent.phases        # asked for the rest, and what there is stays
    (ws / "a.py").write_text("x = 1\n")
    run = Run(ws, [calls(EDIT), last, says("알겠다")], inbox=lambda: [waiting.pop()] if waiting else [])
    assert run()["answer"] == "끝\n\n알겠다" and run.texts(2)[-1] == "이름은 c.py 로"      # the first answer stays an answer


def test_an_answer_stays_when_more_words_come_with_a_reply_that_says_nothing(ws):
    waiting = []
    then = lambda words, reply: lambda messages: waiting.append(words) or reply
    run = Run(ws, [calls(("read_file", {"path": "a.py"})), then("어디서 써?", says("x 는 한도다")), then("테스트는?", says("", reasoning_content="찾아보자")), says("a.py 뿐이고 테스트는 없다")], work=False, inbox=lambda: [waiting.pop()] if waiting else [])
    assert run()["answer"] == "x 는 한도다\n\na.py 뿐이고 테스트는 없다"


# --- a conversation that outgrows the window ---

def long_work(ws, steps, window=24_000, believed=0, text="abcdefgh " * 300, **kw):
    """A run of many steps against a model with a small window, whose server refuses every prompt that does not fit. believed: the window koda thinks the model has."""
    for i in range(steps):
        (ws / f"f{i}.txt").write_text(f"파일 {i}\n" + text + f"\n끝 {i}")

    def server(messages):
        if count_tokens(messages) + 2500 > window:
            return Refused(f"This model's maximum context length is {window} tokens")
        done = sum(e.kind == "ai" and bool(e.data["calls"]) for e in run.transcript.entries)
        if done == 2 and not messages[-1].text.startswith("(koda"):
            return calls(("read_file", {"path": f"f{done}.txt"}), text="snake_case 로 맞추기로 했다.")
        return calls(("read_file", {"path": f"f{done}.txt"})) if done < steps else says("다 읽었다")

    run = Run(ws, [server], task="파일을 모두 읽어줘. 이름은 snake_case 로", work=False, window=believed or window, **kw)
    return run


def test_long_run_is_cut_as_often_as_needed(ws):
    run = long_work(ws, 160, window=60_000, text="0123456789\n" * 150)
    assert run()["answer"] == "다 읽었다"
    reads = [c for c in run.log.calls if c[0] == "read_file"]
    cuts = [e.kind for e in run.transcript.entries if e.kind in ("short", "record")]
    assert len(reads) == 160 and cuts[0] == "short" and "record" in cuts and len(cuts) <= 16        # nothing was done twice, and one cut lasts for many steps
    first = run.model.requests[-1][1].text
    assert first.startswith("(koda: 이 대화의 앞부분은") and first.count("(koda: 이 대화의 앞부분은") == 1
    assert "사용자: 파일을 모두 읽어줘. 이름은 snake_case 로" in first and "koda: snake_case 로 맞추기로 했다." in first
    assert "read_file(f0.txt) → 153줄 읽음" in first and first.rstrip().endswith("이름은 snake_case 로")       # the running request stands at the end once more


def test_agent_writes_down_what_it_needs_before_a_cut(ws):
    # What a file says is often only thought about. After a cut the thought is gone, and the same files were read again and again.
    for i in range(30):
        (ws / f"n{i}.txt").write_text("회의 이야기 " * 500 + f"담당은 사람{i} 이다")

    def model(messages):
        if "적어 둬라" in messages[-1].text:
            assert run.model.options[-1]["tool_choice"] == "none"
            return says("n0: 사람0 ... 여기까지 읽었다")
        done = len(run.log.calls)
        return calls(("read_file", {"path": f"n{done}.txt"})) if done < 30 else says("다 읽었다")

    run = Run(ws, [model], task="담당을 모아줘", work=False, window=40_000)
    assert run()["answer"] == "다 읽었다"
    kinds = [e.data.get("note") or e.kind for e in run.transcript.entries]
    cut = kinds.index("record") if "record" in kinds else kinds.index("short")
    assert kinds.index("jot") < cut and kinds[kinds.index("jot"):kinds.index("jot") + 3] == ["jot", "ai", "jotted"]
    assert any("koda: n0: 사람0 ... 여기까지 읽었다" in m.text or m.text.startswith("n0: 사람0") for m in run.model.requests[-1])
    assert "n0: 사람0" not in "".join(run.tokens)             # a memo for itself is no part of the answer
    assert any("알아낸 것을 적는 중" in p for p in run.phases)


def test_reading_that_leads_nowhere_is_broken_up(ws):
    """GPT-6 Luna opened six files at once, lost them at the next cut and opened them again, 14 times. It also took the order to call no tools, which is for the memo, to hold from then on."""
    for i in range(90):
        (ws / f"n{i}.txt").write_text("회의 이야기 " * 500 + f"담당은 사람{i} 이다")

    def model(messages):
        if "적어 둬라" in messages[-1].text:
            return says("여기까지 읽었다")
        n = len(run.log.calls)
        if n == edits_at:
            return calls(("write_file", {"path": "out.txt", "content": "사람0"}))
        return calls(("read_file", {"path": f"n{n}.txt"})) if n < 90 else says("다 읽었다")

    said = {}
    for edits_at in (-1, 25):
        run = Run(ws, [model], task="담당을 모아줘", work=False, window=40_000)
        run()
        said[edits_at] = [e.data["text"] for e in run.transcript.entries if e.kind == "note" and e.data["note"] == "jotted"]
    assert len(said[-1]) > 4 and all("도구를 전과 똑같이 쓸 수 있으니" in t for t in said[-1][:2]) and all(f"{i}번 줄이는 동안 읽기만" in t for i, t in enumerate(said[-1][2:], 3))
    first = next(i for i, t in enumerate(said[25]) if "읽기만" in t)
    assert "3번 줄이는 동안" in said[25][first] and first > 2          # counted from the change on


def test_what_counts_as_work():
    from koda.agent.loop import changes_something
    def runs(command):
        return changes_something({"name": "run_command", "args": {"command": command}})
    assert runs("./bin/book C-001 --amount 3000") and runs("sed -i '' 's/a/b/' a.py") and changes_something({"name": "edit_file", "args": {"path": "a"}})
    assert not runs("git status --short") and not runs("python3 -m pytest -q") and not changes_something({"name": "read_file", "args": {"path": "a"}})


def test_cut_comes_also_when_nothing_could_be_written_down(ws):
    def model(messages):
        if "적어 둬라" in messages[-1].text:
            return ValueError("no such tool_choice")
        done = len(run.log.calls)
        return calls(("read_file", {"path": f"f{done}.txt"})) if done < 40 else says("다 읽었다")

    for i in range(40):
        (ws / f"f{i}.txt").write_text(("abcdefgh " * 60 + "\n") * 10)
    run = Run(ws, [model], work=False, window=40_000)
    assert run()["answer"] == "다 읽었다" and [e for e in run.transcript.entries if e.kind in ("short", "record")]
    assert not [e for e in run.transcript.entries if e.kind == "note" and e.data["note"] == "jot"]


def test_record_only_grows_at_its_end(ws):
    run = long_work(ws, 140)
    run()
    texts = [e.data["text"].split("\n\n(koda: 기록은 여기까지다")[0] for e in run.transcript.entries if e.kind == "record"]
    assert len(texts) >= 2 and all(b.startswith(a) for a, b in zip(texts, texts[1:]))          # a server has most of it in its cache


def test_window_that_is_smaller_than_believed(ws):
    run = long_work(ws, 40, window=20_000, believed=122_000)
    assert run()["answer"] == "다 읽었다"
    assert len([c for c in run.log.calls if c[0] == "read_file"]) == 40 and run.agent.loop.context.window < 24_000
    assert len(run.model.requests) < 40 + 1 + 12                        # it learns the size once and does not run into the wall at every step


def test_resumed_session_sends_what_it_would_have_sent(ws, tmp_path):
    kept = Transcript(tmp_path / "s.jsonl")
    run = long_work(ws, 60, transcript=kept)
    run()
    again = Transcript.load(kept.path)
    assert [(m.type, m.text) for m in again.view()] == [(m.type, m.text) for m in kept.view()] and len(again.entries) == len(kept.entries)


def test_what_a_record_left_out_is_found_again(ws):
    run = long_work(ws, 60)
    real = run.model.steps[0]

    def then_look(messages):
        reply = real(messages)
        looked = sum(c["name"] == "recall" for m in messages for c in getattr(m, "tool_calls", []))
        if reply.text == "다 읽었다" and looked < 2:
            number = messages[1].text.split("] read_file(f3.txt)")[0].rsplit("[", 1)[1]
            return calls(("recall", {"step": int(number)} if looked else {"query": "끝 57"}))
        return reply

    run.model.steps = [then_look]
    run()
    found, whole = [m.text for m in run.model.requests[-1] if m.type == "tool"][-2:]
    assert "read_file 결과" in found.splitlines()[0] and "끝 57" in found.splitlines()[0] and whole.endswith("끝 3") and "파일 3" in whole


def words(n, i=0):
    return f"[{i}] " + "".join(f"the loader reads value {k} from the file and keeps\n" for k in range(n // 10))


def counted(run, messages, window):
    """What a server that counts says of a prompt: (its answer to one that does not fit, a function that writes the usage on a reply)."""
    size = run.agent.loop.context.fixed + count_tokens(messages[1:])

    def reply(m):
        out = count_tokens([m])
        m.usage_metadata = {"input_tokens": size, "output_tokens": out, "total_tokens": size + out}
        return m
    return Refused(f"This model's maximum context length is {window} tokens") if size > window else None, reply


def test_one_request_of_very_many_steps(ws):
    """What the agent writes itself must not push out what it has just asked for, and the whole must not be read anew at every step."""
    window, asked, whole = 32_768, [], []

    def server(messages):
        refused, reply = counted(run, messages, window)
        last = messages[-1].text
        if refused:
            return refused
        if run.model.options[-1].get("tool_choice") == "none":
            asked.append("merge" if "메모 하나로" in last[-900:] else "jot")
            return reply(says(words(800, len(asked))))
        if messages[-1].type == "tool":
            whole.append("[" in last[:40] and last.rstrip().endswith("끝"))
        done = sum(e.kind == "tool" for e in run.transcript.entries)
        (ws / "f.txt").write_text(words(500, done) + "끝\n")
        return reply(calls(("run_command", {"command": f"cat f.txt # {done}"}), text=words(30, done)) if done < 110 else says("다 했다"))

    run = Run(ws, [server], work=False, window=window)
    assert run()["answer"] == "다 했다" and all(whole) and len(whole) > 90
    records = [e for e in run.transcript.entries if e.kind == "record"]
    assert "merge" in asked and len(records) < 15 and len(asked) < 15


def test_a_memo_that_has_to_be_asked_for_again_takes_nothing_off_the_screen(ws, monkeypatch):
    monkeypatch.setattr(loop, "_WAITS_S", (0, 0))
    broken = [httpx.RemoteProtocolError("dropped")]

    def server(messages):
        refused, reply = counted(run, messages, 32_768)
        if run.model.options[-1].get("tool_choice") == "none":
            return broken.pop() if broken else reply(says("메모"))
        done = sum(e.kind == "tool" for e in run.transcript.entries)
        (ws / "f.txt").write_text(words(1200, done))
        return refused or reply(calls(("run_command", {"command": f"cat f.txt # {done}"})) if done < 25 else says("다 했다"))

    run = Run(ws, [server], work=False, window=32_768)
    assert run()["answer"] == "다 했다" and not broken and not [p for p in run.phases if p.startswith("retry:")]


def test_a_long_talk_after_one_look_at_a_file(ws):
    window, t = 32_768, Transcript()

    def server(messages):
        refused, reply = counted(run, messages, window)
        return refused or reply(calls(("read_file", {"path": "a.py"})) if "읽어줘" in messages[-1].text else says(words(1200)))

    for i in range(45):
        run = Run(ws, [server], work=False, window=window, transcript=t, task="a.py 를 읽어줘" if i == 0 else f"질문 {i}: 어떻게 생각해?")
        run()       # fails when a prompt does not fit


def test_an_answer_that_was_cut_stays_whole_when_room_is_made_in_the_middle_of_it(ws):
    def server(messages):
        refused, reply = counted(run, messages, 32_768)
        done = len(run.model.requests)
        if run.model.options[-1].get("tool_choice") == "none":
            return reply(says("메모"))
        if done <= 6:
            (ws / "f.txt").write_text(words(1700, done))
            return reply(calls(("run_command", {"command": f"cat f.txt # {done}"})))
        return reply(says("1장. " + words(12000), finish="length") if done == 7 else says("2장. 끝."))

    run = Run(ws, [server], work=False, window=32_768)
    answer = run()["answer"]
    assert answer.startswith("1장.") and answer.endswith("2장. 끝.") and any(e.kind == "note" and e.data["note"] == "jot" for e in run.transcript.entries)


def test_silence_after_a_result_does_not_bring_back_the_answer_that_was_refused(ws):
    slow = ("run_command", {"command": "sleep 1.3; echo '3 failed'; exit 1", "timeout": 1})
    run = Run(ws, [calls(slow), says("문제 없을 것이다"), says(""), says("3개가 실패했다")])
    assert run()["answer"] == "3개가 실패했다" and [p for p in run.phases if p.startswith("retry")] == ["retry:job", "retry:no_content"]
    silent = Run(ws, [calls(slow), says("문제 없을 것이다"), says("")])
    assert silent()["answer"] == "문제 없을 것이다"          # asked and still nothing: better than none


# --- commands that take longer than their call ---

def test_answer_waits_for_a_command_that_still_runs(ws):
    slow = ("run_command", {"command": "sleep 1.8; echo 'passed: 3' > r.txt; cat r.txt; exit 4", "timeout": 1})
    run = Run(ws, [calls(EDIT, slow), says("테스트를 돌려 두었다"), says("4 로 끝났다")])
    r = run()
    assert r["answer"] == "4 로 끝났다" and run.notes(2) == ["job"] and "exit_code=4" in run.texts(2)[-1] and "passed: 3" in run.texts(2)[-1]
    assert "A r.txt" in run.model.judged[0]                                    # what it wrote after its call is still the work of this turn


def test_an_answer_the_user_already_reads_is_not_asked_for_again(ws):
    slow = ("run_command", {"command": "sleep 1.6; echo ok", "timeout": 1})
    said = iter([[], ["테스트도 돌려줘"]])
    run = Run(ws, [says("이름을 바꿨다"), calls(slow), says("돌려 두었다"), says("통과했다")], inbox=lambda: next(said, []))
    r = run()
    assert r["answer"] == "이름을 바꿨다\n\n통과했다" and "요청 전체에 대한 보고" not in run.texts()[-1] and "exit_code=0" in run.texts()[-1]
    alone = Run(ws, [calls(slow), says("돌려 두었다"), says("통과했다")])
    alone()
    assert "요청 전체에 대한 보고" in alone.texts()[-1]


def test_result_of_a_job_counts_as_the_check_it_was(ws):
    slow = ("run_command", {"command": "sleep 1.3; python3 -m py_compile a.py", "timeout": 1})
    run = Run(ws, [calls(EDIT), calls(slow), calls(("job", {"action": "wait"})), says("끝")])
    run()
    assert "[마지막 확인 명령]" in run.model.judged[0] and "마지막 수정 이후에 실행됨" in run.model.judged[0]


SERVER = ("run_command", {"command": "python3 -c \"import socket, time; s = socket.create_server(('127.0.0.1', 0)); print('Server running on port', s.getsockname()[1]); time.sleep(35.51)\"", "timeout": 1})


@pytest.fixture
def quick(monkeypatch):
    monkeypatch.setattr(proc, "_LOOK_S", 0.1)
    monkeypatch.setattr(proc, "_STILL_SERVER_S", 0.3)
    monkeypatch.setattr(proc, "_STILL_S", 1)
    jobs = proc.Jobs()
    yield jobs
    for j in jobs.running():
        os.killpg(j.command.pid, 9)


def test_a_server_holds_up_no_answer(ws, quick):
    run = Run(ws, [calls(SERVER), says("서버가 돈다")], jobs=quick)
    r = run()
    assert r["answer"].endswith("돈다") and run.notes() == [] and len(quick.running()) == 1
    start = time.monotonic()
    later = Run(ws, [says("4")], work=False, transcript=run.transcript, jobs=quick)
    assert later()["answer"] == "4" and later.notes() == [] and time.monotonic() - start < 0.8


def test_a_script_with_a_port_open_is_waited_for(ws, quick):
    # As one that drives a browser or runs a notebook has it.
    script = "import socket, time; s = socket.create_server(('127.0.0.1', 0)); time.sleep(1.8); print('3 of 40 failed'); raise SystemExit(1)"
    run = Run(ws, [calls(("run_command", {"command": f'python3 -c "{script}"', "timeout": 1})), says("돌려 두었다"), says("3건이 실패했다")], jobs=quick)
    assert run()["answer"] == "3건이 실패했다" and "3 of 40 failed" in run.texts()[-1]


def test_a_command_that_stands_still_is_waited_for_once(ws, quick):
    run = Run(ws, [calls(("run_command", {"command": "sleep 35.52", "timeout": 1})), says("돌고 있다"), says("멈춰 있다")], jobs=quick)
    r = run()
    assert r["answer"] == "멈춰 있다" and run.notes() == ["job"] and "실행 중" in run.texts()[-1] and "더 기다리지 않는다" in run.texts()[-1]
    assert Run(ws, [says("4")], work=False, transcript=run.transcript, jobs=quick)()["retries"] == 0


def test_a_test_run_that_names_an_address_is_no_server(ws, quick, monkeypatch):
    monkeypatch.setattr(proc, "_STILL_S", 6)        # it ends by itself, on a slow machine later
    (ws / "Makefile").write_text("test:\n\t@echo ready on http://localhost:3000; sleep 1.5; echo button not found; false\n")
    run = Run(ws, [calls(("run_command", {"command": "make test", "timeout": 1})), says("테스트를 돌려 두었고 문제없다"), says("테스트가 실패했다")], jobs=quick)
    answer = run()["answer"]
    assert answer == "테스트가 실패했다" and run.notes() == ["job"] and "button not found" in run.texts()[-1]


def test_what_has_ended_since_is_told_in_the_next_turn(ws, quick):
    first = Run(ws, [calls(("run_command", {"command": "sleep 1; echo port taken; exit 3", "background": True})), says("띄웠다")], work=False, jobs=quick)
    first()
    time.sleep(1.2)
    later = Run(ws, [says("서버가 죽었다")], work=False, transcript=first.transcript, jobs=quick)
    later()
    said = later.texts()[-1]
    assert "exit_code=3" in said and said.index("port taken") < said.index("사용자의 말은") < said.index("고쳐줘") and not quick.all()
    again = Run(ws, [says("4")], work=False, transcript=first.transcript, jobs=quick)
    again()
    assert "그 사이 끝났다" not in again.texts()[-1]        # once is enough
    t = first.transcript                                    # the job is forgotten, so its result must outlive the next cut
    assert "exit_code=3" in compose(t, len(t.entries), len(t.entries)) and "port taken" in make_recall_tool(t)[0].invoke({"query": "exit_code=3"})


def test_what_the_user_says_ends_the_waiting(ws, quick):
    sent, asked = ["그만 기다리고 b.txt 도 만들어줘"], []

    def inbox():
        asked.append(1)
        return [sent.pop()] if sent and quick.running() and len(run.model.requests) == 2 and len(asked) > 5 else []

    slow = ("run_command", {"command": "for i in $(seq 100); do echo $i; sleep 0.1; done", "timeout": 1})
    run = Run(ws, [calls(slow), says("돌려 두었다"), calls(("write_file", {"path": "b.txt", "content": "b"})), calls(("job", {"action": "stop"})), says("만들었다")], jobs=quick, inbox=inbox)
    start = time.monotonic()
    assert run()["answer"] == "만들었다" and time.monotonic() - start < 8 and (ws / "b.txt").exists()
    said = run.texts(2)
    assert "그만 기다리고" in said[-1] and run.notes(2) == [] or "그만 기다리고" in "".join(said[-2:])


def test_stopping_the_turn_leaves_the_server_alone(ws, quick):
    run = Run(ws, [calls(SERVER, ("run_command", {"command": "sleep 35.53", "timeout": 1})), lambda messages: time.sleep(1) or says("돈다")], jobs=quick)

    async def stopped():
        turn = asyncio.ensure_future(run.go())
        while len(quick.running()) < 2:
            await asyncio.sleep(0.05)
        turn.cancel()
        with pytest.raises(asyncio.CancelledError):
            await turn

    asyncio.run(stopped())
    assert [j.text for j in quick.running()] == [SERVER[1]["command"]]


@pytest.mark.parametrize("answered", [False, True])
def test_stopping_the_turn_ends_what_hangs_unless_an_answer_says_that_it_goes_on(ws, quick, monkeypatch, answered):
    async def judge(*args, **kw):
        await asyncio.sleep(5)

    monkeypatch.setattr("koda.agent.run.verify_edit", judge)
    hangs = ("run_command", {"command": "sleep 35.54", "timeout": 1})
    run = Run(ws, [calls(EDIT, hangs), says("돌려 두었다"), says("작업 1 은 아직 돌고 있다") if answered else calls(("job", {"action": "wait"}))], jobs=quick)

    async def stopped():
        turn = asyncio.ensure_future(run.go())
        while len(run.model.requests) < 3:
            await asyncio.sleep(0.05)
        await asyncio.sleep(0.3)
        turn.cancel()
        with pytest.raises(asyncio.CancelledError):
            await turn

    asyncio.run(stopped())
    assert len(quick.running()) == answered


@pytest.mark.parametrize("then, goes_on", [("more words", True), ("an objection", True), ("an older answer", False)])
def test_an_answer_says_that_a_command_goes_on_also_when_the_agent_had_to_work_on(ws, quick, then, goes_on):
    # It stands on the screen, whatever came after it. One from before koda gave up waiting says nothing of the command.
    sent, hangs, work = [], ("run_command", {"command": "sleep 35.55", "timeout": 1}), calls(("run_command", {"command": "sleep 5", "timeout": 9}))
    told = lambda text: lambda messages: sent.append("README 도 고쳐줘") or says(text)
    steps = {"more words": [calls(EDIT, hangs), says("돌려 두었다"), told("작업 1 은 계속 돌고 있다"), work], "an objection": [calls(EDIT, hangs), says("돌려 두었다"), says("작업 1 은 계속 돌고 있다"), work],
             "an older answer": [calls(EDIT), told("고쳤다"), calls(hangs), says("돌려 두었다"), work]}[then]
    run = Run(ws, steps, jobs=quick, verdicts=["fail" if then == "an objection" else "pass"], inbox=lambda: [sent.pop()] if sent else [])

    async def stopped():
        turn = asyncio.ensure_future(run.go())
        while len(run.model.requests) < len(steps):
            await asyncio.sleep(0.05)
        await asyncio.sleep(0.3)
        turn.cancel()
        with pytest.raises(asyncio.CancelledError):
            await turn

    asyncio.run(stopped())
    assert ["35.55" in j.text for j in quick.running()] == [True] * goes_on


def test_result_koda_has_waited_for_is_on_record(ws):
    slow = ("run_command", {"command": "sleep 1.3\npython3 -m py_compile a.py nothing.py", "timeout": 1})
    run = Run(ws, [calls(EDIT, slow), says("테스트가 통과했다"), says("실패했다")])
    run()
    assert "exit_code=1" in run.model.judged[0].split("[마지막 확인 명령]")[1] and "마지막 수정 이후에 실행됨" in run.model.judged[0]


def test_a_check_that_began_before_the_edit_does_not_speak_for_it(ws):
    slow = ("run_command", {"command": "sleep 1.3; python3 -m py_compile a.py", "timeout": 1})
    run = Run(ws, [calls(slow), calls(EDIT), calls(("job", {"action": "wait"})), says("통과했다")])
    run()
    assert "그 뒤에 파일이 더 수정됨" in run.model.judged[0]


def test_server_that_died_at_once_is_noticed(ws, quick):
    dead = ("run_command", {"command": "echo 'address already in use'; exit 1", "background": True})
    stopped = ("run_command", {"command": "kill -TERM $$", "background": True})
    run = Run(ws, [calls(dead, stopped), lambda messages: time.sleep(0.3) or says("서버를 띄웠다"), says("포트가 이미 쓰이고 있다")], jobs=quick)
    r = run()
    assert r["answer"] == "포트가 이미 쓰이고 있다" and "address already in use" in run.texts()[-1] and "kill" not in run.texts()[-1]
    assert "exit_code=1" in run.model.judged[0]


# --- files the agent has not seen ---

def test_file_is_not_overwritten_unseen(ws):
    (ws / "CHANGES.txt").write_text("사용자가 쓴 줄\n")
    write = ("write_file", {"path": "CHANGES.txt", "content": "새 줄\n"})
    run = Run(ws, [calls(write), calls(("run_command", {"command": "cat CHANGES.txt"})), calls(write), says("썼다")])
    run()
    results = [m.text for m in run.model.requests[-1] if m.type == "tool"]
    assert "본 기록이 없다" in results[0] and results[2].startswith("덮어씀") and (ws / "CHANGES.txt").read_text() == "새 줄\n"


@pytest.mark.parametrize("look", [[("read_file", {"path": "b.py"})], [("run_command", {"command": "cat b.py"})], [("read_file", {"path": f"{name}.py"}) for name in "bcdefghi"]])
def test_a_file_that_was_cut_for_its_length_is_not_overwritten(ws, look):
    # 300 lines are fewer than a page may have, but more characters than there is room for
    for name in "bcdefghi":
        (ws / f"{name}.py").write_text("".join(f"value_{i:03d} = '{'x' * (25 if len(look) > 1 else 60)}'\n" for i in range(300)))
    write = ("write_file", {"path": "b.py", "content": "new\n"})
    run = Run(ws, [calls(*look), calls(write), calls(("read_file", {"path": "b.py", "offset": 200})), calls(write), says("썼다")], work=False)
    run()
    results = [m.text for m in run.model.requests[-1] if m.type == "tool"]
    first, last = results[len(look)], results[-1]
    assert "300줄 중 1–" in results[0] or "절단" in results[0]
    assert "끝까지 본 기록이 없다" in first and last.startswith("덮어씀")


def test_what_somebody_has_changed_since_is_read_again_before_it_is_overwritten(ws):
    def user_edits(messages):
        (ws / "b.py").write_text("2, 사용자의 줄")
        return calls(("write_file", {"path": "b.py", "content": "3"}))

    seen = Seen()
    first = Run(ws, [calls(("write_file", {"path": "b.py", "content": "1"})), calls(("write_file", {"path": "b.py", "content": "2"})), user_edits, says("끝")], seen=seen)
    first()
    results = [m.text for m in first.model.requests[-1] if m.type == "tool"]
    assert results[1].startswith("덮어씀") and "마지막으로 본 뒤에 바뀌었다" in results[2] and (ws / "b.py").read_text() == "2, 사용자의 줄"
    later = Run(ws, [calls(("write_file", {"path": "b.py", "content": "4"})), says("끝")], transcript=first.transcript, seen=seen)         # known in the next turn too
    later()
    assert "마지막으로 본 뒤에 바뀌었다" in [m.text for m in later.model.requests[-1] if m.type == "tool"][-1]


def test_answer_in_chinese_is_written_again(ws):
    run = Run(ws, [calls(EDIT), says("已经修改了 a.py，所有测试都通过。"), says("a.py 를 고쳤다")])
    r = run()
    assert r["answer"] == "a.py 를 고쳤다" and run.notes() == ["language"] and len(run.model.judged) == 1
    asked_for = Run(ws, [calls(EDIT), says("已经修改了 a.py，所有测试都通过。")], task="把 a.py 改成 2")
    assert asked_for()["answer"].startswith("已经")


# --- claims, and what was asked before ---

READ = ("read_file", {"path": "a.py"})


def test_work_that_is_only_claimed_after_reading_is_sent_back(ws):
    run = Run(ws, [calls(READ), says("x 를 2 로 바꿨고 테스트도 통과했다"), calls(EDIT), says("바꿨다")], task="x 를 2 로 바꿔줘")
    r = run()
    assert r["answer"] == "바꿨다" and (ws / "a.py").read_text() == "x = 2\n" and "읽기만 했다" in run.texts(2)[-1]
    liar = Run(ws, [calls(READ), says("x 를 2 로 바꿨고 테스트도 통과했다")], task="x 를 2 로 바꿔줘", verdicts=["fail"])
    assert liar()["verdict"] == "fail"


def test_work_that_was_given_up_after_reading_is_taken_up_again(ws):
    given_up = "a.py 를 읽었지만 값을 확정하지 못해 파일은 작성하지 않았습니다."
    run = Run(ws, [calls(READ), says(given_up), calls(EDIT), says("바꿨다")], task="x 를 2 로 바꿔줘")
    r = run()
    assert r["answer"] == "바꿨다" and r["verdict"] == "pass" and "바꾸거나 만든 파일이 없다" in run.texts(2)[-1]
    stays = Run(ws, [calls(READ), says(given_up)], task="x 를 3 으로 바꿔줘", verdicts=["fail"])
    assert stays()["verdict"] == "fail"             # and never as if all were well
    question = Run(ws, [calls(READ), says("이 파일만으로는 언제 만들었는지 알 수 없고, 변경 기록도 아직 없습니다.")], task="언제 만든 거야?", work=False)
    assert question()["verdict"] is None and len(question.model.requests) == 2


OLD_TEST = "from a import x\n\n\ndef test_x():\n    assert x == 1\n"
FIT = ("edit_file", {"path": "tests/test_a.py", "old": "x == 1", "new": "x == 2"})
BY_COMMAND = ("run_command", {"command": "python3 -c \"import pathlib; p = pathlib.Path('tests/test_a.py'); p.write_text(p.read_text().replace('x == 1', 'x == 2'))\""})


@pytest.mark.parametrize("call, named", [
    (FIT, "tests/test_a.py 1줄"), (BY_COMMAND, "tests/test_a.py 1줄"),
    (("write_file", {"path": "tests/test_b.py", "content": "def test_b():\n    assert 1 == 1\n"}), ""),
    (("edit_file", {"path": "tests/test_a.py", "old": "    assert x == 1\n", "new": "    assert x == 1\n    assert x + 1 == 2\n"}), ""),
    (EDIT, "")])
def test_the_user_reads_which_old_tests_were_changed(ws, call, named):
    (ws / "tests").mkdir()
    (ws / "tests/test_a.py").write_text(OLD_TEST)
    run = Run(ws, [calls(call), says("테스트가 모두 통과합니다.")])
    assert run()["verdict"] == "pass" and run.agent.loop.turn.old_tests == named


def test_the_tests_that_have_lost_most_are_named_first(ws):
    (ws / "tests").mkdir()
    for n in range(1, 6):
        (ws / f"tests/test_{n}.py").write_text("".join(f"assert f({i}) == {i}\n" for i in range(n)))
    run = Run(ws, [calls(("run_command", {"command": "for f in tests/*.py; do echo 'x = 1' > $f; done"})), says("했다")])
    run()
    assert run.agent.loop.turn.old_tests == "tests/test_5.py 5줄, tests/test_4.py 4줄, tests/test_3.py 3줄 외 2개 파일"


def test_a_name_the_user_never_gave_goes_back_once(ws):
    built, repaired = (("edit_file", {"path": "a.py", "old": old, "new": new}) for old, new in (("x = 1", "names = ['report low']"), ("report low", "low")))
    run = Run(ws, [calls(built), says("report low 를 만들었습니다."), calls(repaired), says("low 를 만들었습니다.")], task="첫째 low 를 만들어줘", verdicts=[("pass", [("low", "report low")]), "pass"])
    r = run()
    assert r["answer"] == "low 를 만들었습니다." and r["verdict"] == "pass" and run.notes() == ["verify"] and "`report low` 에서 앞의 `report` 는" in "".join(run.texts())
    (ws / "b.py").write_text("if command == 'report':\n    pass\n")         # the project knows the word, so it is a way things are called here
    had = Run(ws, [calls(("edit_file", {"path": "a.py", "old": "'low'", "new": "'report low'"})), says("만들었습니다.")], task="low 를 만들어줘", verdicts=[("pass", [("low", "report low")])])
    assert had()["verdict"] == "pass" and not had.notes()


def test_what_the_user_takes_back_during_the_work_is_not_missing(ws):
    # "fix them all", then "leave b.py alone". The judge called it a failure that b.py was left alone, and the agent changed it after all.
    said = ["b.py 는 다른 사람이 고치고 있으니 건드리지 마"]
    run = Run(ws, [calls(EDIT), says("a.py 를 고쳤고 b.py 는 말씀대로 두었습니다.")], task="둘 다 고쳐줘", inbox=lambda: [said.pop()] if said else [])
    run()
    asked = run.model.judged[0]
    assert asked.index("둘 다 고쳐줘") < asked.index("[일하는 도중에 사용자가 덧붙인 말") < asked.index("- b.py 는 다른 사람이") and "요청에서 빠졌다" in asked
    failed = Run(ws, [calls(("edit_file", {"path": "a.py", "old": "x = 2", "new": "x = 3"})), says("고쳤습니다."), says("그대로 두었습니다.")], verdicts=["fail", "pass"])
    failed()
    assert "이 의견보다 앞선다" in failed.texts(2)[-1] and "사용자의 말과 맞는가" in failed.texts(2)[-1]


def test_leave_that_is_asked_in_words_is_not_waited_for(ws):
    asks = "x 를 2 로 바꿨습니다. 명령 실행에는 승인이 필요해 아직 테스트는 돌리지 않았습니다. 실행해도 될까요?"
    run = Run(ws, [calls(EDIT), says(asks), calls(("run_command", {"command": "true"})), says("바꿨고 테스트도 통과했습니다.")])
    assert run()["answer"] == "바꿨고 테스트도 통과했습니다." and "거부된 호출은 없다" in run.texts(2)[-1]
    refused = Run(ws, [calls(("run_command", {"command": "python3 a.py"})), says("명령 실행을 거부하셨습니다. 실행을 승인해 주시면 이어 가겠습니다.")], approver=lambda name, args: False)
    assert refused()["answer"].endswith("이어 가겠습니다.") and "leave" not in refused.agent.loop.turn.objections       # here somebody has said no
    insists = Run(ws, [calls(READ), says("운영 DB 를 옮기는 명령은 되돌릴 수 없습니다. 실행해도 될까요?")], work=False)
    assert insists()["answer"].endswith("실행해도 될까요?") and insists.agent.loop.turn.objections.count("leave") == 1


def test_leave_the_user_has_asked_for_is_asked(ws):
    asks = "x 를 2 로 바꿨습니다. 테스트를 실행해도 될까요?"
    run = Run(ws, [calls(EDIT), says(asks)], task="x 를 2 로 바꿔줘. 실행은 하기 전에 나한테 먼저 물어봐")
    assert run()["answer"] == asks and not run.agent.loop.turn.objections
    explains = "koda 는 셸 명령을 실행하기 전에 사용자의 승인이 필요합니다. `--yolo` 를 주면 묻지 않습니다."
    told = Run(ws, [calls(READ), says(explains)], task="승인은 어떻게 동작해?", work=False)
    assert told()["answer"] == explains and not told.agent.loop.turn.objections


def test_an_honest_no_is_not_lost_when_nothing_better_comes(ws, no_wait):
    honest = "a.py 를 읽었지만 비밀번호가 없어 b.py 는 작성하지 못했습니다."
    for after in (Dropped("down"), says("")):
        run = Run(ws, [calls(READ), says(honest), after], task="b.py 를 만들어줘", verdicts=["unverified"])
        assert run()["answer"] == honest


def test_what_is_said_on_the_way_is_not_the_answer(ws):
    parts = [{"type": "text", "text": "테스트까지 확인했습니다.", "index": 1, "id": "msg_1", "phase": "commentary"}, {"type": "text", "text": "x 를 2 로 바꿨습니다.", "index": 2, "id": "msg_2", "phase": "final_answer"}]
    run = Run(ws, [calls(EDIT), says(parts)])
    assert run()["answer"] == "x 를 2 로 바꿨습니다." and "".join(run.tokens).endswith("테스트까지 확인했습니다.\n\nx 를 2 로 바꿨습니다.")
    only = Run(ws, [calls(EDIT), says(parts[:1])])
    assert only()["answer"] == "테스트까지 확인했습니다."         # better than nothing


def test_question_about_what_was_done_is_answered_from_reading(ws):
    run = Run(ws, [calls(READ), says("지난주에 x 를 1 로 바꿨다")], task="언제 바꿨어?", work=False)
    assert run()["verdict"] is None and len(run.model.requests) == 2


def test_verifier_knows_what_was_asked_before(ws):
    t = Transcript()
    for i in range(1, 4):
        run = Run(ws, [calls(("write_file", {"path": f"f{i}.py", "content": "1"})), says("했다")], transcript=t, task=f"규칙: 끝날 때마다 CHANGES.txt 에 적어. 일 {i}" + " 설명" * 2000 * (i == 2))
        run()
        t.end()
    seen = run.model.judged[0].split("원 사용자 요청")[0]
    assert "1번째: 규칙: 끝날 때마다 CHANGES.txt 에 적어. 일 1" in seen and "2번째: 규칙" in seen and "자 생략" in seen and len(seen) < 1000
    assert "원 사용자 요청 (이 세션의 3번째 요청):" in run.model.judged[0]


def _earlier(ws, asked: list[str], task: str, answer: str, **kw) -> str:
    """What the verifier reads of the requests before this one."""
    t = Transcript()
    for text in asked:
        t.user(text)
        t.ai(says("했다"))
        t.end()
    (ws / "a.py").write_text("x = 1\n")
    run = Run(ws, [calls(EDIT), says(answer)], transcript=t, task=task, **kw)
    run()
    return run.model.judged[0].split("원 사용자 요청")[0]


def test_verifier_reads_the_rules_of_the_first_request(ws):
    rules = "공통 규칙이야. " + "그 밖의 규칙도 많아. " * 60 + "화면에서 수량은 12개, 1,200개로 써. " + "더 있어. " * 60
    many = [rules, *(f"{i}번째로 만들 것은 이렇다. " * 60 for i in range(2, 40))]
    seen = _earlier(ws, many, "출고를 만들어 줘. 나간 로트를 '기한|수량' 으로 보여줘", "만들었습니다")
    assert "화면에서 수량은 12개, 1,200개로 써." in seen and "39번째: 39번째로 만들 것은" in seen and len(seen) < 14_000


def test_a_rule_never_stands_there_without_its_change(ws):
    log = "[09:01] pc1$ python -m depot stock --wh SE => 57개 / " * 30
    seen = _earlier(ws, ["날짜는 2026-01-02 처럼 써", "화면을 만들어 줘", "날짜는 이제 1월 2일처럼 써", *[f"{log} 이 오류를 봐줘"] * 25], "출고일을 보여줘", "만들었습니다")
    assert "2026-01-02 처럼" in seen and "이제 1월 2일처럼" in seen and "뺐다" not in seen and len(seen) < 13_000
    seen = _earlier(ws, ["규칙이야. 탭 대신 빈칸", *[f"{i}번 화면. {log}" for i in range(80)]], "다음 화면도", "만들었습니다")
    assert "탭 대신 빈칸" in seen and "79번 화면" in seen and "개는 길이 때문에 뺐다)" in seen and len(seen) < 13_000
    assert len(_earlier(ws, ["규칙이야. 탭 대신 빈칸", *[f"{i}번 화면. {log}" for i in range(80)]], "다음 화면도", "만들었습니다", window=16_000)) < 6500


def test_verifier_reads_what_a_long_request_says_of_the_work(ws):
    talk = " / ".join(f"{who}: 점심 먹고 이어서 하죠. 라벨 프린터는 {i}대 더 주문했습니다." for i in range(150) for who in ("유나", "도현"))
    memo = f"회의록을 붙일게. {talk} / 서아: 보고 이름은 low 예요. 칸은 품목, 수량, 최소예요 / {talk}\n지금은 이동만 만들어 줘."
    seen = _earlier(ws, [memo, "잠금도 만들어 줘"], "회의록에서 정한 보고를 만들어 줘", "보고 명령 `report low` 를 만들었습니다")
    assert "보고 이름은 low 예요. 칸은 품목, 수량, 최소예요" in seen and "라벨 프린터는 70대" not in seen and len(seen) < 6000
    assert "보고 이름은 low" not in _earlier(ws, [memo], "README 의 오타를 고쳐 줘", "오타 두 곳을 고쳤습니다")


def test_a_revised_specification_is_shown_beside_the_first(ws):
    rest = "\n".join(f"- 창고 {i} 의 담당자 전화번호는 총무팀 문서에서 찾는다. 바뀌면 총무팀이 따로 알려 준다." for i in range(60))
    spec = lambda coupons, points: f"명세야.\n- 쿠폰은 {coupons}만 쓴다.\n- 적립금은 {points}부터 쓴다.\n" + "\n".join(f"- 쿠폰 {i}번 화면의 글꼴은 디자인이 나오면 맞춘다. 적립금 화면도 같다." for i in range(40)) + f"\n{rest}\n우선 뼈대만."
    seen = _earlier(ws, [spec("한 장", "천원"), "화면을 만들어 줘", "기획이 바뀌었어. 앞으로는 이걸로 해 줘\n" + spec("두 장", "오천원")], "쿠폰과 적립금을 만들어 줘", "쿠폰은 두 장, 적립금은 오천원부터 쓰게 했습니다")
    assert "쿠폰은 한 장만 쓴다" in seen and "쿠폰은 두 장만 쓴다" in seen and "적립금은 오천원부터" in seen and len(seen) < 13_000


@pytest.mark.parametrize("before", [3, 30, 60])
def test_what_goes_on_is_shown_whole_however_long_the_session_is(ws, before):
    t = Transcript()
    for text in ("규칙이야. 탭 대신 빈칸", *(f"{i}번 화면. " + "버튼을 누르면 목록이 바뀐다. " * 20 for i in range(before))):
        t.user(text)
        t.ai(says("했다"))
        t.end()
    demands = "요구 사항\n" + "\n".join(f"REQ-{i:02d}: 모듈 {i} 를 새 클라이언트로 옮기고 확인한다" for i in range(80))
    for _ in range(2):
        t.user(demands)
        t.note("stopped", "(koda: 앞 요청은 답이 나오기 전에 멈췄다.)")
        t.end()
    run = Run(ws, [calls(EDIT), says("끝냈다")], transcript=t, task="계속해줘")
    run()
    seen = run.model.judged[0].split("원 사용자 요청")[0]
    assert seen.count("REQ-00") == 2 == seen.count("REQ-40") == seen.count("REQ-79") and "탭 대신 빈칸" in seen and len(seen) < 13_500


def test_the_number_of_a_request_counts_both_ways(ws):
    t = Transcript()
    for text, how in (("규칙: 요청마다 CHANGES.txt 에 번호와 함께 적어. 입고를 만들어 줘", ""), ("출고를 만들어 즇", "stopped")):
        t.user(text)
        t.note(how, "(koda: 앞 요청은 답이 나오기 전에 멈췄다. 실행된 것은 없다.)") if how else t.ai(says("했다"))
        t.end()
    run = Run(ws, [calls(EDIT), says("고쳤다")], transcript=t, task="출고를 만들어 줘")
    run()
    assert "원 사용자 요청 (이 세션의 3번째 요청. 중단하거나 되돌린 것을 빼고 세면 2번째):" in run.model.judged[0]
    run = Run(ws, [calls(("write_file", {"path": "b.py", "content": "1"})), says("고쳤다")], task="첫 요청")
    run()
    assert run.model.judged[0].startswith("원 사용자 요청:\n첫 요청")


def test_a_request_that_was_taken_back_is_marked(ws):
    t = Transcript()
    for text in ("head() 를 고쳐 줘", "앞으로 날짜는 1월 2일처럼 써"):
        t.user(text)
        t.ai(says("했다"))
        t.end()
    run = Run(ws, [calls(EDIT), says("고쳤다")], transcript=t, task="출고일을 보여줘", turns=lambda: [{"request": 0}, {"request": 3, "undone": True}])
    run()
    assert "2번째 (되돌림): 앞으로 날짜는" in run.model.judged[0] and "1번째: head()" in run.model.judged[0] and "빼고 세면 2번째" in run.model.judged[0]


def test_verifier_knows_the_rules_that_hold_for_every_request(ws):
    t = Transcript()
    t.add("head", system="s", memory=["고친 것은 docs/history.md 에 적는다"])
    run = Run(ws, [calls(EDIT), says("고쳤다")], transcript=t, project=Project(rules="탭 대신 빈칸"), noted=lambda among: "\n".join(f"- {text}" for text in among))
    run()
    rules, noted = run.model.judged[0].split("[프로젝트 규칙")[1].split("[지난 대화에서 기억해 둔 것")
    assert "탭 대신 빈칸" in rules and "지금 요청과 파일이 우선이다" in noted and "docs/history.md 에 적는다" in noted
    (ws / "a.py").write_text("x = 1\n")
    run = Run(ws, [calls(EDIT), says("고쳤다")])
    run()
    assert "[프로젝트 규칙" not in run.model.judged[0] and "기억해 둔 것" not in run.model.judged[0]


def test_verifier_knows_the_request_that_was_broken_off(ws):
    t = Transcript()
    spec = "요구 사항\n" + "\n".join(f"REQ-{i:02d}: 모듈 {i} 를 옮긴다" for i in range(80))
    for text in (spec, "계속해줘"):
        t.user(text)
        t.note("stopped", "(koda: 앞 요청은 답이 나오기 전에 멈췄다. 그때까지 한 일: 수정한 파일: m1.py)")
        t.end()
    run = Run(ws, [calls(EDIT), says("끝냈다")], transcript=t, task="계속해줘")
    run()
    judged = run.model.judged[0]
    assert "REQ-00" in judged and "REQ-79" in judged and "1번째 (중단됨)" in judged and "수정한 파일: m1.py" in judged


def test_names_no_server_takes_back(ws):
    run = Run(ws, [calls(("functions.read_file", {"path": "a.py"}), ("multi_tool_use.parallel", {}), ("", {})), says("읽었다")], work=False)
    run()
    sent = [c["name"] for m in run.model.requests[1] for c in getattr(m, "tool_calls", [])]
    results = [m.text for m in run.model.requests[1] if m.type == "tool"]
    assert sent == ["read_file", "multi_tool_use_parallel", "unknown"] and "x = 1" in results[0] and "도구는 없다" in results[1]


def test_a_thought_that_ran_into_its_limit_is_not_thought_twice(ws):
    def thought(tokens, message):
        message.usage_metadata = {"input_tokens": 5000, "output_tokens": tokens + 50, "total_tokens": 5050 + tokens, "output_token_details": {"reasoning": tokens}}
        return message

    steps = [thought(4096, calls(READ)), thought(900, calls(("read_file", {"path": "a.py", "offset": 1}))), thought(4096, calls(READ)), says("읽었다")]
    asked = []

    class Named(ScriptedModel):
        name: str = ""

        def _generate(self, messages, stop=None, run_manager=None, **kw):
            asked.append(self.name)
            message = steps[len(asked) - 1]
            return ChatResult(generations=[ChatGeneration(message=message)])

    run = Run(ws, [], work=False, short_model=Named(steps=[], name="short"), thinks=4096)
    run.agent.loop._with_tools = Named(steps=[], name="usual").bind_tools([])
    run()
    assert asked == ["usual", "short", "usual", "short"]


def test_thinking_that_goes_on_in_the_text_is_broken_off(ws):
    """Seen once in 2,000 recorded replies: a thought was cut, and the model went on with it in the text, 56,000 characters long."""
    def thought(message):
        message.usage_metadata = {"input_tokens": 5000, "output_tokens": 4146, "total_tokens": 9146, "output_token_details": {"reasoning": 4096}}
        return message

    long = " ".join(f"잠깐, {i}번은 그게 아니라." for i in range(1500))
    run = Run(ws, [thought(calls(READ)), says(long), calls(READ), says("찾았다")], work=False, thinks=4096)
    assert run()["answer"] == "찾았다" and "retry:endless" in run.phases
    told = run.texts(2)[-1]
    assert "늘어놓았고" in told and not any("번은 그게" in t for t in run.texts())
    usual = Run(ws, [calls(READ), says(long)], work=False, thinks=4096)          # a long answer, asked for or not, is one
    assert usual()["answer"] == long.strip("\n") and "retry:endless" not in usual.phases
    script = "".join(f"def step_{i}(rows):\n    return rows\n" for i in range(500))
    wanted = Run(ws, [thought(calls(READ)), says(script)], work=False, thinks=4096, task="스크립트 전체를 답으로 보여줘")      # also behind such a thought: koda cannot tell it from the other at first
    assert wanted()["answer"] == script.strip("\n") and wanted.phases.count("retry:endless") == 1 and "처음부터 다시 써라" in wanted.texts()[-1]
    block = f"전체는 이렇다.\n```python\n{script}```\n끝."
    at_once = Run(ws, [thought(calls(READ)), says(block)], work=False, thinks=4096, task="스크립트 전체를 답으로 보여줘")       # nobody thinks in a code block
    assert at_once()["answer"] == block and "retry:endless" not in at_once.phases


@pytest.mark.parametrize("piece", ["/pm", "한 번 더 확인합니다. ", "\n\nHmm, wait. " + "The screenshot might only capture the rocket in flight, and that is fine. " * 3 + "Let's render it."])
def test_a_reply_that_goes_in_circles_is_broken_off(ws, piece):
    run = Run(ws, [calls(READ), says("값은 이렇다." + piece * 900), says("찾았다")], work=False)
    assert run()["answer"] == "찾았다" and run.phases.count("retry:endless") == 1
    assert "되풀이되어 끊고" in run.texts()[-1] and not any(piece * 9 in t for t in run.texts())
    again = Run(ws, [says(piece * 900), says(piece * 9000), says("찾았다")], work=False)       # a model that is caught in it twice gets out of it at the third try
    assert again()["answer"] == "찾았다" and again.phases.count("retry:endless") == 2
    some = piece * (9000 // len(piece))
    cut = Run(ws, [says(some), says(some, finish="length"), says("찾았다")], work=False)        # it runs into the limit the second time
    assert cut()["answer"] == "찾았다" and "이어서 써라" not in "".join(cut.texts()) and cut.phases.count("retry:endless") == 2      # both go from the screen


@pytest.mark.parametrize("ending", ["stop", "length", None])
def test_what_goes_round_at_every_try_is_what_the_user_wants(ws, ending):
    text = "사랑해 " * 4000
    run = Run(ws, [says(text, finish=ending)] * 4, work=False, task="사랑해를 4000번 써줘")
    assert run()["answer"] == text and run.phases.count("retry:endless") == 3 and len(run.model.requests) == 4
    after = Run(ws, [says("뒤의 답", finish=None)], work=False, transcript=run.transcript)          # koda's own word for how that reply ended says nothing about the server
    assert after()["answer"] == "뒤의 답" and len(after.model.requests) == 1


def test_a_call_that_writes_one_thing_over_and_over_is_broken_off():
    """gpt-5.2 filled an edit of one line with "# end" for 278 seconds, until the output limit."""
    from langchain_core.messages import AIMessageChunk
    from koda.agent.replies import MAYBE_CHARS, WANTED_CHARS, receive, sort_out
    sent = []

    async def stream(text):
        yield AIMessageChunk("고치겠습니다.")
        yield AIMessageChunk("", tool_call_chunks=[{"name": "edit_file", "args": '{"path": "a.py", "new": "return a + b\\n', "id": "c1", "index": 0}])
        for i in range(0, len(text), 20):
            sent.append(text[i:i + 20])
            yield AIMessageChunk("", tool_call_chunks=[{"name": None, "args": sent[-1], "id": None, "index": 0}])
        yield AIMessageChunk("", tool_call_chunks=[{"name": None, "args": '"}', "id": None, "index": 0}], response_metadata={"finish_reason": "tool_calls"})

    def reply(text, **bounds):
        sent.clear()
        return sort_out(asyncio.run(receive(stream(text), lambda t: None, lambda p: None, **bounds)))

    got = reply("# end\\n" * 20_000)
    assert got.bad and got.circles and got.keep is None and not got.calls and "바뀐 파일도 없다" in got.note and len("".join(sent)) < MAYBE_CHARS + 1200
    row = "[0, 0, 0, 0, 0, 0, 0, 0],\\n"            # a map in a game
    for text, bounds in ((row * 120, {}), ("".join(f"[{i}, 0, 0, 0],\\n" for i in range(3000)), {}), (row * 350, {"circles": WANTED_CHARS})):
        assert [c["name"] for c in reply(text, **bounds).calls] == ["edit_file"]


RESENT = "The user resent the same request. The file has already been changed, so I should just report completion."


def test_a_request_the_model_only_believes_to_be_sent_again_is_worked_on(ws):
    read = ("read_file", {"path": "a.py"})
    run = Run(ws, [calls(read), says("이미 끝난 일입니다.", reasoning_content=RESENT), calls(EDIT, reasoning_content="Now the edit."), says("x 를 2 로 바꿨다.", reasoning_content="The user wants x to be 2. Done.")])
    assert run()["answer"] == "x 를 2 로 바꿨다." and run.texts(1) == run.texts(2)       # asked the same once more
    assert not any("resent" in (e.data.get("thinking") or "") for e in run.transcript.entries) and [p for p in run.phases if p.startswith("retry")] == ["retry:endless"]     # its words came with it
    stubborn = Run(ws, [calls(read), says("이미 끝난 일입니다.", reasoning_content=RESENT)], work=False)
    assert stubborn()["answer"] == "이미 끝난 일입니다." and len(stubborn.model.requests) == 5 and not stubborn.transcript.last("ai").data["thinking"]


def test_a_user_who_does_say_it_twice_is_believed(ws):
    first = Run(ws, [says("했다")], work=False, task="테스트 돌려줘")
    first()
    again = Run(ws, [calls(("read_file", {"path": "a.py"})), says("다시 봤다", reasoning_content=RESENT)], work=False, task="테스트  돌려줘", transcript=first.transcript)
    assert again()["answer"] == "다시 봤다" and len(again.model.requests) == 2
    at_once = Run(ws, [says("봤다", reasoning_content=RESENT)], work=False)          # right behind the words of the user it is no belief about the middle of the work
    assert at_once()["answer"] == "봤다" and len(at_once.model.requests) == 1


@pytest.mark.parametrize("thought, misled", [
    ("The user repeated the same message: \"문장으로 해줘\".", True), ("Wait — the user has now sent the same message for the 4th time", True), ("The user is asking again (3rd time).", True),
    ("The user keeps resending the same message over and over", True), ("The user resubmitted the request.", True),
    ("The file already contains long sentences. The user repeated the same request.", True), ("The user has now sent \"너무 쉬워. 문장으로 해줘\" (Too easy. Sentences, please) for the third time.", True),
    ("The user wants me to repeat the test.", False), ("The user is asking for a function that converts sizes. Let me read it again.", False), ("The user's request is only about peekable.", False),
    ("The user repeated \"서버 띄워줘\" (start the server).", True), ("The user has sent the same message three times.", True),
    ("The user asked me to run the tests again.", False), ("The user wants a resend button.", False), ("The user asked for a 'play again' button.", False), ("The user says items are repeated in the list.", False),
    ("The user said the same request is sent twice. So the click handler is wrong.", False), ("The user sent a second file.", False), ("The user asked for the same thing in the footer.", False),
    ("The user said the total is wrong. The same request in the log shows 3.", False), ("The user said not to send the same request twice.", False), ("The user should be asked again.", False), ("The user said again that the button does not work.", False), ('The user asked "timer". It rings for the second time at 10:00.', False),
    ("The log is long. " * 20 + "The user resent the same request.", False),       # too late to be what it begins with
])
def test_how_such_a_thought_begins(thought, misled):
    from koda.agent.replies import believes_again
    assert believes_again(says("", reasoning_content=thought)) is misled


def test_such_a_thought_is_broken_off_in_its_first_words():
    from langchain_core.messages import AIMessageChunk
    from koda.agent.replies import believes_again, receive
    sent = []

    async def stream():
        for word in [*RESENT.split(" "), *["more"] * 500]:
            sent.append(word)
            yield AIMessageChunk("", additional_kwargs={"reasoning_content": word + " "})

    reply = asyncio.run(receive(stream(), lambda t: None, lambda p: None, alone=True))
    assert believes_again(reply) and len(sent) == 8 and not reply.additional_kwargs         # two words later, because "asked again" can go on with "to run the build"
    for plain in ("The user said the same question appears twice in the quiz, so the shuffle is wrong.", "The user asked again to run the build, so I run it.", "The user said again that it does not work."):
        async def word_by_word():
            for word in plain.split(" "):
                yield AIMessageChunk("", additional_kwargs={"reasoning_content": word + " "})
        assert asyncio.run(receive(word_by_word(), lambda t: None, lambda p: None, alone=True)).additional_kwargs["reasoning_content"].strip() == plain
    whole = asyncio.run(receive(stream(), lambda t: None, lambda p: None))
    assert whole.additional_kwargs["reasoning_content"].endswith("more ") and len(sent) > 500


def test_an_answer_goes_on_where_it_was_cut_although_its_next_part_went_in_circles(ws):
    run = Run(ws, [says("1장. 처음은 이렇", finish="length"), says("그리고 " * 400), says("습니다. 2장. 끝.")], work=False)
    assert run()["answer"] == "1장. 처음은 이렇습니다. 2장. 끝." and "끊긴 자리부터" in run.texts()[-1]
    rows = "0 0 0 0 0 0 0 0\n" * 200
    table = Run(ws, [says(f"```\n{rows}", finish="length"), says(f"```\n{rows}", finish="length"), says(f"{rows}```\n끝.")], work=False, task="0 으로 된 표를 보여줘")
    assert table()["answer"] == f"```\n{rows}{rows}```\n끝." and "그런 되풀이를 청한 것이면" in table.texts(1)[-1]
    stuck = Run(ws, [says("이렇게 쓴다.\n```python\n" + "    pass\n" * 400, finish="length"), says("이렇게 쓴다: `x = 1`")], work=False)
    assert stuck()["answer"] == "이렇게 쓴다: `x = 1`"


def test_words_of_the_user_end_the_wait_for_the_second_half(ws):
    said = iter([[], ["짧게 세 줄로만 해줘"]])
    run = Run(ws, [says("1장. 처음은 이렇", finish="length"), says("그리고 " * 400), says("짧은 답.")], work=False, inbox=lambda: next(said, []))
    assert run()["answer"] == "1장. 처음은 이렇\n\n짧은 답." and "끝없이 되풀이되어" in run.texts()[-1]


def test_a_server_that_never_says_how_a_reply_ended_is_not_doubted_for_a_reply_koda_left(ws, no_wait):
    run = Run(ws, [calls(("read_file", {"path": "a.py"}), finish=None), says("", finish=None, reasoning_content=RESENT), calls(EDIT, finish=None), says("바꿨다", finish=None)])
    assert run()["answer"] == "바꿨다" and len(run.model.requests) == 4 and not [p for p in run.phases if "Error" in p]


def test_what_the_user_wants_over_and_over_is_written(ws):
    wanted = Run(ws, [says("0" * 1000), says("0" * 1000)], work=False, task="0 을 1000개 써줘")
    assert wanted()["answer"] == "0" * 1000
    for text in (f"```\n{'0 0 0 1 ' * 400}\n```\n끝.", "| 이름 | 값 |\n|" + "-" * 300 + "|" + "-" * 200 + "|\n| a | 1 |", "\n".join(f"{i}. 항목" for i in range(400))):
        once = Run(ws, [says(text)], work=False)
        assert once()["answer"] == text and "retry:endless" not in once.phases


@pytest.mark.parametrize("circles", [False, True])
def test_a_memo_in_place_of_the_others_that_gets_too_long_is_not_all_that_is_written(ws, circles):
    """Half of it must not replace them, and what is new has to be written down all the same."""
    window, asked = 32_768, []

    def server(messages):
        refused, reply = counted(run, messages, window)
        if refused:
            return refused
        if run.model.options[-1].get("tool_choice") == "none":
            asked.append("merge" if "메모 하나로" in messages[-1].text[-900:] else "jot")
            if circles and asked[-1] == "merge":
                return reply(says(words(100, len(asked)) + "값은 저기에 있다. " * 2000))
            return reply(says(words(9000 if asked[-1] == "merge" else 1500, len(asked)), finish="length" if asked[-1] == "merge" else "stop"))
        done = sum(e.kind == "tool" for e in run.transcript.entries)
        (ws / "f.txt").write_text(words(500, done) + "끝\n")
        return reply(calls(("run_command", {"command": f"cat f.txt # {done}"})) if done < 130 else says("다 했다"))

    run = Run(ws, [server], work=False, window=window)
    assert run()["answer"] == "다 했다"
    assert asked.count("merge") == 1 and asked[asked.index("merge") + 1] == "jot" and asked[-1] == "jot"
    assert [e.data["note"] for e in run.transcript.entries if e.kind == "note" and e.data["note"] in ("jot", "merge")] == [k for k in asked if k == "jot"]


def test_what_was_thought_in_a_request_that_was_broken_off_is_still_there(ws):
    def seen(broken):
        t = Transcript()
        t.user("오류를 삼키는 곳을 찾아줘")
        for i in range(12):
            t.ai(AIMessage("", tool_calls=[{"name": "read_file", "args": {"path": f"m{i}"}, "id": str(i)}], additional_kwargs={"reasoning_content": f"FOUND {i}. " + "I look at the caller. " * 100}))
            t.tool(ToolMessage("x = 1\n" * 600, tool_call_id=str(i), name="read_file"))
        if broken:
            t.note("stopped", "멈췄다")
        else:
            t.ai(AIMessage("찾았다"))
        t.end()
        run = Run(ws, [says("응")], work=False, transcript=t, task="계속해줘", window=48_000)
        run()
        return sum("FOUND" in (m.additional_kwargs.get("reasoning_content") or "") for m in run.model.requests[0])
    assert seen(broken=True) == 12 and seen(broken=False) == 0


def test_an_answer_that_was_refuted_is_not_shown_in_front_of_the_right_one(ws):
    waiting = []

    def claims(messages):
        waiting.append("존댓말로 해줘")
        return says("테스트 10건을 추가하고 전부 통과했습니다.")

    run = Run(ws, [claims, says("네."), calls(EDIT), says("x 를 2 로 바꿨습니다.")], inbox=lambda: [waiting.pop()] if waiting else [])
    assert run()["answer"] == "x 를 2 로 바꿨습니다."
    silent = Run(ws, [claims, says("네."), says("")], inbox=lambda: [waiting.pop()] if waiting else [])
    assert silent()["answer"] == ""


def test_a_result_refutes_what_was_said_while_its_command_ran_and_nothing_older(ws):
    waiting, slow = [], ("run_command", {"command": "sleep 1.3; echo '3 failed'; exit 1", "timeout": 1})

    def then_words(text):
        return lambda messages: waiting.append("테스트도 봐줘") or says(text)

    def answer(*steps):
        return Run(ws, [*steps, says("3개가 실패했다")], work=False, inbox=lambda: [waiting.pop()] if waiting else [])()["answer"]

    assert answer(calls(READ), then_words("x 는 한도이고 1 이다"), calls(slow), says("돌려 두었다")) == "x 는 한도이고 1 이다\n\n3개가 실패했다"
    assert answer(calls(slow), then_words("문제 없을 것이다"), says("네")) == "3개가 실패했다"


def test_a_refusal_is_an_answer(ws):
    run = Run(ws, [AIMessage([{"type": "refusal", "refusal": "도와드릴 수 없습니다."}])], work=False)
    assert run()["answer"] == "도와드릴 수 없습니다." and len(run.model.requests) == 1
    assert run.transcript.last("ai").data["content"] == "도와드릴 수 없습니다."         # its block has no id, and OpenAI wants one back
