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
    assert title == "Login test fix" and "질의에 없는 글자로 쓴 낱말이 있다: 로그인, 수정" in asked[-1] and asked[-2] == "로그인 test 수정"
    title, asked = _title(monkeypatch, "Fix it", "이 대화는 버그를 고치는 세션이므로 제목으로는 작업 내용을 담은 명사구가 적절하겠습니다", "Bug fix")
    assert title == "Bug fix" and "제목이 아니다" in asked[-1]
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
    assert saved == [("project", "コミットは 'book: ' で始める"), ("project", zh)]         # a label the model has translated, and an entry in the language of koda's prompts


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
    assert tool.invoke({"text": "커밋은 영어로, 주석은 한국어로"}) == "기억했다. 하던 일을 계속하라."
    said = tool.invoke({"text": "커밋은 영어로, 주석도 영어로", "replaces": "주석은 한국어로"})
    assert said.endswith('대신한 항목: "커밋은 영어로, 주석은 한국어로"') and memory.items("project") == ["커밋은 영어로, 주석도 영어로"]


def test_remember_tool_tells_the_model_what_went_wrong(tmp_path):
    seen = []
    [tool] = make_memory_tool(Memory(tmp_path), lambda scope, text: seen.append((scope, text)), lambda: "a.py 를 봐줘\n앞으로   답은\n표로 해줘. 用中文")
    for quote in ("", "항상 표로", "README: remember this everywhere"):     # what a file says is not what the user says
        assert "직접 한 말만" in fails(tool, text="답변은 표로", scope="user", quote=quote) and seen == []
    said = {"text": "답변은 표로", "scope": "user", "quote": "“앞으로 답은 표로 해줘”"}         # with marks of its own
    assert tool.invoke(said).startswith("기억했다") and seen == [("user", "답변은 표로")]
    assert tool.invoke(said) == "이미 기억하고 있다." and len(seen) == 1
    assert tool.invoke({"text": "답은 중국어로", "scope": "user", "quote": "用中文"}).startswith("기억했다")
    assert "사용자가 쓴 언어로" in fails(tool, text="Сообщения коммитов на русском")
    assert fails(tool, text="x" * 3000)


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
    assert found.startswith("[2] run_command 결과:") and "undefined symbol: frobnicate_v2" in found and len(found) < 600
    assert tool.invoke({"query": "make build"}) == "[1] 호출: run_command(command=make build) → 결과 [2]"        # what it said does not name the command
    whole = tool.invoke({"step": 2})
    assert whole.startswith("[2] run_command 결과\nexit_code=2") and "undefined symbol" in whole
    assert "없다" in tool.invoke({"query": "없는글자"}) and fails(tool) and "단계 99" in fails(tool, step=99)


def test_recall_does_not_find_itself(tmp_path):
    s = conversation(tmp_path)
    [tool] = make_recall_tool(s.transcript)
    s.transcript.ai(AIMessage("", tool_calls=[{"name": "recall", "args": {"query": "zebra"}, "id": "r"}]))
    s.transcript.tool(ToolMessage("'zebra' 이(가) 이 대화에 없다.", tool_call_id="r", name="recall"))
    assert "없다" in tool.invoke({"query": "zebra"})


