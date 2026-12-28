"""What stands in the place of the beginning of a conversation."""
from __future__ import annotations

from langchain_core.messages import AIMessage

from koda.agent.context import text_tokens
from koda.agent.summary import compose
from koda.transcript import Transcript


def session_of(turns: int, words: str = "") -> Transcript:
    """As a real log is: the system prompt first, and a mark at the end of every request."""
    t = Transcript()
    t.add("head", system="x")
    for i in range(turns):
        t.user(f"규칙 {i}: 이름은 r{i} 로 해." + words)
        t.ai(AIMessage(f"답 {i}."))
        t.end()
    return t


def summary(t: Transcript, current: int = 1 << 30, room: int = 5000, did=None, facts: str = "", first: int = 0) -> str:
    return compose(t, first or len(t.entries), current, did or {}, facts, room)


def test_words_work_and_the_newest_memo():
    t = session_of(1)
    t.note("over", "(koda: 작업이 끝났다. exit_code=2 error TS2339)")
    now = t.user("전부 옮겨줘").n
    t.note("memo", "메모: port=8080", cut=False)
    t.user("아, 테스트도 돌려줘")
    text = summary(t, now, did={1: "수정한 파일: a.py", now: "실행한 명령: `make`"}, facts="- 작업 1")
    assert text.startswith("(koda: 이 대화의 앞부분은")
    parts = ["[1] 사용자: 규칙 0: 이름은 r0 로 해.", "한 일: 수정한 파일: a.py", "TS2339", f"[{now}] 사용자: 전부 옮겨줘", "사용자: 아, 테스트도 돌려줘",
             "메모: port=8080", f"지금 하고 있는 요청은 [{now}]", "지금까지 한 일: 실행한 명령: `make`", "- 작업 1"]
    at = [text.index(p) for p in parts]
    assert at == sorted(at) and "답 0" not in text
    assert "지금 하고 있는 요청" not in summary(t)          # none is running


def test_a_memo_replaces_the_one_before_unless_it_was_cut():
    t = session_of(1)
    for i, cut in enumerate((False, False, True, True)):
        t.note("memo", f"메모 {i}", cut=cut)
        shown = [n for n in range(4) if f"메모 {n}" in summary(t)]
        assert shown == [[0], [1], [1, 2], [2, 3]][i]
    assert "메모" not in summary(t, first=2)          # the agent still sees it


def test_the_words_of_the_running_request_stay_whole():
    t = session_of(40, words=" 자세히 적는다." * 40)
    spec = "".join(f"- 요구 {i}: 모듈 {i} 를 옮긴다\n" for i in range(600))
    now = t.user(spec).n
    text = summary(t, now, room=5500)
    assert text_tokens(spec) > 5500 and spec in text and "규칙 39:" in text and text_tokens(text) < 2 * 5500 + 100 and "오래된 요청" in text
    assert "recall(step=" in summary(t, now, room=2000) and text_tokens(summary(t, now, room=2000)) < 4000         # more than half of the space


def test_long_words_of_older_requests_keep_their_ends_and_the_newest_stay_whole_while_there_is_room():
    t = Transcript()
    for words in ("규칙: 탭 대신 빈칸", "이 로그를 봐줘 " + "2026-12-24 ERROR reset by peer\n" * 5000, "요구 사항\n" + "모듈을 옮긴다. " * 300):
        t.user(words)
        t.note("stopped", "(koda: 앞 요청은 답이 나오기 전에 멈췄다)")
    now = t.user("계속해줘").n
    text = summary(t, now, room=12_000)
    assert "탭 대신 빈칸" in text and "이 로그를 봐줘" in text and "recall(step=2)" in text and text.count("모듈을 옮긴다") == 300 and text.count("답이 나오기 전에 멈췄다") == 3
    assert text_tokens(text) < 12_000


def test_the_oldest_requests_go_first_and_are_counted():
    t = session_of(80, words=" 자세히 적는다." * 40)
    text = summary(t, room=6000)
    left = sum(f"규칙 {i}:" in text for i in range(80))
    assert 5 < left < 80 and "규칙 79:" in text and "규칙 0:" not in text and f"오래된 요청 {80 - left}개" in text and text_tokens(text) <= 6500


def test_what_was_taken_back_is_marked():
    t = session_of(2)
    t.note("undone", "(koda: 사용자가 /undo 로 되돌린 파일: a.py.)")
    text = summary(t, did={1: "수정한 파일: b.py", 4: "(사용자가 /undo 로 되돌렸다) 수정한 파일: a.py"})
    assert "한 일: (사용자가 /undo 로 되돌렸다) 수정한 파일: a.py" in text and "되돌린 파일: a.py" in text and "한 일: 수정한 파일: b.py" in text


def test_what_the_agent_was_sent_back_for_stays_until_the_request_is_done():
    t = session_of(1)
    now = t.user("둘 다 고쳐줘").n
    t.note("verify", "(b.py 가 빠졌다)")
    assert "b.py 가 빠졌다" in summary(t, now) and "b.py 가 빠졌다" not in summary(t)
