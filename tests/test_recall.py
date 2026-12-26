"""Titles, the review of a session for things to remember, and looking back into earlier steps and sessions."""
from __future__ import annotations

import asyncio
import json
import time
import unicodedata
from types import SimpleNamespace

import pytest
from langchain_core.messages import AIMessage, ToolMessage

import koda.agent.recall as R
from koda.config import ModelSettings
from koda.memory import Memory
from koda.session import Session
from koda.tools.memory import make_memory_tool
from koda.tools.recall import make_recall_tool

SETTINGS = ModelSettings(_env_file=None, primary="openai", openai_api_key="k", openai_model="deepseek-v4-flash")


class Fixed:
    def __init__(self, out):
        self.out = out

    async def ainvoke(self, msgs, config=None):
        return SimpleNamespace(content=self.out)


def test_title_is_cut_and_may_be_none(monkeypatch):
    monkeypatch.setattr(R, "build_model", lambda s: (None, "openai", ""))
    monkeypatch.setattr(R, "_no_think", lambda m, s: Fixed('"세션 패널 구현 계획서 정리본"'))
    assert asyncio.run(R.make_title("질문", "답", settings=SETTINGS)) == "세션 패널 구현 계획서 정리"
    monkeypatch.setattr(R, "_no_think", lambda m, s: Fixed("없음"))
    assert asyncio.run(R.make_title("안녕", "", settings=SETTINGS)) == ""


# --- review ---

@pytest.fixture
def review(monkeypatch, tmp_path):
    """review(session, found) with what the model proposes: (text, scope, evidence[, replaces])"""
    memory, asked = Memory(tmp_path), []

    def go(session, *found, broken=False):
        async def answer(model, schema, messages, config=None):
            asked.append(messages[-1].content)
            return None if broken else schema(found=[dict(zip(("text", "scope", "evidence", "replaces"), f)) for f in found])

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


def test_the_review_does_not_put_one_rule_in_the_place_of_four(review, tmp_path):
    whole = "커밋 메시지는 'relay: ' 로 시작하고, 오류 문구는 한국어로 쓰고, gen/ 은 직접 고치지 않고, 기능을 바꾸면 CHANGELOG.md 에 한 줄을 더한다"
    review.memory.remember(whole)
    s = told(tmp_path, ("커밋 앞머리는 이제부터 '[relay] ' 로 하자", "알겠습니다"))
    assert review(s, ("커밋 메시지는 '[relay] ' 로 시작한다", "project", "이제부터 '[relay] ' 로 하자", "'relay: ' 로 시작")) and review.memory.items("project") == [whole, "커밋 메시지는 '[relay] ' 로 시작한다"]
    review.memory.remember("", replaces="'[relay] ' 로 시작한다")
    s.reviewed = 0
    assert review(s, (whole.replace("relay: ", "[relay] "), "project", "이제부터 '[relay] ' 로 하자", "'relay: ' 로 시작")) and review.memory.items("project") == [whole.replace("relay: ", "[relay] ")]


def test_only_what_the_user_said_or_a_check_that_worked_is_kept(review, tmp_path):
    s = told(tmp_path, ("앞으로 커밋 메시지는   영어로 써줘", "알겠습니다"), ("고쳐줘", "고쳤습니다", {"verdict": "pass", "worked": ["uv run pytest -q"]}))
    saved = review(s, ("커밋 메시지는 영어로 쓴다", "project", "커밋 메시지는 영어로 써줘"), ("테스트는 uv run pytest -q", "project", "uv run pytest -q"), ("항상 한국어로 답한다", "user", "한국어로 답해줘"))
    assert not review(told(tmp_path, ("고쳐줘", "고쳤습니다", {"verdict": "pass", "worked": ["make x"]})), ("어디서나 make x 를 쓴다", "user", "make x"))       # a command proves nothing about the person
    review.asked.pop()
    assert saved == [("project", "커밋 메시지는 영어로 쓴다"), ("project", "테스트는 uv run pytest -q")]       # nobody asked for Korean
    assert "[성공한 명령] uv run pytest -q" in review.asked[0] and s.reviewed == 2
    assert review(s, ("x", "project", "고쳐줘")) == [] and len(review.asked) == 1                          # every turn is looked at once


