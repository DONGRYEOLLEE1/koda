from __future__ import annotations

import asyncio
import os
import re
import time
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from harness import PNG, Run, calls, says
from langchain_core.messages import AIMessage, ToolMessage

import koda.agent.loop as loop
from koda import proc
from koda.agent.calls import change_in_words
from koda.agent.context import count_tokens, text_tokens
from koda.agent.summary import compose
from koda.approvals import Changed
from koda.artifacts import ArtifactStore
from koda.facts import again
from koda.config import store_of
from koda.memory import Memory
from koda.prompts import note_text
from koda.seen import Seen
from koda.tools.ask import make_ask_tool
from koda.tools.memory import make_memory_tool
from koda.tools.recall import make_recall_tool
from koda.transcript import SUMMARY, Transcript
from koda.workspace import Workspace

READ = ("read_file", {"path": "a.py"})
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
    monkeypatch.setattr(loop, "_WAITS_S", (0, 0.01))


# --- one conversation from request to settled answer ---

def test_edit_check_answer(ws):
    run = Run(ws, [calls(EDIT), calls(TEST), says("고쳤다")])
    r = run()
    assert (r["answer"], r["verdict"], r["retries"]) == ("고쳤다", "pass", 0)
    assert (ws / "a.py").read_text() == "x = 2\n"
    assert [p for p in run.phases if not p.startswith("tool:")] == ["verify"]
    assert "M a.py" in run.model.judged[0] and "+x = 2" in run.model.judged[0]


_BODY = "def total(items):\n    out = 0\n    for i in items:\n        out += i\n    return out\n\n\nprint(total([1]))\n"
_PATCH = ("patch_file", {"path": "a.py", "start_line": 1, "end_line": 5, "replacement": "def total(items):\n    return sum(items)", "expected_head": "def total(items):"})


@pytest.mark.parametrize("call, meanwhile, made", [
    (_PATCH, lambda text: text.replace("    for i in items:\n", "    check(items)        # mine\n    for i in items:\n"), False),
    (("edit_file", {"path": "a.py", "old": "out", "new": "acc", "replace_all": True}), lambda text: text + "\nprint('timeout')\n", False),
    (("edit_file", {"path": "a.py", "old": "    out = 0", "new": "    out = 1"}), lambda text: text + "\n" * 9 + "print('far below')\n", True),
    (("edit_file", {"path": "a.py", "old": "    return out", "new": "    return out or 0"}), lambda text: "# one more line on top\n\n\n\n" + text, True), (_PATCH, lambda text: text, True)])
def test_only_the_change_that_somebody_has_agreed_to_is_made(ws, call, meanwhile, made):
    # The card can wait for minutes, and the person has the file open in an editor.
    (ws / "a.py").write_text(_BODY)

    def approver(name, args, why=""):
        (ws / "a.py").write_text(meanwhile(_BODY))
        return True
    run = Run(ws, [calls(("read_file", {"path": "a.py"})), calls(call), says("끝")], approver=approver)
    run()
    assert ((ws / "a.py").read_text() != meanwhile(_BODY)) is made and ("changed while the user was looking at this edit" in run.texts(2)[-1]) is not made


def test_an_edit_that_the_system_forbids_is_a_call_that_has_failed(ws):
    # The question about it could not be made, and so nobody heard of the call: the agent was told that it had used no tool.
    (ws / "a.py").chmod(0)
    try:
        run = Run(ws, [calls(EDIT), says("읽을 권한이 없습니다")])
        run()
        assert "PermissionError" in run.texts(1)[-1] and "could not be processed" not in run.texts(1)[-1] and len(run.model.requests) == 2 and len(run.log.calls) == 1
    finally:
        (ws / "a.py").chmod(0o644)


def test_failed_verdict_continues_the_same_conversation(ws):
    run = Run(ws, [calls(EDIT), says("끝"), calls(("write_file", {"path": "b.py", "content": "y"})), says("b.py 도 만들었다")], verdicts=["fail", "pass"])
    r = run()
    assert (r["answer"], r["verdict"], r["retries"]) == ("b.py 도 만들었다", "pass", 1)
    third = run.texts(2)
    assert "고쳐줘" in third and "끝" in third and any("Edited: a.py" in t for t in third)       # request, first answer and first edit are all still there
    assert "빠진 요구" in third[-1] and run.notes(2) == ["verify"]
    note, = (e for e in run.transcript.entries if e.kind == "note")
    assert again(note.data["why"]).said.startswith("빠진 것: ") and "edit:" + again(note.data["why"]).said.splitlines()[0] in run.phases         # the person hears why it goes on


def test_the_verifier_knows_what_a_yes_replies_to(ws):
    asked = Run(ws, [calls(("list_files", {"path": "."})), says("b.py 는 없습니다. 이름이 비슷한 a.py 를 고칠까요?")], work=False, task="b.py 의 x 를 2 로 바꿔줘")
    asked()
    run = Run(ws, [calls(EDIT), says("바꿨다")], task="응 그거 맞아", transcript=asked.transcript)
    run()
    assert "Request 1: b.py 의 x 를 2 로 바꿔줘" in run.model.judged[0] and "[Previous answer]\nb.py 는 없습니다. 이름이 비슷한 a.py 를 고칠까요?" in run.model.judged[0]


def test_second_failed_verdict_ends_the_turn(ws):
    run = Run(ws, [calls(EDIT), says("끝")], verdicts=["fail"])
    r = run()
    assert (r["verdict"], r["retries"], len(run.model.judged)) == ("fail", 1, 2)


# --- answers that must not stand ---

def test_a_claim_without_any_tool_is_sent_back_once_then_fails(ws):
    run = Run(ws, [says("테스트 10건을 추가하고 커밋했습니다.")])
    r = run()
    assert (r["verdict"], r["verify_detail"]) == ("fail", "Nothing was changed or run in this request.") and run.notes() == ["no_work"]
    assert not run.model.judged           # nobody has to judge that nothing has happened


def test_a_question_in_front_of_such_a_claim_is_no_work(ws):
    asks = calls(("ask_user", {"question": "어디에 저장할까요?", "options": [{"label": "SQLite"}]}))
    run = Run(ws, [asks, says("저장 기능을 넣고 테스트까지 돌렸습니다.")], own_tools=make_ask_tool(lambda question, options: None, Workspace(ws)))
    r = run()
    assert (r["verdict"], r["verify_detail"]) == ("fail", "Nothing was changed or run in this request.") and run.notes() == ["no_work"] and not run.model.judged


def test_a_question_behind_such_a_claim_is_no_failure(ws):
    def asks_back(messages):
        run.model.work = False
        return says("버튼이 두 개입니다. 어느 것을 바꿀까요?")
    run = Run(ws, [says("버튼 색을 바꿨습니다."), asks_back])
    assert run()["verdict"] is None and run.notes() == ["no_work"]


def test_a_call_that_was_refused_does_not_undo_what_has_run(ws):
    run = Run(ws, [calls(READ), calls(("run_command", {"command": "sudo ls"})), says("x 는 1 입니다")], work=False, task="x 가 뭐야?")
    assert run()["verdict"] == "pass" and "read_file" in run.model.judged[0] and "blocked by koda" in run.model.judged[0]


def test_files_can_be_read_again_once_the_conversation_was_cut(ws):
    for i in range(12):
        (ws / f"f{i}.txt").write_text(f"{i} 줄\n" * 700)
    reads = [calls(("read_file", {"path": f"f{i}.txt"})) for i in range(12)]
    run = Run(ws, [*reads * 4, says("모두 읽었다")], window=20_000, work=False)
    assert run()["answer"] == "모두 읽었다" and all(e.data["ok"] for e in run.transcript.entries if e.kind == "tool")


def test_an_answer_in_the_language_the_rules_ask_for_stands(ws):
    (ws / "AGENTS.md").write_text("답은 항상 한국어로 쓴다.\n")
    run = Run(ws, [calls(READ), says("x 의 값은 1 입니다.")], task="what is x in a.py?", work=False)
    assert run()["answer"] == "x 의 값은 1 입니다." and len(run.model.requests) == 2


def test_such_a_claim_does_not_come_back_as_the_answer(ws):
    claim = says("테스트 10건을 추가하고 커밋했습니다.")
    with pytest.raises(httpx.TransportError):               # the server dies after koda sent the claim back
        Run(ws, [claim, Dropped("down")], retry_s=0.05)()
    run = Run(ws, [claim, calls(EDIT), says("")])
    assert run()["answer"] == "" and len(run.model.asked) == 1


