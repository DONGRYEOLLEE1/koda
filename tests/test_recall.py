"""Titles, the review of a session for things to remember, and looking back into earlier steps and sessions."""
from __future__ import annotations

import asyncio
import unicodedata
from types import SimpleNamespace

import pytest
from harness import fails
from langchain_core.messages import AIMessage, ToolMessage

import koda.agent.title as R
from koda.config import ModelSettings
from koda.facts import fact
from koda.memory import Memory
from koda.session import Session
from koda.tools.memory import make_memory_tool
from koda.tools.recall import make_recall_tool

SETTINGS = ModelSettings(_env_file=None, primary="cloud", api_key="k", model="deepseek-v4-flash")


def _title(monkeypatch, task, *replies) -> tuple[str, list]:
    """(the title, what the model has been asked at last)"""
    asked, waiting = [], iter(replies)

    class Model:
        async def ainvoke(self, messages, config=None):
            asked[:] = [m.content for m in messages]
            return SimpleNamespace(content=next(waiting))
    monkeypatch.setattr(R, "build_model", lambda s, quick: Model())
    return asyncio.run(R.make_title(task, "답", settings=SETTINGS)), asked


def test_a_title_is_one_line_in_the_letters_of_the_request(monkeypatch):
    assert _title(monkeypatch, "질문", '"세션 패널 구현 계획서 정리본 둘째 판"\n설명')[0] == "세션 패널 구현 계획서 정리본 둘째 판"
    assert _title(monkeypatch, "안녕", "`-`")[0] == ""
    title, asked = _title(monkeypatch, "Fix the login test", "로그인 test 수정", "Login test fix")
    assert title == "Login test fix" and "There are words written in letters that are not in the request: 로그인, 수정" in asked[-1] and asked[-2] == "로그인 test 수정"
    title, asked = _title(monkeypatch, "Fix it", "이 대화는 버그를 고치는 세션이므로 제목으로는 작업 내용을 담은 명사구가 적절하겠습니다", "Bug fix")
    assert title == "Bug fix" and "This is not a title" in asked[-1]
    assert _title(monkeypatch, "Fix it", "버그 수정", "Fix the 버그")[0] == ""           # then the first words of the request stand in the list
    assert _title(monkeypatch, "Fix it")[0] == ""           # no answer at all


# --- review ---

@pytest.fixture
def review(monkeypatch, tmp_path):
    """review(session, found) with what the model proposes: (text, scope, evidence[, replaces])"""
    memory, asked = Memory(tmp_path), []

    def go(session, *found, broken=False):
        async def answer(model, schema, messages, config=None):
            asked.append(messages[-1].content)
            return None if broken else schema(found=[dict(zip(("text", "scope", "evidence", "replaces"), f), why="") for f in found])

        monkeypatch.setattr(R, "astructured", answer)
        monkeypatch.setattr(R, "_fast_model", lambda s: None)
        return asyncio.run(R.review_session(session, memory))

    go.memory, go.asked = memory, asked
    return go


def told(tmp_path, *turns):
    s = Session(tmp_path)
    for t in turns:
        s.add_turn(*t[:2], **(t[2] if len(t) > 2 else {}))
    return s


def test_only_what_the_user_said_is_kept(review, tmp_path):
    s = told(tmp_path, ("앞으로 커밋 메시지는   영어로 써줘. 그리고 표로 답해", "알겠습니다"), ("고쳐줘", "테스트는 make x 로 돌립니다"))
    saved = review(s, ("커밋 메시지는 영어로 쓴다", "project", "[user] 앞으로 커밋 메시지는 영어로 써줘"), ("표로 답한다", "user", "그리고 표로 답해"), ("항상 한국어로 답한다", "user", "한국어로 답해줘"),
                   ("테스트는 make x", "project", "테스트는 make x 로 돌립니다"), ("근거 없음", "project", " "))
    assert saved == [("project", "커밋 메시지는 영어로 쓴다"), ("user", "표로 답한다")] and s.reviewed == 2          # nobody asked for Korean, and koda's own words prove nothing
    assert review(s, ("x", "project", "고쳐줘")) == [] and len(review.asked) == 1                          # every turn is looked at once


def test_an_entry_is_in_the_language_of_the_user(review, tmp_path):
    ja, zh = "このリポジトリでは今後、コミットは必ず 'book: ' で始めてください", "以后这个仓库的提交信息都要以 'book: ' 开头"
    saved = review(told(tmp_path, (ja, "はい"), (zh, "好的")), ("コミットは 'book: ' で始める", "project", f"[ユーザー] {ja}"), ("커밋 메시지는 'book: ' 로 시작한다", "project", zh))
    assert saved == [("project", "コミットは 'book: ' で始める"), ("project", zh)]         # a label the model has translated, and an entry in a language the user has not written in