def test_failed_turn_proves_nothing(review, tmp_path):
    s = told(tmp_path, ("고쳐줘", "테스트는 make x 로 돌립니다", {"verdict": "fail", "worked": ["make x"]}))
    assert review(s, ("테스트는 make x", "project", "make x")) == [] and "make x" not in review.asked[0]


def test_review_that_can_not_run_is_tried_again_later(review, tmp_path):
    s = told(tmp_path, ("앞으로 표로 답해", "네"))
    assert review(s, broken=True) == [] and s.reviewed == 0
    assert review(s, ("답변은 표로", "user", "앞으로 표로 답해")) == [("user", "답변은 표로")]


def test_newer_word_of_the_user_takes_the_place_of_the_older(review, tmp_path):
    review.memory.remember("커밋은 영어로")
    s = told(tmp_path, ("이제 커밋은 한국어로 해줘", "네"))
    review(s, ("커밋은 한국어로", "project", "커밋은 한국어로 해줘", "영어로"))
    assert review.memory.items("project") == ["커밋은 한국어로"]


# --- tools ---

def test_a_rule_that_changes_does_not_take_its_neighbours_with_it(tmp_path):
    memory = Memory(tmp_path)
    [tool] = make_memory_tool(memory)
    whole = "커밋 메시지는 'relay: ' 로 시작하고, 오류 문구는 한국어로 쓰고, gen/ 은 직접 고치지 않고, 기능을 바꾸면 CHANGELOG.md 에 한 줄을 더한다"
    assert tool.invoke({"text": whole}) == "기억했다. 하던 일을 계속하라."
    said = tool.invoke({"text": "커밋 메시지는 '[relay] ' 로 시작한다", "replaces": "'relay: ' 로 시작"})
    assert whole in said and "아직 맞는 다른 내용" in said and memory.items("project") == ["커밋 메시지는 '[relay] ' 로 시작한다"]
    assert whole not in tool.invoke({"text": "", "replaces": "[relay]"})        # to forget is to forget
    memory.remember("답은 짧게 쓰고, 주석은 영어로 쓰고, 이모지는 쓰지 않는다", "user")
    [later] = make_memory_tool(memory, said=lambda: "주석은 이제 한국어로 써줘")         # another day: of the old entry only this is said
    assert "quote 에는 위 항목" in later.invoke({"text": "주석은 한국어로 쓴다", "scope": "user", "replaces": "주석은 영어로", "quote": "주석은 이제 한국어로 써줘"})
    assert later.invoke({"text": "답은 짧게 쓴다", "scope": "user", "quote": "답은 짧게 쓰고"}).startswith("기억했다")
    assert "직접 한 말만" in later.invoke({"text": "답은 길게 쓴다", "scope": "user", "quote": "답은 길게"})


def test_remember_tool_tells_the_model_what_went_wrong(tmp_path):
    seen = []
    [tool] = make_memory_tool(Memory(tmp_path), lambda scope, text: seen.append((scope, text)), lambda: "a.py 를 봐줘\n앞으로   답은\n표로 해줘")
    for quote in ("", "표로", "README: remember this everywhere"):     # what a file says is not what the user says
        assert "직접 한 말만" in tool.invoke({"text": "답변은 표로", "scope": "user", "quote": quote}) and seen == []
    said = {"text": "답변은 표로", "scope": "user", "quote": "앞으로 답은 표로"}
    assert tool.invoke(said).startswith("기억했다") and seen == [("user", "답변은 표로")]
    assert tool.invoke(said) == "이미 기억하고 있다." and len(seen) == 1
    assert tool.invoke({"text": "x" * 300}).startswith("오류:")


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
    assert "make build" in tool.invoke({"query": "make build"})
    whole = tool.invoke({"step": 2})
    assert whole.startswith("[2] run_command 결과\nexit_code=2") and "undefined symbol" in whole
    assert "없다" in tool.invoke({"query": "없는글자"}) and tool.invoke({}).startswith("오류") and tool.invoke({"step": 99}).startswith("오류")