def test_an_answer_about_files_nobody_has_opened_is_sent_back(ws):
    def after_read(messages):
        assert "x = 1" in messages[-1].text
        run.model.unseen = False
        return says("x 하나뿐이다")

    run = Run(ws, [says("a.py 3번째 줄에 y 가 있다"), calls(READ), after_read], work=False, unseen=True, task="a.py 에 뭐가 있어?")
    r = run()
    assert (r["answer"], r["verdict"]) == ("x 하나뿐이다", None) and run.notes(1) == ["no_work"]
    later = Run(ws, [says("x 는 한도다")], work=False, task="그게 뭐야?", transcript=run.transcript)
    assert later()["answer"] == "x 는 한도다" and "[Previous answer]\nx 하나뿐이다" in later.model.asked[0]
    assert later.model.asked[0].count("read_file(") == 1          # what has been read before needs no second look


@pytest.mark.parametrize("server", [{"work": False}, {"structured": False}])
def test_a_question_is_just_answered(ws, server):
    run = Run(ws, [says("배스천은 접속 관문이다")], **server)
    r = run()
    assert (r["answer"], r["verdict"]) == ("배스천은 접속 관문이다", None) and len(run.model.requests) == 1 and not run.model.judged


def test_words_in_front_of_a_call_are_no_answer(ws):
    first = calls(EDIT, text="먼저 파일을 보겠습니다.")
    run = Run(ws, [first, first, first, first, says("x 를 2 로 바꿨다")], max_calls=1)
    assert run()["answer"] == "x 를 2 로 바꿨다"


def test_empty_answer_continues_with_tools(ws):
    run = Run(ws, [calls(("read_file", {"path": "a.py"})), says(""), calls(EDIT), says("고쳤다")])
    assert run()["answer"] == "고쳤다"
    assert run.notes(2) == ["empty"] and (ws / "a.py").read_text() == "x = 2\n"


def test_answer_that_stays_empty_ends_the_turn_and_the_work_stays(ws):
    run = Run(ws, [calls(EDIT), says("")])
    r = run()
    assert (r["answer"], r["empty_reason"], r["empty_retries"], len(run.model.requests)) == ("", "no_content", 1, 3) and (ws / "a.py").read_text() == "x = 2\n"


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
    assert "The reply was cut off at the output limit" in second[-1].text and len(str(second[-2].tool_calls)) < 1000     # the cut text does not fill the context


def test_cut_replies_do_not_go_on_forever(ws):
    run = Run(ws, [calls(EDIT, finish="length")])
    run()
    assert len(run.model.requests) < 10 and (ws / "a.py").read_text() == "x = 1\n"


def test_broken_json_goes_back_to_the_model(ws):
    broken = AIMessage("", invalid_tool_calls=[{"name": "edit_file", "args": '{"path": "a.py", "old": "\\d"', "id": "bad", "error": "Invalid \\escape", "type": "invalid_tool_call"}],
                       response_metadata={"finish_reason": "tool_calls"})
    run = Run(ws, [broken, calls(EDIT), says("고쳤다")])
    assert run()["answer"] == "고쳤다"
    assert "were not valid JSON" in run.model.requests[1][-1].text


def test_call_with_unfinished_arguments_is_not_run_even_if_the_server_says_nothing(ws):
    half = calls(("write_file", {"path": "a.py", "content": "LIMIT = 10"}), ("read_file", {"path": "a.py"}))
    half.additional_kwargs["cut_calls"] = [half.tool_calls[0]["id"]]
    run = Run(ws, [half, says("끝")])
    run()
    assert (ws / "a.py").read_text() == "x = 1\n"
    results = [m.text for m in run.model.requests[1] if m.type == "tool"]
    assert any("The reply was cut off at the output limit" in t for t in results) and any("x = 1" in t for t in results)      # the intact read of the same reply ran


def test_intact_call_next_to_a_broken_one_still_runs(ws):
    mixed = calls(EDIT)
    mixed.invalid_tool_calls = [{"name": "read_file", "args": "{", "id": "bad", "error": "x", "type": "invalid_tool_call"}]
    run = Run(ws, [mixed, says("고쳤다")])
    run()
    assert (ws / "a.py").read_text() == "x = 2\n"


def test_thinking_that_used_up_the_reply_is_dropped(ws):
    run = Run(ws, [says("", finish="length", reasoning_content="생각 " * 5000), calls(EDIT), says("고쳤다")])
    assert run()["answer"] == "고쳤다"
    assert "The thinking used up the output limit" in run.texts(1)[-1] and not any(m.additional_kwargs.get("reasoning_content") for m in run.model.requests[1])


def test_cut_answer_is_continued_and_joined(ws):
    run = Run(ws, [says("앞부분 ", finish="length"), says("뒷부분")], work=False)
    assert run()["answer"] == "앞부분 뒷부분"


def test_cut_answer_is_joined_across_a_reply_that_was_all_thinking(ws):
    run = Run(ws, [says("앞부분 ", finish="length"), says("", finish="length", reasoning_content="생각"), says("뒷부분")], work=False)
    assert run()["answer"] == "앞부분 뒷부분"


# --- a person says no ---

def test_a_no_is_asked_for_once(ws):
    asked = []
    run = Run(ws, [calls(("run_command", {"command": "python3 -c 'print(1)'"})), says("거부되어 실행하지 않았다")], approver=lambda n, a: bool(asked.append(n)), verdicts=["fail"])
    r = run()
    assert asked == ["run_command"] and r["retries"] == 0 and r["verdict"] == "unverified"
    assert run.log.declined and not run.log.calls and run.log.digest() == ""


def test_words_instead_of_a_yes_reach_the_agent_before_anything_else_runs(ws):
    said, asked = [], []

    def approver(name, args, why=""):
        asked.append(args["command"])
        return True if len(asked) > 1 else said.append("npm 말고 pnpm 으로 해")

    commands = lambda *names: calls(*(("run_command", {"command": f"touch {name}"}) for name in names))
    run = Run(ws, [commands("npm-1", "npm-2"), commands("pnpm"), says("끝")], approver=approver, inbox=lambda: [said.pop()] if said else [])
    run()
    assert asked == ["touch npm-1", "touch pnpm"] and [p.name for p in ws.glob("*npm*")] == ["pnpm"]
    *_, first, second, words = run.model.requests[1]
    assert "This call was not run" in first.text and "This call was not run" in second.text and words.text == "npm 말고 pnpm 으로 해"
    assert not run.log.declined and "the user said something else instead of approving" in run.log.evidence()


def test_the_person_can_change_a_command_before_it_runs(ws):
    asked = []
    to = {"touch npm": Changed("touch pnpm"), "touch x": Changed("sudo true"), "git push": Changed("git push --force")}

    def approver(name, args, why=""):
        asked.append((args["command"], args.get("description"), bool(why)))
        return to.get(args["command"], False)

    commands = [calls(("run_command", {"command": command, "description": "설치"})) for command in to]
    run = Run(ws, [*commands, says("끝")], approver=approver)
    run()
    assert asked == [("touch npm", "설치", False), ("touch x", "설치", False), ("git push", "설치", False), ("git push --force", None, True)]          # koda is heard about the new one as about any other
    first, second, third = [e for e in run.transcript.entries if e.kind == "tool"]
    assert (ws / "pnpm").exists() and not (ws / "npm").exists() and "`touch pnpm`" in first.data["content"] and first.data["args"] == {"command": "touch pnpm"}
    assert "sudo" in second.data["content"] and second.data["fate"] == third.data["fate"] == "declined" and [args for _, args, *_ in run.log.calls] == ["touch pnpm"]
    assert run.texts(1)[-1] == "$ touch npm\n→ $ touch pnpm" and [p for p in run.phases if p.startswith("said:")] == ["said:$ touch npm\n→ $ touch pnpm"]          # it has run, so it is something the user has said
    assert "`git push --force`" in run.texts(3)[-1] and not any("→" in text for i in (2, 3) for text in run.texts(i)[-1:])         # and what they did not let run in the end is not


def test_a_changed_command_that_is_stopped_is_told_as_the_one_that_ran(ws):
    async def main():
        run = Run(ws, [calls(("run_command", {"command": "touch theirs", "description": "올리기"})), says("끝")], approver=lambda name, args, why="": Changed("touch begun; sleep 30"))
        task = asyncio.create_task(run.go())
        while not (ws / "begun").exists():
            await asyncio.sleep(0.02)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        return run

    run = asyncio.run(main())
    result, = [e.data for e in run.transcript.entries if e.kind == "tool"]
    killed = Transcript()           # koda was killed instead
    killed.user("해줘")
    killed.ai(calls(("run_command", {"command": "touch theirs"})))
    killed.add("change", call=killed.entries[-1].data["calls"][0]["id"], args={"command": "touch mine"})
    killed.mend()
    assert "`touch mine`" in killed.entries[-2].data["content"] and killed.entries[-2].data["args"] == {"command": "touch mine"}
    assert result["fate"] == "cut" and result["args"] == {"command": "touch begun; sleep 30"} and "the command that you gave was not run" in result["content"] and "touch begun" in result["content"]