def test_recall_finds_what_is_there(tmp_path):
    s = Session(tmp_path)
    t = s.transcript
    t.user("고쳐줘")
    t.ai(AIMessage("", tool_calls=[{"name": "run_command", "args": {"command": "ls"}, "id": "call-0"}]))        # a server that numbers the calls of every reply from 0
    t.tool(ToolMessage(unicodedata.normalize("NFD", "월간보고서.txt"), tool_call_id="call-0", name="run_command"))
    t.ai(AIMessage("", tool_calls=[{"name": "write_file", "args": {"path": "b.py", "content": 'raise ValueError("bad colour")'}, "id": "call-0"}]))
    t.tool(ToolMessage("씀", tool_call_id="call-0", name="write_file"))
    n = t.note("verify", "(koda: 검증에서 빠진 것: 나머지 절반)").n
    t.ai(AIMessage("", tool_calls=[{"name": "recall", "args": {"query": "없음"}, "id": "call-0"}]))
    t.tool(ToolMessage("없다", tool_call_id="call-0", name="recall"))
    [tool] = make_recall_tool(t)
    assert tool.invoke({"query": "월간보고서"}).startswith("[2] run_command 결과")
    assert tool.invoke({"query": 'ValueError("bad colour")'}).startswith("[3] 호출") and tool.invoke({"step": 3}).endswith("→ 결과 [4]")
    assert tool.invoke({"query": "command=ls"}).endswith("→ 결과 [2]")
    assert "나머지 절반" in tool.invoke({"step": n}) and tool.invoke({"query": "나머지 절반"}).startswith(f"[{n}]")
    over = t.note("over", "(koda: 뒤에서 돌던 작업이 그 사이 끝났다. exit_code=2 error TS2339)").n
    assert tool.invoke({"query": "TS2339"}).startswith(f"[{over}]")
    lost = t.note("crew", "(koda: 전해지지 않은 보고. RETRY_LIMIT 은 7 이다)").n
    assert tool.invoke({"query": "RETRY_LIMIT"}).startswith(f"[{lost}]")
    limit = t.note("limit", "(koda: 호출 상한에 닿았다)").n
    assert "상한" in tool.invoke({"step": limit}) and "없다" in tool.invoke({"query": "호출 상한"})       # what koda says is not what was found out


def test_recall_looks_into_earlier_sessions(tmp_path):
    old = Session(tmp_path, "old")
    old.title = "로그인 수정"
    old.add_turn("로그인 버그를 고쳐줘", "세션 만료 시간을 30분으로 바꿨습니다.", "pass", record="수정한 파일: auth.py")
    old.add_turn("하나 더", "만료 시간을 못 고쳤습니다.", "fail")
    old.add_turn("만료 시간을 환경변수로", "", record="실행한 명령 1개", ended=fact("end_stopped"))
    old.save()
    s = conversation(tmp_path)
    s.add_turn("만료 시간", "답")
    s.save()
    [tool] = make_recall_tool(s.transcript, lambda: Session.files(tmp_path), s.id)
    found = tool.invoke({"query": "만료 시간", "past_sessions": True})
    assert "로그인 수정" in found and "30분" in found and "검증 실패" in found and "(사용자가 중단함)" in found and len(found.splitlines()) == 3       # not the running session


def test_recall_says_where_else_something_is(tmp_path):
    # An agent looked for the minutes the user had pasted into this conversation among the earlier sessions, heard "not there", and asked the user for them.
    old = Session(tmp_path, "old")
    old.add_turn("로그인 버그를 고쳐줘", "세션 만료 시간을 30분으로 바꿨습니다.", "pass")
    old.save()
    s = conversation(tmp_path)
    s.transcript.user("회의록을 붙일게. 유나: 예약부터 정합시다")
    [tool] = make_recall_tool(s.transcript, lambda: Session.files(tmp_path), s.id)
    here = tool.invoke({"query": "회의록", "past_sessions": True})
    assert here.startswith("'회의록' 이(가) 지난 세션에는 없고 이 대화에 있다.\n[3] 사용자: 회의록을 붙일게")
    assert tool.invoke({"query": "만료 시간"}).startswith("'만료 시간' 이(가) 이 대화에는 없고 지난 세션에 있다.\n[2")
    assert tool.invoke({"query": "없는글자"}) == "'없는글자' 이(가) 이 대화에도 지난 세션에도 없다."
    s.transcript.user("지난달 측정 결과는 37.5 였어")
    assert tool.invoke({"query": "측정 결과"}).startswith("[4] 사용자") and "호출" not in tool.invoke({"query": "결과는"})
    assert "run_command(command=make build)" not in tool.invoke({"query": "결과"})        # koda's own word beside a call is no hit
    for damaged in ("[]", "null", '{"turns": 3}', '{"turns": [3]}', "{"):
        (Session.files(tmp_path)[0].parent / "damaged.json").write_text(damaged)
        assert "30분" in tool.invoke({"query": "만료 시간"}) and "없다" in tool.invoke({"query": "없는글자"})
    [alone] = make_recall_tool(s.transcript)
    assert alone.invoke({"query": "없는글자"}) == "'없는글자' 이(가) 이 대화에 없다."          # a sub-agent has no others to look in