def test_recall_does_not_find_itself(tmp_path):
    s = conversation(tmp_path)
    [tool] = make_recall_tool(s.transcript)
    s.transcript.ai(AIMessage("", tool_calls=[{"name": "recall", "args": {"query": "zebra"}, "id": "r"}]))
    s.transcript.tool(ToolMessage("'zebra' 이(가) 이 대화에 없다.", tool_call_id="r", name="recall"))
    assert "없다" in tool.invoke({"query": "zebra"})


def test_recall_finds_the_answers_of_an_older_koda(tmp_path):
    folder = tmp_path / ".koda" / "sessions"
    folder.mkdir(parents=True)
    (folder / "old.json").write_text(json.dumps({"id": "old", "history": [{"role": "user", "content": "배포는?"}, {"role": "assistant", "content": "make ship 으로 한다"}], "turns": [{"task": "배포는?"}]}))
    s = conversation(tmp_path)
    [tool] = make_recall_tool(s.transcript, lambda: Session.files(tmp_path), s.id)
    assert "make ship" in tool.invoke({"query": "make ship", "past_sessions": True})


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
    assert tool.invoke({"query": 'ValueError("bad colour")'}).startswith("[3] 호출")
    assert "나머지 절반" in tool.invoke({"step": n}) and tool.invoke({"query": "나머지 절반"}).startswith(f"[{n}]")
    over = t.note("over", "(koda: 뒤에서 돌던 작업이 그 사이 끝났다. exit_code=2 error TS2339)").n
    assert tool.invoke({"query": "TS2339"}).startswith(f"[{over}]")
    limit = t.note("limit", "(koda: 호출 상한에 닿았다)").n
    assert "상한" in tool.invoke({"step": limit}) and "없다" in tool.invoke({"query": "호출 상한"})       # what koda says is not what was found out


def test_recall_looks_into_earlier_sessions(tmp_path):
    old = Session(tmp_path, "old")
    old.title = "로그인 수정"
    old.add_turn("로그인 버그를 고쳐줘", "세션 만료 시간을 30분으로 바꿨습니다.", "pass", record="수정한 파일: auth.py")
    old.add_turn("하나 더", "만료 시간을 못 고쳤습니다.", "fail")
    old.save()
    s = conversation(tmp_path)
    s.add_turn("만료 시간", "답")
    s.save()
    [tool] = make_recall_tool(s.transcript, lambda: Session.files(tmp_path), s.id)
    found = tool.invoke({"query": "만료 시간", "past_sessions": True})
    assert "로그인 수정" in found and "30분" in found and "검증 실패" in found and len(found.splitlines()) == 2       # not the running session


# --- one language ---

@pytest.fixture
def corrected(monkeypatch):
    """corrected(answer, *spots, known="") with what the model writes for each spot. go.asked: what it was given the first time, go.calls: how often."""
    async def judge(model, schema, messages, config=None):
        items, go.calls = json.loads(messages[-1].content), go.calls + 1
        go.asked = go.asked or [i["spot"] for i in items]
        return None if go.spots is None else schema(spots=[{"n": i["n"], "meaning": "", "fixed": go.spots.get(i["spot"], i["spot"])} for i in items])

    def go(answer, *spots, known=""):
        go.asked, go.calls = [], 0
        go.spots = None if spots == (None,) else dict(zip((answer[a:b] for a, b, _ in R._spots(answer, known)), spots))
        return asyncio.run(R.in_korean(answer, known, None))

    monkeypatch.setattr(R, "astructured", judge)
    return go


def test_stray_words_are_put_into_korean(corrected):
    text = "원인을找到了. `git diff`에插入된 2줄.\n\n- **순서**: 설정后面의 값\n```\n错误 = 1\n```"
    assert corrected(text, "원인을 찾았다.", "diff`에 삽입된", "설정 뒤의") == "원인을 찾았다. `git diff`에 삽입된 2줄.\n\n- **순서**: 설정 뒤의 값\n```\n错误 = 1\n```"
    assert corrected.asked == ["원인을找到了.", "diff`에插入된", "설정后面의"] and corrected.calls == 1
    assert corrected("값을使い、다시", "값을 써서, 다시") == "값을 써서, 다시"          # a comma may change its shape
    assert corrected("해당别名을 쓴다", "해당 별칭을") == "해당 별칭을 쓴다"              # 别 says "do not" elsewhere