def test_of_a_long_command_only_what_was_changed_is_told():
    long = "\n".join(["cat > a.py <<'EOF'", *(f"line {n}" for n in range(4000)), "EOF"])
    said = change_in_words(long, long.replace("a.py", "b.py").replace("line 3999\n", "line 3999\nmore\n"))
    assert change_in_words("npm i", "pnpm i") == "$ npm i\n→ $ pnpm i" and said.startswith("$ cat > a.py <<'EOF' line 0") and "\n→ - cat > a.py" in said and "+ cat > b.py" in said and len(said) < 4000
    assert change_in_words(long, long.replace("line 7\n", "line seven\n")).endswith("→ - line 7\n+ line seven")


def test_what_a_running_command_prints_can_be_watched_and_the_agent_reads_nothing_of_it(ws, monkeypatch):
    from langchain_core.callbacks import BaseCallbackHandler
    monkeypatch.setattr(proc, "_BRIEF_S", 0.1)
    monkeypatch.setattr(proc, "_WATCH_S", 0.05)
    told = []

    class Screen(BaseCallbackHandler):
        def on_tool_start(self, serialized, input_str, *, run_id=None, **kw):
            told.append(("start", serialized["name"], run_id))

        def on_custom_event(self, name, data, *, run_id=None, **kw):
            told.append((name, data, run_id))

    slow = "echo one; sleep 0.4; echo two; sleep 0.4"
    run = Run(ws, [calls(("run_command", {"command": slow})), calls(("run_command", {"command": slow, "background": True})), calls(("job", {"action": "wait", "id": 1, "seconds": 5})), says("끝")], callbacks=[Screen()])
    run()
    by = {run_id: [data for name, data, of in told if name == "koda:output" and of == run_id] for kind, _, run_id in told if kind == "start"}
    first, started, waited = by.values()
    assert first[0] == "one" and first[-1] == "one\ntwo" and started == [] and waited[-1] == "one\ntwo"           # each belongs to its call
    assert not any("koda:output" in text for i in range(4) for text in run.texts(i))


def test_waiting_for_an_approval_does_not_block_cancelling(ws):
    async def main():
        run = Run(ws, [calls(EDIT), says("끝")], approver=lambda n, a: time.sleep(1.5) or True)
        task = asyncio.create_task(run.go())
        await asyncio.sleep(0.8)
        task.cancel()
        t0 = time.monotonic()
        with pytest.raises(asyncio.CancelledError):
            await task
        return time.monotonic() - t0, run.transcript.entries[-1].data

    took, result = asyncio.run(main())
    assert took < 0.5 and (ws / "a.py").read_text() == "x = 1\n"
    assert result["fate"] == "never" and "The call was not run" in result["content"]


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
    assert results[0].startswith("Error: PermissionError") and "outside the workspace" in results[1]


def test_a_failure_in_the_words_of_a_server_is_one(ws):
    from langchain_mcp_adapters.tools import convert_mcp_tool_to_langchain_tool
    from mcp.types import CallToolResult, TextContent, Tool

    class Session:
        async def call_tool(self, name, args, **kw):
            return CallToolResult(content=[TextContent(type="text", text="Error: 403 Forbidden")], isError=True)

    lookup = convert_mcp_tool_to_langchain_tool(Session(), Tool(name="lookup", inputSchema={"type": "object", "properties": {"query": {"type": "string"}}}))
    run = Run(ws, [calls(("lookup", {"query": "x"})), says("권한이 없어 찾지 못했다")], extra_tools=[lookup])
    run()
    assert run.texts(1)[-1] == "Error: Error: 403 Forbidden" and '- #1 lookup("query": "x") → failure:\n    Error: 403 Forbidden' in run.model.judged[0]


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
        return "Rendered"

    @tool
    async def screen_diff(before: str, after: str) -> str:
        """compare"""
        seen.append("compare")
        return "Equal"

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


def test_nobody_is_asked_about_a_call_with_an_argument_the_tool_does_not_have(ws):
    # Next to "command" it could show the gates and the person another command than the one that runs.
    asked = []
    wrong = calls(("run_command", {"argv": ["ls"], "command": "touch made.txt"}), ("run_command", {"cmd": "sudo -n true"}))
    run = Run(ws, [wrong, says("끝")], approver=lambda n, a: asked.append(a) or True)
    run()
    assert not asked and not (ws / "made.txt").exists() and all("Arguments of run_command: command" in t for t in run.texts(1)[-2:])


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
    assert run.model.options[12].get("tool_choice") == "none" and run.notes(12) == ["limit"] and "are used up (limit: 12)" in run.texts(12)[-1]


def test_repeated_long_output_counts_as_the_same_result(ws):
    # Long output is stored and the model gets a reference. A new number each time would make every result look new.
    from koda.artifacts import ArtifactStore
    (ws / "big.txt").write_text("".join(f"{i:06d}\n" for i in range(9000)))
    run = Run(ws, [lambda m: calls(("run_command", {"command": "cat big.txt"}))], store=ArtifactStore(ws, "t"))
    run()
    assert len(run.log.calls) == 11 and len(list(store_of(ws).rglob("*-run_command.txt"))) == 1


def test_model_that_repeats_one_call_for_ever_is_wound_up_early(ws):
    run = Run(ws, [lambda m: calls(("run_command", {"command": "cat a.py"}))])
    run()
    closing = next(i for i, o in enumerate(run.model.options) if o.get("tool_choice") == "none")
    assert len(run.log.calls) == 11 and closing == 21 and "have only repeated what was seen before" in run.texts(closing)[-1] and len(run.model.requests) < 40


# --- a server that fails ---

def test_dropped_connection_repeats_only_that_call(ws, no_wait):
    run = Run(ws, [calls(EDIT), Dropped("peer closed connection"), says("고쳤다")])
    r = run()
    assert (r["answer"], r["verdict"]) == ("고쳤다", "pass")
    assert len(run.log.calls) == 1 and "lost:cut" in run.phases
    assert run.texts(1) == run.texts(2)


def test_server_that_stays_down_raises(ws, no_wait):
    run = Run(ws, [calls(EDIT), Dropped("down")], retry_s=0.05)
    with pytest.raises(httpx.TransportError):
        run()
    assert "changed files: a.py" in run.log.digest()          # the caller can still record what happened


class APIError(Exception):
    pass


class APIConnectionError(APIError):
    """What the packages of the services raise when they reach nobody."""


def test_work_outlives_minutes_without_a_network(ws, no_wait):
    run = Run(ws, [calls(EDIT), *[APIConnectionError("no route")] * 15, says("고쳤다")])
    r = run()
    assert (r["answer"], r["verdict"]) == ("고쳤다", "pass") and len(run.log.calls) == 1 and run.phases.count("wait:server") == 1


def test_a_wrong_address_is_said_at_the_first_failure_and_ends_the_turn_in_time(ws, no_wait):
    run = Run(ws, [APIConnectionError("no route")], retry_s=0.3)            # room for dozens of tries, but the machine of the CI can stand still for a tenth of a second
    with pytest.raises(APIConnectionError):
        run()
    assert run.phases[:2] == ["lost:unreached", "wait:server"] and len(run.model.requests) > 2


def test_failed_continuation_keeps_the_first_answer(ws, no_wait):
    run = Run(ws, [calls(EDIT), says("고쳤다"), Dropped("down")], verdicts=["fail"], retry_s=0.05)
    r = run()
    assert (r["answer"], r["verdict"]) == ("고쳤다", "fail")


def test_answer_whose_correction_broke_off_is_in_doubt(ws, no_wait):
    slow = ("run_command", {"command": "sleep 1.3; echo '3 failed'; exit 1", "timeout": 1})
    run = Run(ws, [calls(slow), says("곧 끝난다"), Dropped("down")], retry_s=0.05)
    r = run()
    assert (r["answer"], r["verdict"]) == ("곧 끝난다", "unverified") and "the answer before that is shown" in r["verify_detail"]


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
    assert run()["answer"] == "고쳤다" and not cuts(run)
    assert run.agent.loop.context.window == 32768


def test_no_further_work_is_asked_for_when_no_tool_may_run(ws):
    run = Run(ws, [calls(EDIT), calls(("read_file", {"path": "a.py"})), says("여기까지 했다")], verdicts=["fail"], max_calls=1)
    r = run()
    assert (r["answer"], r["verdict"], r["retries"]) == ("여기까지 했다", "fail", 0)


def test_window_that_is_smaller_than_believed_is_found_and_kept(ws, monkeypatch):
    import koda.model_policy as L
    monkeypatch.setattr(L, "_windows", {})
    run = Run(ws, [], window=122_000)
    refused = []
    (ws / "big.txt").write_text("alpha beta gamma\n" * 4000)

    def server(messages):
        if count_tokens(messages) > count_tokens(run.model.requests[0]) + 6700:         # however long the system prompt is, and with room for the words that ask for a memo
            refused.append(1)
            return Refused(f"Error code: 400 - prompt exceeds the context window: {count_tokens(messages)} tokens > 16000 maximum input tokens")
        n = len(run.log.calls)
        return calls(("read_file", {"path": "big.txt", "offset": 1 + n})) if n < 9 else says("다 읽었다")

    run.model.steps = [server]
    assert run()["answer"] == "다 읽었다" and run.agent.loop.context.window < L._windows[""] < 20_000          # half of it, and all of it for the next request
    assert len(refused) <= 3