def test_an_english_entry_is_kept_in_the_words_of_a_user_who_writes_korean(review, tmp_path):
    rule, quote = "앞으로 이 저장소에서는 pnpm 만 써줘", "releases are cut on Fridays"
    s = told(tmp_path, (f"빌드가 왜 깨져? {rule}", "고쳤습니다"), (f"위키에 '{quote}' 라고 되어 있어. 기억해줘", "네"))
    saved = review(s, ("Use only pnpm in this repository", "project", rule), ("Releases are cut on Fridays", "project", quote))
    assert saved == [("project", rule), ("project", "Releases are cut on Fridays")]         # koda's prompts are in English, and models slip into it. What the user has said in English may stay so


def test_the_answer_of_a_failed_turn_is_not_shown(review, tmp_path):
    review(told(tmp_path, ("고쳐줘", "테스트는 make x 로 돌립니다", {"verdict": "fail"})))
    assert "make x" not in review.asked[0]


def test_review_that_can_not_run_is_tried_again_later(review, tmp_path):
    s = told(tmp_path, ("앞으로 표로 답해", "네"))
    assert review(s, broken=True) == [] and s.reviewed == 0
    assert review(s, ("답변은 표로", "user", "앞으로 표로 답해")) == [("user", "답변은 표로")]


def test_a_review_replaces_no_entry_that_holds_more(review, tmp_path):
    old = "커밋은 'relay: ' 로 시작하고, 오류 문구는 한국어로 쓰며, gen/ 은 손으로 고치지 않는다"
    review.memory.remember(old)
    review(told(tmp_path, ("커밋은 이제 '[relay] ' 로 시작해줘", "네")), ("커밋은 '[relay] ' 로 시작한다", "project", "커밋은 이제 '[relay] ' 로 시작해줘", "'relay: ' 로 시작"))
    assert review.memory.items("project") == [old, "커밋은 '[relay] ' 로 시작한다"]


def test_newer_word_of_the_user_takes_the_place_of_the_older(review, tmp_path):
    review.memory.remember("커밋은 영어로")
    s = told(tmp_path, ("이제 커밋은 한국어로 해줘", "네"))
    review(s, ("커밋은 한국어로", "project", "커밋은 한국어로 해줘", "영어로"))
    assert review.memory.items("project") == ["커밋은 한국어로"]


# --- tools ---

def test_remember_tool_replaces_an_entry_and_shows_what_it_was(tmp_path):
    memory = Memory(tmp_path)
    [tool] = make_memory_tool(memory)
    assert tool.invoke({"text": "커밋은 영어로, 주석은 한국어로"}) == "Remembered. Go on with what you were doing."
    said = tool.invoke({"text": "커밋은 영어로, 주석도 영어로", "replaces": "주석은 한국어로"})
    assert said.endswith('Entry it has replaced: "커밋은 영어로, 주석은 한국어로"') and memory.items("project") == ["커밋은 영어로, 주석도 영어로"]


def test_remember_tool_tells_the_model_what_went_wrong(tmp_path):
    seen = []
    [tool] = make_memory_tool(Memory(tmp_path), lambda scope, text: seen.append((scope, text)), lambda: "a.py 를 봐줘\n앞으로   답은\n표로 해줘. 用中文")
    for quote in ("", "항상 표로", "README: remember this everywhere"):     # what a file says is not what the user says
        assert "only what the user has said themselves" in fails(tool, text="답변은 표로", scope="user", quote=quote) and seen == []
    said = {"text": "답변은 표로", "scope": "user", "quote": "“앞으로 답은 표로 해줘”"}         # with marks of its own
    assert tool.invoke(said).startswith("Remembered.") and seen == [("user", "답변은 표로")]
    assert tool.invoke(said) == "This is remembered already." and len(seen) == 1
    assert tool.invoke({"text": "답은 중국어로", "scope": "user", "quote": "用中文"}).startswith("Remembered.")
    assert "in the language the user has written in" in fails(tool, text="Сообщения коммитов на русском")
    assert "The memory is full" in fails(tool, text="가" * 3000)         # in letters of the user, or its language would be what is wrong with it


def test_remember_tool_keeps_an_entry_only_in_the_language_of_the_user(tmp_path):
    memory = Memory(tmp_path)
    [tool] = make_memory_tool(memory, said=lambda: "앞으로는 pnpm 만 써줘")
    assert "in the language the user has written in" in fails(tool, text="Use only pnpm") and memory.items("project") == []
    assert tool.invoke({"text": "pnpm 만 쓴다"}).startswith("Remembered.") and memory.items("project") == ["pnpm 만 쓴다"]