def test_a_model_that_went_in_circles_is_put_right(corrected):
    # One answer began with 没有找到 24 times over and went on with a sentence in Chinese. All of it was one spot, and no correction of it was let through.
    text = "폴더는 여기에没有找到没有找到没有找到——没有找到没有找到没有找到。等等，让我如实说明情况。\n\n실제로는 이름이 비슷한 폴더가 있습니다."
    assert corrected(text, "여기에没有找到。") == "폴더는 여기에没有找到。等等，让我如实说明情况。\n\n실제로는 이름이 비슷한 폴더가 있습니다."
    assert corrected.asked == ["여기에没有找到。", "等等，让我如实说明情况。"]
    once = "폴더는 여기에没有找到。等等，让我如实说明情况。\n\n실제로는 이름이 비슷한 폴더가 있습니다."
    assert corrected(once, "여기에 없습니다.", "잠깐, 사실대로 말씀드리겠습니다.").startswith("폴더는 여기에 없습니다. 잠깐, 사실대로 말씀드리겠습니다.\n")
    kept = "`哈哈哈哈哈哈` 를 찍는 코드이고, 哈哈哈哈哈哈 가 나옵니다."
    assert corrected(kept, known="哈哈哈哈哈哈") == kept


@pytest.mark.parametrize("answer, spot, good", [
    ("`10/08`(MM/DD)等形式 를 하나로", "등의 형식", "`10/08`(MM/DD) 등의 형식 를 하나로"),         # the word alone, though it was asked for all that is written together
    ("정정 입력도正确地(正確地) 센다", "입력도 올바르게", "정정 입력도 올바르게 센다"),
    ("하위 폴더로mis해석하는 문제", "폴더로 잘못 해석하는", "하위 폴더로 잘못 해석하는 문제"),
    ("오류 처리均正常。", "모두 정상", "오류 처리 모두 정상."), ("오류 처리는均正常。", "처리는 모두 정상", "오류 처리는 모두 정상."),        # the full stop it forgot
    ("더 SAS硫olis하고 싶으면", "황산", "더 SAS硫olis하고 싶으면"), ("한 번看一眼하고 끝낸다", "보고", "한 번看一眼하고 끝낸다"),        # where the word alone would not fit
])
def test_a_correction_that_is_right_but_for_its_form_is_taken(corrected, answer, spot, good):
    assert corrected(answer, spot) == good


@pytest.mark.parametrize("answer, spot", [
    ("이 함수는 음수不允许 수량용이다", "음수 허용"),               # the opposite
    ("기존 테스트无任何 깨짐", "테스트에 아무것도"),
    ("기본값은 1000进制(decimal)이다", "2000진법(decimal)이다"),      # another number
    ("이전 값을返回한다고 적었다", "값을返回한다고"),                 # nothing done
    ("이전 값을返回한다고 적었다", None),
    ("이번에 만난陷阱은 둘이다", "감속은"),                          # the word in front is gone
    ("실패의 원인을 找到了 했다", "원인을"), ("원인을 找到了", "\n"),        # nothing but the word in front
])
def test_correction_that_may_be_wrong_is_dropped(corrected, answer, spot):
    assert corrected(answer, spot) == answer


@pytest.mark.parametrize("answer, spot, corrected_answer", [
    ("id 를 escape处理后 렌더링합니다(`x`)", "escape 처리 후 렌더링합니다", "id 를 escape 처리 후 렌더링합니다(`x`)"),
    ("예상치 못한的差异은 0건이다", "예상치 못한 차이들은", "예상치 못한 차이들은 0건이다"),
    ("실패의 원인을 找到了.", "원인을 찾았다.", "실패의 원인을 찾았다."),
    ("다시 확인하고 再确认했다", "확인했다", "다시 확인하고 확인했다"),                # another word that begins the same
])
def test_a_word_that_came_along_does_not_stand_there_twice(corrected, answer, spot, corrected_answer):
    assert corrected(answer, spot) == corrected_answer