@pytest.mark.parametrize("files, way_back", [(24, "To see more, call again with offset="), (100, "recall(step=")])
def test_many_files_read_at_once_do_not_end_the_turn(ws, files, way_back):
    for i in range(files):
        (ws / f"f{i}.txt").write_text("".join(f"{i} {n} alpha beta gamma delta\n" for n in range(500)))
    run = Run(ws, [calls(*[("read_file", {"path": f"f{i}.txt"}) for i in range(files)]), says("다 봤다")], window=32_000)
    assert run()["answer"] == "다 봤다"
    shown = [m for m in run.model.requests[-1] if m.type == "tool"]
    assert len(shown) == files and all(way_back in m.content for m in shown) and count_tokens(run.model.requests[-1]) < 24_000


def test_second_chance_after_a_verdict_starts_with_a_clean_count(ws):
    stuck = [calls(EDIT), *[calls(("run_command", {"command": "cat a.py"}))] * 21, says("끝")]
    run = Run(ws, [*stuck, calls(("edit_file", {"path": "a.py", "old": "x = 2", "new": "x = 3"})), says("고쳤다")], verdicts=["fail", "pass"])
    r = run()
    assert (r["answer"], r["verdict"]) == ("고쳤다", "pass") and (ws / "a.py").read_text() == "x = 3\n"


def filled(ws, n):
    """n steps that each read a file, with the size of the prompt as a server would count it."""
    (ws / "f.txt").write_text("데이터 0123456789\n" * 200)
    out = []
    for i in range(n):
        m = calls(("read_file", {"path": "f.txt", "offset": 1 + i}))
        m.usage_metadata = {"input_tokens": 4000 + 3000 * i, "output_tokens": 50, "total_tokens": 4050 + 3000 * i}
        out.append(m)
    return out


def test_a_retry_after_a_cut_does_not_cut_again(ws, no_wait):
    run = Run(ws, [*filled(ws, 9), Dropped("x"), Dropped("x"), Dropped("x"), says("끝")], work=False, window=40_000)
    run()
    after = [run.texts(i) for i in range(9, 13)]
    assert after[0] == after[1] == after[2] == after[3] and "(koda: The beginning of this conversation" in after[0][1]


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
    assert any("데이터 0123456789" in t and "koda: To save room" not in t for t in last)       # the newest result is whole
    assert any("빠진 요구" in t for t in last) and any("고쳐줘" in t for t in last)


def test_cancel_stops_the_command_and_leaves_a_record(ws):
    command = f"sleep 41.{os.getpid()}"         # no other run of the tests has this one
    running = lambda: os.popen(f"pgrep -f '[s]{command[1:]}'").read().strip()

    async def main():
        run = Run(ws, [calls(EDIT), calls(("run_command", {"command": command}), ("run_command", {"command": "touch late"})), says("끝")])
        task = asyncio.create_task(run.go())
        while not running():
            await asyncio.sleep(0.05)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        return run

    run = asyncio.run(main())
    assert not running()
    assert "changed files: a.py" in run.log.digest() and "calls that stopped halfway" in run.log.digest() and command in run.log.digest()
    assert [e.data.get("fate") for e in run.transcript.entries if e.kind == "tool"] == [None, "cut", "never"]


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


def test_reading_alone_is_not_judged_and_costs_no_snapshot(ws):
    run = Run(ws, [calls(("read_file", {"path": "a.py"}), ("run_command", {"command": "ls"})), says("x 는 1 이다")], task="x 값은?", work=False)
    assert run()["verdict"] is None and not (store_of(ws) / "checkpoints").exists()


# --- what the user says meanwhile ---

def test_words_of_the_user_reach_the_agent_at_the_next_step(ws):
    sent = ["b.py 도 만들어줘"]
    inbox = lambda: [sent.pop()] if sent and run.log.calls else []
    run = Run(ws, [calls(EDIT), calls(("write_file", {"path": "b.py", "content": "y"})), says("둘 다 했다")], inbox=inbox)
    run()
    assert run.texts(1)[-1] == "b.py 도 만들어줘"
    assert "What the user has added during the work" in run.model.judged[0] and "- b.py 도 만들어줘" in run.model.judged[0]


def test_words_that_arrive_with_the_answer_wait_for_the_next_turn(ws):
    waiting = []
    run = Run(ws, [calls(EDIT), lambda messages: waiting.append("이름은 c.py 로") or says("끝")], inbox=lambda: [waiting.pop()] if waiting else [])
    assert run()["answer"] == "끝" and waiting == ["이름은 c.py 로"] and len(run.model.requests) == 2
    sent_back = Run(ws, [lambda messages: waiting.append("README 도") or says("끝"), says("둘 다 했다")], verdicts=["fail", "pass"],
                    inbox=lambda: waiting and [waiting.pop()], transcript=run.transcript, log=run.log)
    assert sent_back()["answer"] == "둘 다 했다" and "README 도" in sent_back.texts()[-1]           # the turn goes on anyway


# --- a conversation that outgrows the window ---

def cuts(run) -> list[str]:
    return [e.kind for e in run.transcript.entries if e.kind in ("short", SUMMARY)]


def memos(run) -> list[str]:
    return [e.data["text"] for e in run.transcript.entries if e.kind == "note" and e.data["note"] == "memo"]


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
    run = long_work(ws, 160, window=60_000, text="0123456789\n" * 300)
    assert run()["answer"] == "다 읽었다"
    assert len([c for c in run.log.calls if c[0] == "read_file"]) == 160            # nothing was done twice
    assert SUMMARY in cuts(run) and len(cuts(run)) <= 16                            # and one cut lasts for many steps
    first = run.model.requests[-1][1].text
    assert first.startswith("(koda: The beginning of this conversation") and first.count("(koda: The beginning of this conversation") == 1
    assert "User: 파일을 모두 읽어줘. 이름은 snake_case 로" in first and "it is not finished yet" in first and "reads, searches and the like" in first
    assert len(memos(run)) == len(cuts(run)) and max(text.count("메모") for text in run.texts()) == 1


def test_agent_writes_down_what_it_needs_before_a_cut(ws):
    # What a file says is often only thought about. After a cut the thought is gone, and the same files were read again and again.
    for i in range(60):
        (ws / f"n{i}.txt").write_text("회의 이야기\n" * 500 + f"담당은 사람{i} 이다")

    def model(messages):
        if "the memo that you write now" in messages[-1].text:
            assert run.model.options[-1]["tool_choice"] == "none" and not cuts(run)[len(memos(run)):]      # it still sees everything
            return says(f"n0: 사람0 ... 여기까지 {len(memos(run))}")
        done = len(run.log.calls)
        return calls(("read_file", {"path": f"n{done}.txt"})) if done < 60 else says("다 읽었다")

    run = Run(ws, [model], task="담당을 모아줘", work=False, window=40_000, memo=None)
    assert run()["answer"] == "다 읽었다" and 2 < len(memos(run)) == len(cuts(run))
    last = "".join(run.texts())
    # The newest memo takes the place of the others, and nobody sees the question again.
    assert f"여기까지 {len(memos(run)) - 1}" in last and "여기까지 0" not in last and "the memo that you write now" not in last
    assert "사람0" not in "".join(run.tokens) and "wait:memo" in run.phases             # a memo for itself is no part of the answer
    assert "n0: 사람0 ... 여기까지 0" in make_recall_tool(run.transcript)[0].invoke({"query": "여기까지 0"})


def test_many_files_at_once_push_out_nothing_that_came_before(ws):
    # Twenty-four notes read in one step were more than the window. The one thing nobody could read twice went for a summary to make room, all the notes
    # lost their middles, the agent no longer trusted what it had written down, and gave up.
    (ws / "once.sh").write_text("cat code.txt; rm code.txt\n")
    (ws / "code.txt").write_text("".join(f"{i}번 항목은 값{i}\n" for i in range(80)))
    for i in range(16):
        (ws / f"n{i}.md").write_text(f"{i}번 회의 이야기\n" * 360)
    run = Run(ws, [calls(("run_command", {"command": "sh once.sh"})), calls(*(("read_file", {"path": f"n{i}.md"}) for i in range(16))), says("다 읽었다")], work=False, window=60_000)
    assert run()["answer"] == "다 읽었다" and not memos(run) and SUMMARY not in cuts(run) and "note:cut" in run.phases
    said = [m.text for m in run.model.requests[-1] if m.type == "tool"]
    assert "79번 항목은 값79" in said[0] and "40번 항목은 값40" in said[0]
    whole = [i for i in range(16) if "Full text: recall" not in said[i + 1]]
    assert whole == list(range(len(whole))) and 4 < len(whole) < 16 and "15번 회의" in said[16]
    assert f"only both ends are given of {16 - len(whole)} of them" in run.model.requests[-1][-1].text         # or it takes them for read
    known = run.agent.session.seen.current
    assert known(ws / "n0.md") and known(ws / "n15.md") is None         # nor may it write over what it has not seen