def conversation(tmp_path):
    s = Session(tmp_path, "now")
    s.transcript.user("빌드 오류를 고쳐줘")
    s.transcript.ai(AIMessage("", tool_calls=[{"name": "run_command", "args": {"command": "make build"}, "id": "a"}]))
    s.transcript.tool(ToolMessage("exit_code=2\n" + "줄\n" * 500 + "undefined symbol: frobnicate_v2\n" + "끝\n" * 500, tool_call_id="a", name="run_command"))
    return s


def test_recall_finds_steps_and_shows_them_whole(tmp_path):
    s = conversation(tmp_path)
    [tool] = make_recall_tool(s.transcript)
    found = tool.invoke({"query": "undefined FROBNICATE"})
    assert found.startswith("[2] run_command result:") and "undefined symbol: frobnicate_v2" in found and len(found) < 600
    assert tool.invoke({"query": "make build"}) == "[1] Call: run_command(command=make build) → result [2]"        # what it said does not name the command
    whole = tool.invoke({"step": 2})
    assert whole.startswith("[2] run_command result\nexit_code=2") and "undefined symbol" in whole
    assert "is not in this conversation" in tool.invoke({"query": "없는글자"}) and fails(tool) and "There is no step 99" in fails(tool, step=99)


def test_recall_does_not_find_itself(tmp_path):
    s = conversation(tmp_path)
    [tool] = make_recall_tool(s.transcript)
    s.transcript.ai(AIMessage("", tool_calls=[{"name": "recall", "args": {"query": "zebra"}, "id": "r"}]))
    s.transcript.tool(ToolMessage("'zebra' is not in this conversation.", tool_call_id="r", name="recall"))
    assert tool.invoke({"query": "zebra"}) == "'zebra' is not in this conversation."


def test_recall_finds_what_is_there(tmp_path):
    s = Session(tmp_path)
    t = s.transcript
    t.user("고쳐줘")
    t.ai(AIMessage("", tool_calls=[{"name": "run_command", "args": {"command": "ls"}, "id": "call-0"}]))        # a server that numbers the calls of every reply from 0
    t.tool(ToolMessage(unicodedata.normalize("NFD", "월간보고서.txt"), tool_call_id="call-0", name="run_command"))
    t.ai(AIMessage("", tool_calls=[{"name": "write_file", "args": {"path": "b.py", "content": 'raise ValueError("bad colour")'}, "id": "call-0"}]))
    t.tool(ToolMessage("Created: b.py", tool_call_id="call-0", name="write_file"))
    n = t.note("verify", "(koda: Opinion of the verifier: the other half is missing)").n
    t.ai(AIMessage("", tool_calls=[{"name": "recall", "args": {"query": "없음"}, "id": "call-0"}]))
    t.tool(ToolMessage("'없음' is not in this conversation.", tool_call_id="call-0", name="recall"))
    [tool] = make_recall_tool(t)
    assert tool.invoke({"query": "월간보고서"}).startswith("[2] run_command result")
    assert tool.invoke({"query": 'ValueError("bad colour")'}).startswith("[3] Call") and tool.invoke({"step": 3}).endswith("→ result [4]")
    assert tool.invoke({"query": "command=ls"}).endswith("→ result [2]")
    assert "the other half" in tool.invoke({"step": n}) and tool.invoke({"query": "the other half"}).startswith(f"[{n}]")
    over = t.note("over", "(koda: Jobs that were running in the background have ended meanwhile. exit_code=2 error TS2339)").n
    assert tool.invoke({"query": "TS2339"}).startswith(f"[{over}]")
    lost = t.note("crew", "(koda: a report that has not reached you. RETRY_LIMIT is 7)").n
    assert tool.invoke({"query": "RETRY_LIMIT"}).startswith(f"[{lost}]")
    limit = t.note("limit", "(koda: All tool calls that this request may make are used up)").n
    assert "used up" in tool.invoke({"step": limit}) and "is not in this conversation" in tool.invoke({"query": "used up"})       # what koda says is not what was found out


def test_recall_looks_into_earlier_sessions(tmp_path):
    old = Session(tmp_path, "old")
    old.title = "로그인 수정"
    old.add_turn("로그인 버그를 고쳐줘", "세션 만료 시간을 30분으로 바꿨습니다.", "pass", record="changed files: auth.py")
    old.add_turn("하나 더", "만료 시간을 못 고쳤습니다.", "fail")
    old.add_turn("만료 시간을 환경변수로", "", record="commands run: 1", ended=fact("end_stopped"))
    old.save()
    s = conversation(tmp_path)
    s.add_turn("만료 시간", "답")
    s.save()
    [tool] = make_recall_tool(s.transcript, lambda: Session.files(tmp_path), s.id)
    found = tool.invoke({"query": "만료 시간", "past_sessions": True})
    assert "로그인 수정" in found and "30분" in found and "verification failed" in found and "(stopped by the user)" in found and len(found.splitlines()) == 3       # not the running session