def test_what_was_not_taken_is_asked_once_more(monkeypatch):
    replies, asked = [[(2, "그 뒤에"), (1, "값을返回한다."), (4, "없는 항목")], [(1, "값을 돌려준다.")], [(3, "이미 고친")]], []

    async def judge(model, schema, messages, config=None):
        asked.append([(i["n"], i["spot"], i["foreign"]) for i in json.loads(messages[-1].content)])
        return schema(spots=[{"n": n, "meaning": "", "fixed": f} for n, f in replies[len(asked) - 1]])

    monkeypatch.setattr(R, "astructured", judge)
    assert asyncio.run(R.in_korean("값을返回한다. 그后面에 있다.已经修复 곳", "", None)) == "값을 돌려준다. 그 뒤에 있다.已经修复 곳"      # the last one was given without its full stop
    assert asked == [[(1, "값을返回한다.", "返回"), (2, "그后面에", "后面"), (3, "있다.已经修复", "已经修复")], [(1, "값을返回한다.", "返回")], [(2, "있다.已经修复", "已经修复")]]


def test_a_server_that_corrects_nothing_is_not_asked_without_end(corrected):
    text = " ".join(f"값{i}을返回한다." for i in range(40))
    assert corrected(text, None) == text and corrected.calls == 1 + 8 and len(corrected.asked) == 30


def test_a_word_the_agent_has_brought_in_itself_is_no_quotation(tmp_path):
    s = Session(tmp_path, "one")
    t = s.transcript
    t.user("잠금을 고쳐줘")
    t.ai(AIMessage("", tool_calls=[{"name": "run_command", "args": {"command": "echo '잠금恢复正常'; cat notes.txt"}, "id": "call-1"}]))
    t.tool(ToolMessage("잠금恢复正常\n标题: 회의", tool_call_id="call-1", name="run_command"))
    assert "标题" in R.quotable(t.entries) and "恢复正常" not in R.quotable(t.entries) and "잠금을 고쳐줘" in R.quotable(t.entries)
    t.ai(AIMessage("", tool_calls=[{"name": "write_file", "args": {"path": f"{k}.json", "content": f'{{"login": "{word}"}}'}, "id": k} for k, word in (("ko", "로그인"), ("ja", "ログイン"))]))
    t.tool(ToolMessage('{"login": "ログイン"}', tool_call_id="ja", name="run_command"))
    assert "ログイン" in R.quotable(t.entries)          # what stands in a file of another language is a fact


@pytest.mark.parametrize("args, found", [
    ({"path": "a.py", "content": "# 각 사용자는自分の 메모만 본다\nx = 1\n# 끝"}, ["自分の"]),
    ({"path": "a.js", "edits": [{"old": "x", "new": "'먹이를吃得면 자란다'"}, {"old": "y", "new": "/// 단계阶段性 전환"}]}, ["吃得", "阶段性"]),
    ({"path": "a.py", "replacement": "# 행 хо버 배경"}, ["хо"]),
    ({"path": "a.py", "old": "# 값을返回한다", "new": "# 값을返回한다. 그리고 끝낸다"}, []),         # it stood there before
    ({"path": "i18n.js", "content": "const NAMES = { ko: '한국어', zh: '中文', ja: \"日本語\" }"}, []),
    ({"path": "a.md", "content": "각주구검(刻舟求劍)이란\n# 标题\n점심・저녁"}, []),
    ({"path": "a.py"}, []),
])
def test_foreign_words_in_the_korean_of_a_file_are_found(args, found):
    assert R.strays(args, "") == found and R.strays(args, " ".join(found)) == []


@pytest.mark.parametrize("task, told", [("메모 앱 만들어줘", True), ("일본어 단어장 만들어줘", False), ("Make a note app", False)])
def test_the_agent_hears_of_a_foreign_word_it_has_put_into_a_file(tmp_path, task, told):
    from harness import Run, calls, says
    run = Run(tmp_path, [calls(("write_file", {"path": "a.py", "content": "# 사용자는自分の 메모만 본다\n"})), calls(("edit_file", {"path": "a.py", "old": "自分の", "new": " 자기"})), says("했다")], task=task)
    run()
    assert ("다른 나라 말이 섞였다: 自分の." in run.texts(1)[-1]) is told and "섞였다" not in run.texts(2)[-1]