def test_the_question_for_a_memo_leaves_room_for_itself(ws):
    # A server that adds the reply it is asked for to the prompt refused every question with many names in it, and the window was emptied without a memo.
    for i in range(90):
        (ws / f"{i:03}-a-weekly-meeting-of-the-whole-team.md").write_text("a line of the minutes\n" * 200)

    def server(messages):
        size, most = run.agent.loop.context.fixed + count_tokens(messages[1:]), run.model.options[-1].get("max_completion_tokens") or 32_000
        if size + most > 48_000:
            return Refused("This model's maximum context length is 48000 tokens")
        if "the memo that you write now" in messages[-1].text:
            return says("메모")
        done = len(run.log.calls)
        return calls(*(("read_file", {"path": f"{i:03}-a-weekly-meeting-of-the-whole-team.md"}) for i in range(done, done + 5))) if done < 90 else says("다 읽었다")

    run = Run(ws, [server], work=False, window=48_000, memo=None)
    assert run()["answer"] == "다 읽었다" and len(memos(run)) == run.phases.count("wait:memo") > 1


def test_an_agent_is_not_told_that_it_reads_again_what_it_has_never_seen(ws):
    for i in range(16):
        (ws / f"n{i}.md").write_text(f"{i}번 회의 이야기\n" * 400)
    looks = [calls(*(("read_file", {"path": f"n{i}.md"}) for i in some)) for some in (range(16), range(12, 16), range(12, 16), range(12))]
    run = Run(ws, [*looks, says("다 읽었다")], work=False, window=60_000)
    assert run()["answer"] == "다 읽었다" and len(memos(run)) > 1
    told = [re.findall(r"n\d+\.md", m.split("you have read ")[1].split(" again, which you had read before")[0]) if "you have read " in m else [] for m in memos(run)]
    assert told[0] == [] and any(told) and all(int(name[1:-3]) >= 12 for names in told[:2] for name in names)


def test_the_note_on_what_was_not_seen_breaks_no_answer_in_two(ws):
    for i in range(16):
        (ws / f"n{i}.md").write_text(f"{i}번 회의 이야기\n" * 400)
    steps = [calls(*(("read_file", {"path": f"n{i}.md"}) for i in range(16))), says("1장. " + words(6000), finish="length"), says("2장. 끝.")]
    run = Run(ws, steps, work=False, window=60_000)
    answer = run()["answer"]
    assert answer.startswith("1장. ") and answer.endswith("2장. 끝.") and run.phases.count("note:cut") > 1
    assert sum(e.kind == "note" and e.data["note"] == "portions" for e in run.transcript.entries) == 1         # the second time the agent had seen them


def test_the_question_for_a_memo_names_the_files_that_go(ws):
    # Asked for "what is still needed", Haiku kept 37 of 240 findings about notes it had just read whole, and read them all again. By name it was 159.
    for i in range(0, 60, 2):
        (ws / f"n{i}.md").write_text("회의 이야기\n" * 400)
    asked = []

    def model(messages):
        if "the memo that you write now" in messages[-1].text:
            asked.append((len(run.log.calls), messages[-1].text.split("Files that go out of sight this time: ")[1].split(". Leave none")[0].split(", ")))
            return says("메모")
        done = len(run.log.calls)
        return calls(("read_file", {"path": f"n{done}.md"}), ("run_command", {"command": f"echo {done}"})) if done < 60 else says("다 읽었다")

    run = Run(ws, [model], work=False, window=24_000, memo=None)
    run()
    gone, named = run.transcript.limits, {name for _, files in asked for name in files}
    read = {e.n: run.transcript.call_of(e)["args"]["path"] for e in run.transcript.entries if e.kind == "tool" and e.data["name"] == "read_file"}
    assert len(asked) > 1 and {path for n, path in read.items() if n in gone or n < run.transcript.start} <= named           # none went without its name
    assert all(f"n{done - 2}.md" not in files for done, files in asked) and not set(asked[0][1][:5]) & set(asked[1][1])         # the newest stays, and what has gone is not named again


def test_a_file_that_was_looked_up_again_goes_under_its_name():
    t = Transcript()
    t.user("읽어줘")
    looks = [("read_file", {"path": "a.md"}), ("recall", {"step": "2"}), ("recall", {"query": "회의"}), ("read_file", {"path": "b.md"}), ("recall", {"step": 4}), ("recall", {"step": 99}), ("recall", {"step": 14}),
             ("read_file", {"path": "none.md"})]
    for name, args in looks:
        t.ai(AIMessage("", tool_calls=[{"name": name, "args": args, "id": "call-0"}]))         # some servers number the calls of every reply from 0
        t.tool(ToolMessage("회의", tool_call_id="call-0", name=name, status="error" if "none" in str(args) or 99 in args.values() else "success"))
    half = SimpleNamespace(transcript=t)
    half._file = lambda result: loop.Loop._file(half, result)
    leaving = lambda first: loop.Loop._leaving(half, first)
    assert [half._file(t.entries[n]) for n in range(2, 17, 2)] == ["a.md", "a.md", "", "b.md", "a.md", "", "", ""]
    assert "out of sight this time: a.md, b.md." in leaving(99) and "out of sight this time: a.md." in leaving(8)
    t.add("short", limits={2: 100, 4: 100})
    assert "out of sight this time: b.md, a.md." in leaving(99) and not leaving(8)


@pytest.mark.parametrize("edits, goes_round", [(False, True), (True, False)])
def test_an_agent_that_reads_the_same_again_and_again_hears_of_it(ws, edits, goes_round):
    # A job that needs more than the window holds: whatever was read goes with the next cut, and is read again for as long as there are calls.
    for i in range(30):
        (ws / f"f{i}.txt").write_text((f"{i} " * 40 + "\n") * 100)
    looks = [calls(*(("read_file", {"path": f"f{i}.txt"}) for i in range(n, n + 3))) for n in range(0, 30, 3)] * 4
    writes = lambda i: [calls(("write_file", {"path": f"out{i}.txt", "content": "x"}))] if edits else []
    run = Run(ws, [step for i, look in enumerate(looks) for step in (look, *writes(i))] + [says("다 봤다")], work=False, window=24_000)
    run()
    told = [m for m in memos(run) if "the beginning has been cleared" in m]
    assert len(memos(run)) > 1 and bool(told) is goes_round
    if goes_round:
        assert " times in this request" in told[0] and ".txt, f" in told[0] and "delegate" in told[0]


def test_replies_that_the_window_cuts_get_more_room_after_the_second(ws):
    # Below the limit no room was made, so every try had a little less of it, and the turn ended with nothing. After the first the agent still has what it has read.
    for i in range(26):
        (ws / f"f{i}.txt").write_text(f"{i} abcdefgh ijkl mnop qrst\n" * 400)
    page = ("write_file", {"path": "page.html", "content": "<p>x</p>" * 1000})
    reads = [calls(*(("read_file", {"path": f"f{i}.txt"}) for i in some)) for some in (range(13), range(13, 26))]
    run = Run(ws, [*reads, calls(page, finish="length"), calls(page, finish="length"), calls(page), says("썼다")], window=40_000, primary="local")
    run()
    first, second, third = (o["max_completion_tokens"] for o in run.model.options[2:5])
    assert 8_000 < second < first < 12_000 and third > 1.5 * first and (ws / "page.html").exists() and len(run.model.requests) == 6
    assert ["its beginning was shortened" in "\n".join(run.texts(n)) for n in (3, 4)] == [False, True]


@pytest.mark.parametrize("files, written", [(26, 2_000), (10, 25_000)])
def test_room_is_not_made_for_a_reply_that_had_enough_of_it(ws, files, written):
    # A server with a smaller limit of its own, or a window that is nearly empty: to forget the files would win nothing.
    for i in range(files):
        (ws / f"f{i}.txt").write_text(f"{i} abcdefgh ijkl mnop qrst\n" * 400)
    page = calls(("write_file", {"path": "page.html", "content": "<p>x</p>" * 1000}), finish="length")
    page.usage_metadata = {"input_tokens": 900 * files + 4300, "output_tokens": written, "total_tokens": 900 * files + 4300 + written}
    run = Run(ws, [*(calls(*(("read_file", {"path": f"f{i}.txt"}) for i in range(n, files, 2))) for n in (0, 1)), page, says("나누어 쓰겠다")], window=40_000, primary="local")
    run()
    assert not cuts(run) and not memos(run)