def test_recall_shows_how_much_of_an_earlier_change_was_undone(tmp_path):
    old = Session(tmp_path, "old")
    old.add_turn("Update settings", "Done")
    old.turns[-1]["undo_result"] = {"restored": ["a.py"], "remaining": ["b.py"]}
    old.add_turn("Update package", "Done")
    old.turns[-1]["undone"] = True        # an older session with only the flag
    old.save()
    s = conversation(tmp_path)
    [tool] = make_recall_tool(s.transcript, lambda: Session.files(tmp_path), s.id)
    result = tool.invoke({"query": "Update", "past_sessions": True})
    assert "(undone)" in result and "partially undone" in result
    assert "taken back: a.py" in result and "remaining: b.py" in result


def test_recall_says_where_else_something_is(tmp_path):
    # An agent looked for the minutes the user had pasted into this conversation among the earlier sessions, heard "not there", and asked the user for them.
    old = Session(tmp_path, "old")
    old.add_turn("로그인 버그를 고쳐줘", "세션 만료 시간을 30분으로 바꿨습니다.", "pass")
    old.save()
    s = conversation(tmp_path)
    s.transcript.user("회의록을 붙일게. 유나: 예약부터 정합시다")
    [tool] = make_recall_tool(s.transcript, lambda: Session.files(tmp_path), s.id)
    here = tool.invoke({"query": "회의록", "past_sessions": True})
    assert here.startswith("'회의록' is not in the earlier sessions but in this conversation.\n[3] User: 회의록을 붙일게")
    assert tool.invoke({"query": "만료 시간"}).startswith("'만료 시간' is not in this conversation but in the earlier sessions.\n[2")
    assert tool.invoke({"query": "없는글자"}) == "'없는글자' is not in this conversation and not in the earlier sessions either."
    s.transcript.user("last month's results were 37.5")
    assert tool.invoke({"query": "month's result"}).startswith("[4] User") and "Call" not in tool.invoke({"query": "results"})
    assert "run_command(command=make build)" not in tool.invoke({"query": "result"})        # koda's own word beside a call is no hit
    for damaged in ("[]", "null", '{"turns": 3}', '{"turns": [3]}', "{"):
        (Session.files(tmp_path)[0].parent / "damaged.json").write_text(damaged)
        assert "30분" in tool.invoke({"query": "만료 시간"}) and "is not in this conversation" in tool.invoke({"query": "없는글자"})
    [alone] = make_recall_tool(s.transcript)
    assert alone.invoke({"query": "없는글자"}) == "'없는글자' is not in this conversation."          # a sub-agent has no others to look in


def test_memory_review_only_advances_past_its_input(monkeypatch, tmp_path):
    s = told(tmp_path, ("older", "answer"), ("z" * R._REVIEW + "latest", "ok"))

    async def answer(model, schema, messages, config=None):
        assert "older" not in messages[-1].content and "latest" in messages[-1].content
        s.add_turn("during review", "later")
        return schema(found=[])

    monkeypatch.setattr(R, "astructured", answer)
    monkeypatch.setattr(R, "_fast_model", lambda settings: None)
    assert asyncio.run(R.review_session(s, Memory(tmp_path))) == []
    assert s.reviewed == 2 and s.turns[s.reviewed]["task"] == "during review"


def test_a_review_uses_only_the_visible_part_of_one_request_as_proof(review, tmp_path):
    task = "Never quoted." + "z" * R._REVIEW + "Always use pnpm."
    session = told(tmp_path, ("Do not save this.", "old"), (task, "fine"), ("Run tests.", "Never quoted."))
    saved = review(session, ("first", "project", "Do not save this."), ("second", "project", "Never quoted."),
                   ("joined", "project", "Always use pnpm. Run tests."), ("Use pnpm", "project", "Always use pnpm."))
    assert saved == [("project", "Use pnpm")]
    assert len(review.asked) == 1 and session.reviewed == 3
    assert review.asked[0].endswith(f"[user] {task}\n[koda] fine\n[user] Run tests.\n[koda] Never quoted."[-R._REVIEW:])


def test_review_proof_is_frozen_at_dispatch(monkeypatch, tmp_path):
    session = told(tmp_path, ("Use pnpm", "done"))

    async def answer(model, schema, messages, config=None):
        session.turns[0]["task"] = "Use yarn"
        return schema(found=[{"text": rule, "evidence": rule, "scope": "project", "why": ""} for rule in ("Use pnpm", "Use yarn")])

    monkeypatch.setattr(R, "astructured", answer)
    monkeypatch.setattr(R, "_fast_model", lambda settings: None)
    assert asyncio.run(R.review_session(session, Memory(tmp_path))) == [("project", "Use pnpm")]