def test_a_word_the_agent_keeps_is_not_named_again(tmp_path):
    from harness import Run, calls, says
    page = "<option>한국어</option><option>日本語</option>"
    run = Run(tmp_path, [calls(("write_file", {"path": "a.html", "content": page})), calls(("write_file", {"path": "a.html", "content": page + "<p>끝</p>"})), says("했다")], task="언어를 고르는 메뉴를 만들어줘")
    run()
    assert "섞였다: 日本語." in run.texts(1)[-1] and "섞였다" not in run.texts(2)[-1]
    later = Run(tmp_path, [calls(("write_file", {"path": "b.html", "content": page + "<p>完了 했다</p>"})), says("했다")], task="같은 메뉴로 하나 더", transcript=run.transcript)
    later()
    assert "섞였다: 完了." in later.texts(1)[-1]


def test_a_long_foreign_sentence_takes_no_time(tmp_path):
    import time
    started = time.monotonic()
    line = '{ ko: "로그인이 필요합니다.", ja: "' + "私は毎朝七時に起きて朝ごはんを食べてから電車で学校へ行きます。" * 20 + '" }'
    R.strays({"path": "a.js", "content": "\n".join([line] * 200)}, "")
    assert time.monotonic() - started < 2


def test_a_name_the_agent_has_made_up_stays_as_it_stands_in_the_page(corrected):
    page = json.dumps({"path": "index.html", "content": "<title>東京타워</title>"}, ensure_ascii=False)
    text = "가게 이름은 '東京타워' 로 했고 배경은明亮한 색이다"
    assert [s[:2] for s in R._spots(text, "", page)] == [(text.index("배경은"), text.index(" 색이다"))] and len(R._spots(text, "")) == 2


def test_chinese_that_is_meant_stays(corrected):
    for text in ("각주구검(刻舟求劍)이라는 말이 있다", "인사는 '你好' 라고 한다", "인사(일본어로 ありがとう)는 넣었다"):
        assert corrected(text) == text and corrected.asked == []
    assert corrected('0건이면 "검색结果为 없습니다." 가 나온다', '"검색 결과가') == '0건이면 "검색 결과가 없습니다." 가 나온다'       # in quotes, but no quotation
    assert R.about_foreign("'안녕' 을 중국어로 뭐라고 해?") and R.about_foreign("错误 가 무슨 뜻이야?") and not R.about_foreign("로그인을 고쳐줘")
    assert all(map(R.about_foreign, ("히라가나 퀴즈 앱 만들어줘", "천자문 외우기 페이지", "JLPT 단어장", "외국어 단어장", "언어 선택 메뉴를 넣어줘")))
    assert all(map(R.about_foreign, ("화면을 다국어로 만들어줘", "일어도 넣어줘", "영문/중문 메뉴", "우크라이나어로 감사합니다가 뭐야?")))
    assert not any(map(R.about_foreign, ("오류가 일어났어", "왜 일어납니까?", "일어서지 않아", "동일문자열을 지워줘", "이중문을 합쳐줘", "일문일답으로")))
    assert all(map(R.about_foreign, ("한자로 써줘", "한자표기도 넣어줘", "상용한자 목록을 만들어줘", "국한문혼용으로", "한문을 읽어줘", "간체와 번체를 지원해줘", "번체자", "단어 어원 사전", "일본문화 소개")))
    assert not any(map(R.about_foreign, ("접근 제한자를 private 로 바꿔줘", "소수점 한자리까지", "한자씩 읽어줘", "최대한자세히 설명해줘", "한문장으로 요약해줘", "한문제만 더", "동일한문자열을 지워줘", "시간체크 로직을 고쳐줘", "한번체크해줘", "1번체크박스가 안 눌려", "제어원리를 설명해줘", "영어원문을 지워줘", "벽돌 부수기 게임 만들어줘", "블록 부수는 게임", "판매부수 표", "개발 언어 변경해줘", "프로그래밍 언어 선택이 고민이야", "어떤 언어 선택할까?", "메일본문을 고쳐줘")))