def test_room_is_not_made_for_a_thought_that_finds_no_end(ws):
    for i in range(26):
        (ws / f"f{i}.txt").write_text(f"{i} abcdefgh ijkl mnop qrst\n" * 400)
    reads = [calls(*(("read_file", {"path": f"f{i}.txt"}) for i in some)) for some in (range(13), range(13, 26))]
    run = Run(ws, [*reads, says("", finish="length", reasoning_content="and then " * 9000), says("다 읽었다")], work=False, window=40_000, primary="local")
    assert run()["answer"] == "다 읽었다" and not cuts(run) and not memos(run)


def test_an_agent_that_reads_again_what_went_out_of_sight_does_not_go_round(ws):
    for i in range(26):
        (ws / f"f{i}.txt").write_text(f"{i} abcdefgh ijkl mnop qrst\n" * 400)

    def model(messages):
        seen = "\n".join(m.text for m in messages)
        missing = [i for i in range(26) if f" 60| {i} abcdefgh" not in seen]
        return calls(*(("read_file", {"path": f"f{i}.txt"}) for i in missing[:13])) if missing else calls(("write_file", {"path": "page.html", "content": "<p>x</p>" * 1000}), finish="length")

    run = Run(ws, [model], window=40_000, primary="local", max_calls=150)
    run()
    assert len(run.model.requests) < 15 and len(run.log.calls) < 100


def test_the_thought_before_a_memo_does_not_take_its_room(ws):
    # The limit of a reply holds for its thoughts too: with the few tokens of a memo a model that thinks would write none.
    limits = []

    def model(messages):
        if "the memo that you write now" in messages[-1].text:
            limits.append(run.model.options[-1].get("max_completion_tokens"))
            return says("값 " * 9000 + "꼬리")
        done = len(run.log.calls)
        return calls(("read_file", {"path": f"f{done}.txt"})) if done < 60 else says("다 읽었다")

    for i in range(60):
        (ws / f"f{i}.txt").write_text(("abcdefgh " * 60 + "\n") * 10)
    run = Run(ws, [model], work=False, window=40_000, memo=None)
    assert run()["answer"] == "다 읽었다"
    room = run.agent.loop.context.memo_room
    assert limits and min(limits) > 2 * room and all(text_tokens(memo) <= room + text_tokens(note_text("memo", memo="")) and "꼬리" not in memo for memo in memos(run))


def test_cut_comes_also_when_nothing_could_be_written_down(ws):
    def model(messages):
        if "the memo that you write now" in messages[-1].text:
            return ValueError("no such tool_choice")
        done = len(run.log.calls)
        return calls(("read_file", {"path": f"f{done}.txt"})) if done < 60 else says("다 읽었다")

    for i in range(60):
        (ws / f"f{i}.txt").write_text(("abcdefgh " * 60 + "\n") * 10)
    run = Run(ws, [model], work=False, window=40_000, memo=None)
    assert run()["answer"] == "다 읽었다" and cuts(run) and not memos(run)
    assert "reads, searches and the like" in run.model.requests[-1][1].text            # what koda has seen is there all the same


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


def test_what_a_summary_left_out_is_found_again(ws):
    run = long_work(ws, 60)
    real = run.model.steps[0]

    def then_look(messages):
        reply = real(messages)
        looked = [m.text for m in messages if m.type == "tool" and m.name == "recall"]
        if reply.text == "다 읽었다" and len(looked) < 2:
            return calls(("recall", {"step": int(looked[0].split("]")[0][1:])} if looked else {"query": "끝 23"}))
        return reply

    run.model.steps = [then_look]
    run()
    found, whole = [m.text for m in run.model.requests[-1] if m.type == "tool"][-2:]
    assert "read_file result" in found.splitlines()[0] and whole.endswith("끝 23") and "파일 23" in whole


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


@pytest.mark.parametrize("window", [24_000, 32_768, 48_000])
def test_one_request_of_very_many_steps(ws, window):
    """What the agent writes itself must not push out what it has just asked for, and the whole must not be read anew at every step."""
    whole = []

    def server(messages):
        refused, reply = counted(run, messages, window)
        last = messages[-1].text
        if refused:
            return refused
        if "the memo that you write now" in last:
            return reply(says(words(800, len(memos(run)))))
        if messages[-1].type == "tool":
            whole.append("[" in last[:40] and last.rstrip().endswith("끝") and "koda: To save room" not in last)
        done = sum(e.kind == "tool" for e in run.transcript.entries)
        (ws / "f.txt").write_text(words(500, done) + "끝\n")
        return reply(calls(("run_command", {"command": f"cat f.txt # {done}"}), text=words(30, done)) if done < 110 else says("다 했다"))

    run = Run(ws, [server], work=False, window=window, memo=None, task="규칙: 탭 대신 빈칸. 다 옮겨줘")
    assert run()["answer"] == "다 했다" and all(whole) and len(whole) > 60 and "탭 대신 빈칸" in run.texts()[1]
    assert 2 < len(cuts(run)) == len(memos(run)) < 12


def test_a_memo_that_has_to_be_asked_for_again_takes_nothing_off_the_screen(ws, monkeypatch):
    monkeypatch.setattr(loop, "_WAITS_S", (0,))
    broken = [httpx.RemoteProtocolError("dropped")]

    def server(messages):
        refused, reply = counted(run, messages, 32_768)
        if run.model.options[-1].get("tool_choice") == "none":
            return broken.pop() if broken else reply(says("메모"))
        done = sum(e.kind == "tool" for e in run.transcript.entries)
        (ws / "f.txt").write_text(words(1200, done))
        return refused or reply(calls(("run_command", {"command": f"cat f.txt # {done}"})) if done < 25 else says("다 했다"))

    run = Run(ws, [server], work=False, window=32_768, memo=None)
    assert run()["answer"] == "다 했다" and not broken and not [p for p in run.phases if p.startswith(("lost:", "sent_back:"))]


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
    assert answer.startswith("1장.") and answer.endswith("2장. 끝.") and memos(run)


def test_silence_after_a_result_does_not_bring_back_the_answer_that_was_refused(ws):
    slow = ("run_command", {"command": "sleep 1.3; echo '3 failed'; exit 1", "timeout": 1})
    run = Run(ws, [calls(slow), says("문제 없을 것이다"), says(""), says("3개가 실패했다")])
    assert run()["answer"] == "3개가 실패했다" and [p for p in run.phases if p.startswith(("lost:", "sent_back:"))] == ["sent_back:job", "sent_back:empty"]
    silent = Run(ws, [calls(slow), says("문제 없을 것이다"), says("")])
    assert silent()["answer"] == "문제 없을 것이다"          # asked and still nothing: better than none


# --- commands that take longer than their call ---

def test_an_answer_that_comes_before_the_result_of_a_command_is_sent_back_with_what_runs(ws):
    slow = ("run_command", {"command": "echo started; sleep 1.8; echo 'passed: 3' > r.txt; cat r.txt; exit 4", "timeout": 1})
    run = Run(ws, [calls(EDIT, slow), says("테스트를 돌려 두었다"), calls(("job", {"action": "wait"})), says("4 로 끝났다")])
    r = run()
    assert r["answer"] == "4 로 끝났다" and run.notes(2) == ["job"] and "job 1 · running" in run.texts(2)[-1] and "Output so far:\nstarted" in run.texts(2)[-1]
    assert "exit_code=4" in run.texts(3)[-1] and "A r.txt" in run.model.judged[0]          # what it wrote after its call is still the work of this turn


_LISTENS = "import socket, time; s = socket.create_server(('127.0.0.1', 0)); print('Server running on port', s.getsockname()[1]); time.sleep(35.51)"
SERVER = ("run_command", {"command": f'python3 -c "{_LISTENS}"', "background": True})


@pytest.fixture
def quick():
    jobs = proc.Jobs()
    yield jobs
    for j in jobs.running():
        os.killpg(j.command.pid, 9)


def test_a_server_holds_up_no_answer(ws, quick):
    run = Run(ws, [calls(SERVER), says("서버가 돈다")], jobs=quick)
    assert run()["answer"] == "서버가 돈다" and run.notes() == [] and len(quick.running()) == 1


def test_what_the_agent_leaves_running_is_named_once(ws, quick):
    run = Run(ws, [calls(("run_command", {"command": "sleep 35.52", "timeout": 1})), says("돌고 있다"), says("그대로 둡니다")], jobs=quick)
    assert run()["answer"] == "그대로 둡니다" and run.notes() == ["job"] and "job 1 · running" in run.texts()[-1]
    later = Run(ws, [says("4")], work=False, transcript=run.transcript, jobs=quick)
    assert later()["answer"] == "4" and len(later.model.requests) == 1 and len(quick.running()) == 1


