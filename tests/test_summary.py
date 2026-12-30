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
    t.note("over", "(koda: a job has ended. exit_code=2 error TS2339)")
    now = t.user("전부 옮겨줘").n
    t.note("memo", "메모: port=8080", cut=False)
    t.user("아, 테스트도 돌려줘")
    text = summary(t, now, did={1: "changed files: a.py", now: "commands run: `make`"}, facts="- job 1")
    assert text.startswith("(koda: The beginning of this conversation was replaced")
    parts = ["[1] User: 규칙 0: 이름은 r0 로 해.", "Done: changed files: a.py", "TS2339", f"[{now}] User: 전부 옮겨줘", "User: 아, 테스트도 돌려줘",
             "메모: port=8080", f"The request you are working on now is [{now}]", "Done so far: commands run: `make`", "- job 1"]
    at = [text.index(p) for p in parts]
    assert at == sorted(at) and "답 0" not in text
    assert "The request you are working on now" not in summary(t)          # none is running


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
    assert text_tokens(spec) > 5500 and spec in text and all(f"규칙 {i}:" in text for i in range(40)) and text_tokens(text) < 2 * 5500 + 100
    assert f"recall(step={now})" in summary(t, now, room=2000) and text_tokens(summary(t, now, room=2000)) < 4000         # more than half of the space


def test_long_words_of_older_requests_keep_their_ends_and_the_newest_stay_whole_while_there_is_room():
    t = Transcript()
    for words in ("규칙: 탭 대신 빈칸", "이 로그를 봐줘 " + "2026-12-24 ERROR reset by peer\n" * 5000, "요구 사항\n" + "모듈을 옮긴다. " * 300):
        t.user(words)
        t.note("stopped", "(koda: The request above stopped before it was finished)")
    now = t.user("계속해줘").n
    text = summary(t, now, room=12_000)
    assert "탭 대신 빈칸" in text and "이 로그를 봐줘" in text and "recall(step=2)" in text and text.count("모듈을 옮긴다") == 300 and text.count("stopped before it was finished") == 3
    assert text_tokens(text) < 12_000


def test_the_oldest_requests_go_first_and_are_counted():
    t = session_of(80, words=" 자세히 적는다." * 40)
    text = summary(t, room=6000)
    left = sum(f"규칙 {i}:" in text for i in range(80))
    assert 5 < left < 80 and "규칙 79:" in text and "규칙 0:" not in text and f"Requests older than these, left out for length: {80 - left}." in text and text_tokens(text) <= 6500


def test_a_long_paste_pushes_no_older_request_out():
    # The rules for every command were in the first request, and seven of twenty-five summaries were without it. "Build the reports from the minutes" was
    # answered with "there are no minutes", because a log of 15,000 characters had taken their place, too.
    t = Transcript()
    rules, minutes = "공통 규칙이야. 뒤에 나올 명령에도 전부 적용돼. " + "오류는 한 줄로 쓴다. " * 100, "회의록을 그대로 붙일게. " + "점심 먹고 이어서 하죠. " * 900
    for words in (rules, "입고와 출고야. " * 20, minutes, *(f"{i}번째 명령을 만들자. " * 5 for i in range(4, 10))):
        did = {e.n: "changed files: " + "depot/items.py, " * 20 for e in t.entries if e.kind == "user"}
        t.user(words)
        t.end()
    now = t.user("화면 기록이야. " + "[09:00] stock => SE|A-10|57 " * 550).n
    text = summary(t, now, room=2600, did=did)
    assert "공통 규칙이야" in text and "회의록을 그대로 붙일게" in text and "Requests older than these" not in text and text.count("[09:00]") == 550
    assert all(f"{i}번째 명령을 만들자. " * 5 in text for i in range(4, 10)) and text_tokens(text) < 2.3 * 2600       # their words before what koda has seen them do
    [beginning] = [line for line in summary(t, now, room=1100, did=did).splitlines() if "회의록을 그대로" in line]
    assert len(beginning) < 200 and beginning.endswith("Full text: recall(step=4))")
    wide = summary(t, now, room=20_000, did=did)
    assert rules in wide and wide.count("Done: ") == 8 and wide.count("Done so far: ") == 1 and "only the beginning is kept" not in wide


def test_a_long_memo_takes_no_request_away():
    t = Transcript()
    for words in ("커밋은 하지 말고", "입고 화면을 만들자", "출고 화면을 만들자"):
        t.user(words)
        t.end()
    now = t.user("이제 나머지 파일도 봐줘").n
    t.note("memo", "메모 " * 3000, cut=False)
    text = summary(t, now, room=2500)
    assert all(words in text for words in ("커밋은 하지 말고", "입고 화면", "출고 화면", "나머지 파일도")) and "Requests older than these" not in text


def test_what_was_taken_back_is_marked():
    t = session_of(2)
    t.note("undone", "(koda: With /undo the user has taken back these files: a.py.)")
    text = summary(t, did={1: "changed files: b.py", 4: "(undone by the user with /undo) changed files: a.py"})
    assert "Done: (undone by the user with /undo) changed files: a.py" in text and "taken back these files: a.py" in text and "Done: changed files: b.py" in text


def test_what_the_agent_was_sent_back_for_stays_until_the_request_is_done():
    t = session_of(1)
    now = t.user("둘 다 고쳐줘").n
    t.note("verify", "(b.py is missing)")
    assert "b.py is missing" in summary(t, now) and "b.py is missing" not in summary(t)


def test_a_summary_preserves_the_request_number_separately_from_step_ids():
    t = session_of(3)
    current = t.user("Do it.").n
    t.user("One more thing.")
    text = summary(t, current)
    assert "Request 4 in this session" in text and f"[{current}] User: Do it." in text