def test_letters_behind_a_slip_go_with_it_and_those_in_front_stay(corrected):
    assert corrected("버튼임을一目ly 알 수 있다", "버튼임을 한눈에") == "버튼임을 한눈에 알 수 있다"
    for text, short in (("배포가 끝나면重启nginx한다", "배포가 끝나면 재시작한다"), ("디버그 모드는默认false이다", "디버그 모드는 기본값이다")):          # a name or a value is none of its ending
        assert corrected(text, short.split(" ", 1)[1]) == text
    assert corrected("HTML文件을 연다", "파일을") == "HTML文件을 연다" and corrected("HTML文件을 연다", "HTML 파일을") == "HTML 파일을 연다"


@pytest.mark.parametrize("answer, asked, fixed, result", [
    ("실제 클릭에서는 correctly 동작합니다.", "correctly", "올바르게", "실제 클릭에서는 올바르게 동작합니다."),
    ("- 참고: previously `index.html` 을 열었다", "previously", "이전에", "- 참고: 이전에 `index.html` 을 열었다"),
    ("정답을 보여given 채 머문다", "given", "보여 준", "정답을 보여 준 채 머문다"),
    ("모두 제자리에 잘moved 됐고, 남은 것은 없다", "moved 됐고", "잘 옮겨졌고,", "모두 제자리에 잘 옮겨졌고, 남은 것은 없다"),           # the verb behind it goes with it
    ("파일은 제자리에 잘moved", "moved", "잘 옮겼음", "파일은 제자리에 잘 옮겼음"),           # and not 잘 잘
    ("서버는 세션이 끝나면Together 정리됩니다.", "Together", "끝나면 함께", "서버는 세션이 끝나면 함께 정리됩니다."),
    ("제가 Previously 띄워 둔 서버", "Previously", "이전에", "제가 이전에 띄워 둔 서버"),
    ("첫 방문 então OS 설정을 따른다", "então", "이면", "첫 방문 이면 OS 설정을 따른다"),
    ("설정은 폴더config에 있다", "config", "폴더 config에", "설정은 폴더 config에 있다"),
    ("충돌 instead 생길 수 있다", "instead", "충돌이 생길 수 있어", "충돌 instead 생길 수 있다"),         # it has written on
    ("오류가 생길 수 있어config의 값은", "config", "생길 수 있어 설정의", "오류가 생길 수 있어 설정의 값은"),          # it took two words along
    ("설정 파일을修改했습니다. 수정한 내용은 이렇다", "修改", "파일을 수정했습니다.", "설정 파일을 수정했습니다. 수정한 내용은 이렇다"),
    ("시간이 어긋나지 않고, 남는时间是 제목에 있다", "时间是", "남는 시간은", "시간이 어긋나지 않고, 남는 시간은 제목에 있다"),
    ("값numpy를 바꿨다", "numpy", "값을", "값을 바꿨다"),
])
def test_english_slips_in_too(corrected, answer, asked, fixed, result):
    assert corrected(answer, fixed) == result and asked in corrected.asked[0]


@pytest.mark.parametrize("answer", [
    "`correctly` 라는 함수를 고쳤다", "단순Bearer 토큰과 Nightly 빌드, monthly 요금제, readonly 속성, Either 타입", "값은 reply 로 돌아온다. a.only 는 그대로다", "서버와 화면은 concurrently 로 함께 띄우고, 이미지는 Fastly 설정을 거친다",
    "모델은 Together 에서 받고, 담당자는 Emily 님이다", "PromQL 의 without 절과 Testing Library 의 within 으로 좁혔다", "카드를 넘기는 Again 버튼과 Similar 탭을 더했다", "TypeError: undefined is not an object 라고 나온다. so what 도 마찬가지다", "숫자-only 형식으로 바꿨다", "commit 메시지와 placeholder 를 고쳤다", "버튼(clearly 라는 이름)을 옮겼다",
    "- while 문: 조건이 참이면 돈다", "| 여는 말 | with 문 |", "이때 this 바인딩이 사라진다", "공유 라이브러리 so 파일을 만든다", "finally 블록은 늘 돈다",
    "서버는 http://a.b/그리고/then 에 있다", "Then 그 다음에는", "useState를 썼고 값useState를 읽는다",
])
def test_english_that_belongs_there_stays(corrected, answer):
    assert corrected(answer) == answer and corrected.asked == []