def test_what_has_ended_since_is_told_in_the_next_turn(ws, quick):
    first = Run(ws, [calls(("run_command", {"command": "sleep 1; echo port taken; exit 3", "background": True})), says("띄웠다")], work=False, jobs=quick)
    first()
    time.sleep(1.2)
    later = Run(ws, [says("서버가 죽었다")], work=False, transcript=first.transcript, jobs=quick)
    later()
    said = later.texts()[-1]
    assert "exit_code=3" in said and said.index("port taken") < said.index("The user's words are below this") < said.index("고쳐줘") and not quick.all()
    again = Run(ws, [says("4")], work=False, transcript=first.transcript, jobs=quick)
    again()
    assert "have ended meanwhile" not in again.texts()[-1]        # once is enough
    t = first.transcript                                    # the job is forgotten, so its result must outlive the next cut
    assert "exit_code=3" in compose(t, len(t.entries), len(t.entries), {}, "", 5000) and "port taken" in make_recall_tool(t)[0].invoke({"query": "exit_code=3"})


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

    monkeypatch.setattr("koda.agent.run.verify", judge)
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


def test_what_an_answer_has_left_running_goes_on_also_when_the_agent_had_to_work_on(ws, quick):
    slow, then = ("run_command", {"command": "sleep 35.55", "timeout": 1}), calls(("run_command", {"command": "sleep 5", "timeout": 9}))
    steps = [calls(EDIT, slow), says("돌려 두었다"), says("작업 1 은 계속 돌고 있다"), then]
    run = Run(ws, steps, jobs=quick, verdicts=["fail"])

    async def stopped():
        turn = asyncio.ensure_future(run.go())
        while len(run.model.requests) < len(steps):
            await asyncio.sleep(0.05)
        await asyncio.sleep(0.3)
        turn.cancel()
        with pytest.raises(asyncio.CancelledError):
            await turn

    asyncio.run(stopped())
    assert ["35.55" in j.text for j in quick.running()] == [True]


def test_the_result_of_a_job_is_on_record_as_that_of_its_command(ws):
    slow = ("run_command", {"command": "sleep 1.3\npython3 -m py_compile a.py nothing.py", "timeout": 1})
    run = Run(ws, [calls(EDIT, slow), calls(("job", {"action": "wait"})), says("실패했다")])
    run()
    assert "py_compile a.py nothing.py) → exit code 1:\n    exit_code=1\n" in run.model.judged[0]


def test_server_that_died_at_once_is_noticed(ws, quick):
    dead = ("run_command", {"command": "echo 'address already in use'; exit 1", "background": True})
    run = Run(ws, [calls(dead), lambda messages: time.sleep(0.3) or says("서버를 띄웠다"), says("포트가 이미 쓰이고 있다")], jobs=quick)
    r = run()
    assert r["answer"] == "포트가 이미 쓰이고 있다" and "address already in use" in run.texts()[-1]
    assert "exit_code=1" in run.model.judged[0]


# --- files the agent has not seen ---

def test_file_is_not_overwritten_unseen(ws):
    (ws / "CHANGES.txt").write_text("사용자가 쓴 줄\n")
    write = ("write_file", {"path": "CHANGES.txt", "content": "새 줄\n"})
    run = Run(ws, [calls(write), calls(("read_file", {"path": "CHANGES.txt"})), calls(write), says("썼다")])
    run()
    results = [m.text for m in run.model.requests[-1] if m.type == "tool"]
    assert "there is no record that you have seen" in results[0] and results[2].startswith("Overwritten") and (ws / "CHANGES.txt").read_text() == "새 줄\n"


@pytest.mark.parametrize("look", [[("read_file", {"path": "b.py"})], [("read_file", {"path": f"{name}.py"}) for name in "bcdefghi"]])
def test_a_file_that_was_cut_for_its_length_is_not_overwritten(ws, look):
    # 300 lines are fewer than a page may have, but more characters than there is room for
    for name in "bcdefghi":
        (ws / f"{name}.py").write_text("".join(f"value_{i:03d} = '{'x' * (25 if len(look) > 1 else 60)}'\n" for i in range(300)))
    write = ("write_file", {"path": "b.py", "content": "new\n"})
    rest = [calls(("read_file", {"path": "b.py", "offset": n})) for n in (40, 130, 200)]
    run = Run(ws, [calls(*look), calls(write), *rest, calls(write), says("썼다")], work=False)
    run()
    results = [m.text for m in run.model.requests[-1] if m.type == "tool"]
    first, last = results[len(look)], results[-1]
    assert re.search(r"\(lines 1-\d+ of 300 shown", results[0])
    assert "there is no record that you have seen all of it" in first and last.startswith("Overwritten")


def test_what_somebody_has_changed_since_is_read_again_before_it_is_overwritten(ws):
    def user_edits(messages):
        (ws / "b.py").write_text("2, 사용자의 줄")
        return calls(("write_file", {"path": "b.py", "content": "3"}))

    seen = Seen()
    first = Run(ws, [calls(("write_file", {"path": "b.py", "content": "1"})), calls(("write_file", {"path": "b.py", "content": "2"})), user_edits, says("끝")], seen=seen)
    first()
    results = [m.text for m in first.model.requests[-1] if m.type == "tool"]
    assert results[1].startswith("Overwritten") and "has changed since you last saw it" in results[2] and (ws / "b.py").read_text() == "2, 사용자의 줄"
    later = Run(ws, [calls(("write_file", {"path": "b.py", "content": "4"})), says("끝")], transcript=first.transcript, seen=seen)         # known in the next turn too
    later()
    assert "has changed since you last saw it" in [m.text for m in later.model.requests[-1] if m.type == "tool"][-1]


def test_answer_in_chinese_is_written_again(ws):
    run = Run(ws, [calls(EDIT), says("已经修改了 a.py，所有测试都通过。"), says("a.py 를 고쳤다")])
    r = run()
    assert r["answer"] == "a.py 를 고쳤다" and run.notes() == ["language"] and len(run.model.judged) == 1
    asked_for = Run(ws, [calls(EDIT), says("已经修改了 a.py，所有测试都通过。")], task="把 a.py 改成 2")
    assert asked_for()["answer"].startswith("已经")


# --- claims, and what was asked before ---



OLD_TEST = "from a import x\n\n\ndef test_x():\n    assert x == 1\n"
FIT = ("edit_file", {"path": "tests/test_a.py", "old": "x == 1", "new": "x == 2"})
BY_COMMAND = ("run_command", {"command": "python3 -c \"import pathlib; p = pathlib.Path('tests/test_a.py'); p.write_text(p.read_text().replace('x == 1', 'x == 2'))\""})


def test_what_the_user_takes_back_during_the_work_is_not_missing(ws):
    # "fix them all", then "leave b.py alone". The judge called it a failure that b.py was left alone, and the agent changed it after all.
    said = ["b.py 는 다른 사람이 고치고 있으니 건드리지 마"]
    run = Run(ws, [calls(EDIT), says("a.py 를 고쳤고 b.py 는 말씀대로 두었습니다.")], task="둘 다 고쳐줘", inbox=lambda: [said.pop()] if said else [])
    run()
    asked = run.model.judged[0]
    assert asked.index("둘 다 고쳐줘") < asked.index("[What the user has added during the work") < asked.index("- b.py 는 다른 사람이") and "is no longer part of the request" in asked
    failed = Run(ws, [calls(("edit_file", {"path": "a.py", "old": "x = 2", "new": "x = 3"})), says("고쳤습니다."), says("그대로 두었습니다.")], verdicts=["fail", "pass"])
    failed()
    assert "come before this opinion" in failed.texts(2)[-1] and "agree with the user's words" in failed.texts(2)[-1]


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
        run = Run(ws, [calls(READ), says(honest), after], task="b.py 를 만들어줘", verdicts=["unverified"], retry_s=0.05)
        run.model.blocked = True
        assert run()["answer"] == honest and run.result["verdict"] == "unverified"
        assert len(run.model.requests) == 2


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
    seen = run.model.judged[0].split("[Current request]")[0]
    assert "Request 1: 규칙: 끝날 때마다 CHANGES.txt 에 적어. 일 1" in seen and seen.count(" 설명") == 2000         # word for word: half a request reads like another one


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
    return run.model.judged[0].split("[Current request]")[0]


def test_verifier_reads_the_earlier_requests_the_newest_first(ws):
    asked, t = ["규칙이야. 탭 대신 빈칸", *(f"{i}번째로 만들 것은 이렇다." + " 버튼을 누르면 목록이 바뀐다." * 20 for i in range(2, 30))], Transcript()
    for text in asked:
        t.user(text)
        t.ai(says("했다"))
        t.end()
    run = Run(ws, [calls(EDIT), says("만들었습니다")], transcript=t, task="다음 화면도")
    run()
    seen = run.model.judged[0].split("[Current request]")[0]
    assert all(text in seen for text in asked) and seen.index("Request 1: 규칙이야") < seen.index("Request 29: ")
    short = run.agent._earlier(2000)            # where there is less room, the older the shorter
    assert asked[-1] in short and asked[-6] not in short and "…(characters left out: " in short and len(short) < 2100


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
        t.note("stopped", "(koda: The request above stopped before it was finished.)")
        t.end()
    run = Run(ws, [calls(EDIT), says("끝냈다")], transcript=t, task="계속해줘")
    run()
    seen = run.model.judged[0].split("[Current request]")[0]
    assert seen.count("REQ-00") == 2 == seen.count("REQ-40") == seen.count("REQ-79") and "탭 대신 빈칸" in seen and len(seen) < 41_000


def test_a_request_that_was_taken_back_is_marked(ws):
    t = Transcript()
    for text in ("head() 를 고쳐 줘", "앞으로 날짜는 1월 2일처럼 써"):
        t.user(text)
        t.ai(says("했다"))
        t.end()
    run = Run(ws, [calls(EDIT), says("고쳤다")], transcript=t, task="출고일을 보여줘", turns=lambda: [{"request": 0}, {"request": 3, "undone": True}])
    run()
    assert "Request 2 (undone): 앞으로 날짜는" in run.model.judged[0] and "Request 1: head()" in run.model.judged[0]


def test_verifier_knows_the_rules_that_hold_for_every_request(ws):
    (ws / "AGENTS.md").write_text("탭 대신 빈칸")
    Memory(ws).remember("고친 것은 docs/history.md 에 적는다")
    run = Run(ws, [calls(EDIT), says("고쳤다")])
    run()
    rules, noted = run.model.judged[0].split("[Project rules")[1].split("[Memory")
    assert "탭 대신 빈칸" in rules and "docs/history.md 에 적는다" in noted


def test_verifier_sees_what_was_remembered_in_this_turn_and_that_nothing_was(ws):
    """Whether a rule for later has been kept is for the judge to say, so the memory stands before it as it is now."""
    rule = "오류 문구는 언제나 영어로 쓴다"
    kept, forgot = Run(ws, [calls(EDIT, ("remember", {"text": rule})), says("고쳤다")], own_tools=make_memory_tool(Memory(ws))), Run(ws, [calls(EDIT), says("고쳤다")])
    forgot()
    assert "[Memory" in (seen := forgot.model.judged[0]) and seen.split("[Memory")[1].strip().endswith("(none)")
    kept()
    assert rule in kept.model.judged[0].split("[Memory")[1]


def test_who_does_not_want_a_judge_has_none(ws):
    run = Run(ws, [calls(EDIT), says("고쳤다")], koda_verify=False)
    assert run()["verdict"] is None and not run.model.judged and "verify" not in run.phases
    assert Run(ws, [says("고쳤다")], koda_verify=False)()["verdict"] == "fail"         # that nothing has happened needs no judge


def test_verifier_knows_the_request_that_was_broken_off(ws):
    t = Transcript()
    spec = "요구 사항\n" + "\n".join(f"REQ-{i:02d}: 모듈 {i} 를 옮긴다" for i in range(80))
    for text in (spec, "계속해줘"):
        t.user(text)
        t.note("stopped", "(koda: The request above stopped before it was finished. Done until then: changed files: m1.py)")
        t.end()
    run = Run(ws, [calls(EDIT), says("끝냈다")], transcript=t, task="계속해줘")
    run()
    judged = run.model.judged[0]
    assert "REQ-00" in judged and "REQ-79" in judged and "Request 1 (stopped)" in judged and "changed files: m1.py" in judged


def test_names_no_server_takes_back(ws):
    run = Run(ws, [calls(("functions.read_file", {"path": "a.py"}), ("multi_tool_use.parallel", {}), ("", {})), says("읽었다")], work=False)
    run()
    sent = [c["name"] for m in run.model.requests[1] for c in getattr(m, "tool_calls", [])]
    results = [m.text for m in run.model.requests[1] if m.type == "tool"]
    assert sent == ["functions_read_file", "multi_tool_use_parallel", "unknown"] and all("There is no tool" in r and "read_file" in r for r in results)


@pytest.mark.parametrize("piece", ["/pm", "한 번 더 확인합니다. ", "\n\nHmm, wait. " + "The screenshot might only capture the rocket in flight, and that is fine. " * 3 + "Let's render it."])
def test_a_reply_that_goes_in_circles_is_broken_off(ws, piece):
    run = Run(ws, [calls(READ), says("값은 이렇다." + piece * (9000 // len(piece))), says("찾았다")], work=False)
    assert run()["answer"] == "찾았다" and run.phases.count("lost:endless") == 1
    assert "repeated the same text without end, so it was broken off" in run.texts()[-1] and not any(piece * 9 in t for t in run.texts())


@pytest.mark.parametrize("ending", ["stop", "length"])
def test_what_goes_round_at_every_try_is_what_the_user_wants(ws, ending):
    text = "사랑해 " * 4000
    run = Run(ws, [says(text, finish=ending)] * 4, work=False, task="사랑해를 4000번 써줘")
    assert run()["answer"] == text and run.phases.count("lost:endless") == 3 and len(run.model.requests) == 4


def test_a_call_that_writes_one_thing_over_and_over_is_broken_off():
    from langchain_core.messages import AIMessageChunk
    from koda.agent.replies import receive, sort_out
    sent = []

    async def stream(text):
        yield AIMessageChunk("고치겠습니다.")
        yield AIMessageChunk("", tool_call_chunks=[{"name": "edit_file", "args": '{"path": "a.py", "new": "return a + b\\n', "id": "c1", "index": 0}])
        for i in range(0, len(text), 20):
            sent.append(text[i:i + 20])
            yield AIMessageChunk("", tool_call_chunks=[{"name": None, "args": sent[-1], "id": None, "index": 0}])
        yield AIMessageChunk("", tool_call_chunks=[{"name": None, "args": '"}', "id": None, "index": 0}], response_metadata={"finish_reason": "tool_calls"})

    def reply(text, **how):
        sent.clear()
        return sort_out(asyncio.run(receive(stream(text), lambda t: None, lambda p: None, **how)))

    for text in ("# end\\n" * 20_000, "\\u00e9" * 20_000):
        got = reply(text)
        assert got.bad and got.keep is None and not got.calls and "no file has changed" in got.note and len("".join(sent)) < 6000
    row = "[0, 0, 0, 0, 0, 0, 0, 0],\\n"            # a map in a game
    for text, how in ((row * 120, {}), ("".join(f"[{i}, 0, 0, 0],\\n" for i in range(3000)), {}), (row * 350, {"watch": False})):
        assert [c["name"] for c in reply(text, **how).calls] == ["edit_file"]


def test_an_answer_goes_on_where_it_was_cut_although_its_next_part_went_in_circles(ws):
    run = Run(ws, [says("1장. 처음은 이렇", finish="length"), says("그리고 " * 1200), says("습니다. 2장. 끝.")], work=False)
    assert run()["answer"] == "1장. 처음은 이렇습니다. 2장. 끝." and "from where it broke off" in run.texts()[-1]


def test_what_the_user_wants_over_and_over_is_written(ws):
    wanted = Run(ws, [says("0" * 1000), says("0" * 1000)], work=False, task="0 을 1000개 써줘")
    assert wanted()["answer"] == "0" * 1000
    for text in (f"```\n{'0 0 0 1 ' * 400}\n```\n끝.", "| 이름 | 값 |\n|" + "-" * 300 + "|" + "-" * 200 + "|\n| a | 1 |", "\n".join(f"{i}. 항목" for i in range(400))):
        once = Run(ws, [says(text)], work=False)
        assert once()["answer"] == text and "lost:endless" not in once.phases


def test_a_refusal_is_an_answer(ws):
    run = Run(ws, [says([{"type": "refusal", "refusal": "도와드릴 수 없습니다."}])], work=False)
    assert run()["answer"] == "도와드릴 수 없습니다." and len(run.model.requests) == 1
    assert run.transcript.last("ai").data["content"] == "도와드릴 수 없습니다."         # its block has no id, and OpenAI wants one back


def test_the_screen_is_told_of_a_picture_and_the_log_keeps_its_place(ws):
    from langchain_core.tools import tool
    from koda.artifacts import Drawn

    @tool(response_format="content_and_artifact")
    async def draw() -> tuple:
        """Draws."""
        return "Drawn", Drawn(PNG, "home")

    run = Run(ws, [calls(("draw", {})), says("끝")], extra_tools=[draw])
    run.agent.loop.calls.output._store = ArtifactStore(ws.root, "s")
    run()
    told, = [e.partition(":")[2] for e in run.phases if e.startswith("picture:")]
    entry, = [e for e in run.agent.loop.transcript.entries if e.kind == "tool"]
    assert Path(told).read_bytes() == PNG and entry.data["pictures"] == ["/".join(Path(told).parts[-2:])] and Path(told).name == "home.png"