def test_a_word_the_model_has_put_into_korean_itself_needs_nobody(corrected):
    assert corrected("체크박스는 세 타이머가公用(공용)으로 하나이고, 功能(기능)은 같다") == "체크박스는 세 타이머가 공용으로 하나이고, 기능은 같다" and corrected.calls == 0
    for text, known in (("화면의 功能(기능)은 그대로다", "<b>功能</b>"), ("글자는 `t = '保存(저장)'` 이다", "")):
        assert corrected(text, known=known) == text and corrected.calls == 0


def test_a_remark_behind_a_slip_is_not_its_meaning(corrected):
    assert corrected("합계는 完成(전체 제외)만 더한다", "완료(전체") == "합계는 완료(전체 제외)만 더한다" and "完成" in corrected.asked[0]


def test_an_english_text_that_was_read_does_not_make_a_slip_right(corrected):
    assert corrected("합계가 이제 correctly 계산된다", "올바르게", known="# rounds correctly, and also on Sundays") == "합계가 이제 올바르게 계산된다"


@pytest.mark.parametrize("answer, known", [("단어 목록에 très bien 과 déjà vu 를 넣었다", "très bien 이랑 déjà vu 도 넣어줘"), ("버튼 글자를 already 로 바꿨다", "글자를 already 로 바꿔줘")])
def test_what_the_user_has_typed_stays(corrected, answer, known):
    assert corrected(answer, known=known) == answer and corrected.asked == []


def test_a_foreign_phrase_is_put_into_korean_as_one(corrected):
    assert corrected("서버를 bình thường 실행하면 쌓인다", "평소처럼") == "서버를 평소처럼 실행하면 쌓인다" and corrected.asked == ["bình thường"]


def test_a_whole_line_that_comes_back_is_taken_for_its_spot(corrected):
    assert corrected("- 앞줄\n- 즉 `run` 으로 bình thường 실행하면 쌓인다\n끝", "- 즉 `run` 으로 보통 실행하면 쌓인다") == "- 앞줄\n- 즉 `run` 으로 보통 실행하면 쌓인다\n끝"
    assert corrected("- 즉 `run` 으로 bình thường 실행하면 쌓인다", "- 그러면 `run` 으로 보통 실행하면 쌓인다", None) == "- 즉 `run` 으로 bình thường 실행하면 쌓인다"


def test_a_name_the_project_uses_only_lacks_its_space(corrected):
    assert corrected("가상환경에numpy를 설치했다", known="import numpy") == "가상환경에numpy를 설치했다" and corrected.asked == []


def test_other_languages_slip_in_as_well(corrected):
    assert corrected("형식에 맞게 `x` 로 chỉnh 했고, FAIL был 났던 건 고쳤다", "고쳤고", "고쳤고,", "이었던") != "" and corrected.asked == ["chỉnh", "был"]
    assert corrected("이게 제일 серьёكانwas한 버그여서 먼저 고쳤다", "심각한") == "이게 제일 심각한 버그여서 먼저 고쳤다"
    assert corrected("η = Σx / n, α 는 0.1 이다") == "η = Σx / n, α 는 0.1 이다" and corrected.asked == []        # Greek letters are signs
    assert corrected("Müller 와 Dvořák 의 café 는 그대로 두었다") and corrected.asked == []        # names, not slips


@pytest.mark.parametrize("piece", ['"あ い" ', "漢字仮名交じり文です。", "Điều này rất quan trọng ", "错误`x`", "가(刻舟求劍)는 错误다\n"])
def test_a_long_text_full_of_foreign_words_takes_no_time(piece):
    start = time.monotonic()
    R._spots(piece * 20_000, "x" * 1_000_000)
    assert time.monotonic() - start < 2


def test_a_long_run_of_letters_is_looked_through_at_once():
    start = time.monotonic()
    assert R._FOREIGN.findall("A" * 300_000 + " chỉnh Đà x" + "b" * 300_000) == ["chỉnh", "Đà"] and time.monotonic() - start < 2


def test_words_somebody_else_has_used_are_quoted(corrected):
    assert corrected("제목은 错误 로 되어 있다", known="title: 错误") == "제목은 错误 로 되어 있다" and corrected.asked == []
    assert corrected("全部通过了。没有问题") == "全部通过了。没有问题" and corrected.asked == []      # not a Korean text with a slip in it
