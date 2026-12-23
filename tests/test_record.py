"""What is left of the beginning of a conversation."""
from __future__ import annotations

from langchain_core.messages import AIMessage, ToolMessage

from koda.agent.context import text_tokens
from koda.agent.record import compose, lines
from koda.transcript import Transcript


def step(t, name, args, result, text="", thinking="", id="c0"):
    t.ai(AIMessage(text, tool_calls=[{"name": name, "args": args, "id": id}], additional_kwargs={"reasoning_content": thinking} if thinking else {}))
    t.tool(ToolMessage(result, tool_call_id=id, name=name))


def worked() -> Transcript:
    t = Transcript()
    t.user("로그인을 고쳐줘.\n커밋은 하지 마.")
    step(t, "read_file", {"path": "auth.py", "offset": 10}, "10| a\n11| b", thinking="파일을 본다. 세션 만료가 문제일 것 같다. 그래서 auth.py 를 먼저 읽는다.")
    step(t, "edit_file", {"path": "auth.py", "old": "x" * 5000, "new": "y"}, "수정함: auth.py (+1/-1)\n@@", text="만료 시간을 30분으로 고친다.")
    step(t, "run_command", {"command": "pytest -q   tests/test_auth.py"}, "exit_code=1\n....\nFAILED test_x\n1 failed, 3 passed in 0.2s")
    t.note("cut", "이어서 써라")
    t.note("verify", "테스트가 실패한다")
    t.ai(AIMessage("고쳤습니다. 테스트 하나는 아직 실패합니다."))
    return t


def flat(turns):
    return [line for turn in turns for line in turn]


def test_words_stay_and_calls_become_one_line():
    out = flat(lines(worked().entries))
    assert out == [
        "[0] 사용자: 로그인을 고쳐줘.\n커밋은 하지 마.",
        "[1] (생각) 그래서 auth.py 를 먼저 읽는다.",
        "[2] read_file(auth.py, offset=10) → 2줄 읽음",
        "[3] koda: 만료 시간을 30분으로 고친다.",
        "[4] edit_file(auth.py) → 수정함: auth.py (+1/-1)",
        "[6] run_command(`pytest -q tests/test_auth.py`) → exit_code=1 · 1 failed, 3 passed in 0.2s",
        "[8] 테스트가 실패한다",
        "[9] koda: 고쳤습니다. 테스트 하나는 아직 실패합니다.",
    ]


def test_results_belong_to_the_call_in_front_of_them():
    t = Transcript()
    for i in range(3):          # a server that numbers every reply from zero
        step(t, "read_file", {"path": f"f{i}"}, "x\n" * (i + 1))
    assert [x.split("→ ")[1] for x in flat(lines(t.entries))] == ["1줄 읽음", "2줄 읽음", "3줄 읽음"]


def test_running_request_stands_at_the_end_again():
    t = worked()
    t.user("이제 커밋해줘")
    step(t, "run_command", {"command": "git status"}, "exit_code=0\n M auth.py")
    text = compose(t, len(t.entries), 10, "(koda: 지금 뒤에서 도는 작업)\n- 작업 1")
    assert text.count("이제 커밋해줘") == 2 and "[10] 이고 아직 끝나지 않았다" in text and text.endswith("- 작업 1")
    done = compose(t, len(t.entries), 99)
    assert done.count("이제 커밋해줘") == 1 and "아직 끝나지 않았다" not in done
    long = Transcript()
    long.user("명세 " * 5000)
    assert compose(long, 1, 0).count("명세 " * 100) == 50 and "다시 싣지 않았다" in compose(long, 1, 0)


def test_errors_and_calls_without_result():
    t = Transcript()
    step(t, "read_file", {"path": "nope"}, "오류: 'nope' 이(가) 없다. 비슷한 것: no.py")
    t.ai(AIMessage("", tool_calls=[{"name": "run_command", "args": {"command": "x"}, "id": "z"}]))
    out = flat(lines(t.entries))
    assert out[0].endswith("→ 오류: 'nope' 이(가) 없다. 비슷한 것: no.py") and out[1] == "[2] run_command(`x`) → 결과 없음"


def long_session(turns: int, pasted: str = "") -> Transcript:
    t = Transcript()
    for i in range(turns):
        t.user("모든 답은 표로 해줘. " * (i == 0) + f"요청 {i}번: 기능을 넣어줘" + pasted * (i == 3))
        step(t, "read_file", {"path": f"m{i}.py"}, "x\n" * 40, thinking="무엇을 고칠지 본다. 그래서 이 파일부터 읽는다.")
        step(t, "edit_file", {"path": f"m{i}.py", "old": "a", "new": "b"}, f"수정함: m{i}.py", text="고친다.")
        step(t, "run_command", {"command": "pytest -q"}, "exit_code=0\n12 passed")
        t.ai(AIMessage(f"{i}번을 끝냈습니다. " + "설명입니다. " * 60))
    return t


def test_record_gives_up_detail_until_it_fits():
    t = long_session(60, pasted="회의록 " * 3000)
    t.user("이제 마지막 요청")
    now = len(t.entries) - 1
    step(t, "read_file", {"path": "now.py"}, "x\n" * 9)
    sizes = {}
    for room in (10**9, 30_000, 14_000, 7000, 3000):
        text = compose(t, len(t.entries), now, fits=lambda x: text_tokens(x) <= room)
        sizes[room] = text_tokens(text)
        assert sizes[room] <= room and text.startswith("(koda: 이 대화의 앞부분은") and "모든 답은 표로 해줘" in text      # what was agreed first is never lost
        assert "이제 마지막 요청" in text and "read_file(now.py) → 9줄 읽음" in text and "아직 끝나지 않았다" in text
        assert "요청 59번" in text
    assert sizes[10**9] > 30_000 > sizes[30_000] > sizes[14_000] > sizes[7000]
    middle = compose(t, len(t.entries), now, fits=lambda x: text_tokens(x) <= 25_000)
    assert "고친 파일: m7.py · 명령 1번, 마지막은 `pytest -q` → exit_code=0 · 12 passed · 그 밖의 도구 1번" in middle and "read_file(m7.py)" not in middle


def test_one_very_long_request_keeps_its_newest_calls():
    t = Transcript()
    t.user("전부 옮겨줘")
    for i in range(500):
        step(t, "edit_file", {"path": f"pkg/mod{i}.py", "old": "a", "new": "b"}, f"수정함: pkg/mod{i}.py")
    text = compose(t, len(t.entries), 0, fits=lambda x: text_tokens(x) <= 9000)
    assert "앞선 도구 호출 350번은 뺐다" in text and "mod499.py" in text and "mod100.py" not in text and text_tokens(text) <= 9000


def test_words_sent_during_the_work_belong_to_the_running_request():
    t = long_session(2)
    t.user("큰 일을 해줘")
    now = len(t.entries) - 1
    step(t, "read_file", {"path": "a.py"}, "x\n")
    t.user("아, 테스트도 돌려줘")
    step(t, "read_file", {"path": "b.py"}, "x\n")
    turns = lines(t.entries, detail=2, current=now)
    assert len(turns) == 3 and "아, 테스트도 돌려줘" in turns[-1][2] and "read_file(a.py)" in turns[-1][1]


def memo(t, text, kind="jot"):
    t.note(kind, "적어 둬라")
    return t.ai(AIMessage(text)).n


def test_a_memo_that_puts_all_together_takes_the_place_of_the_others():
    t = Transcript()
    t.user("전부 옮겨줘")
    olds = [memo(t, f"메모 {i}: port=80{i} " + "자세한 설명 " * 60) for i in range(3)]
    new = memo(t, "합친 메모: " + "port=800, 801, 802 " * 30, "merge")
    later = memo(t, "그 뒤의 메모 " * 60)
    text = compose(t, len(t.entries), 0)
    assert all(f"recall(step={n})" in text for n in olds) and f"recall(step={new})" not in text and f"recall(step={later})" not in text
    assert text.count("자세한 설명") < 90 and text.count("port=800, 801, 802") == 30


def test_a_request_that_was_broken_off_goes_on_with_what_was_found_out():
    t = long_session(3)
    t.user("큰 일을 해줘")
    memo(t, "알아낸 것: " + "limit=30 " * 200)
    step(t, "read_file", {"path": "big.py"}, "x\n")
    t.note("stopped", "(koda: 앞 요청은 답이 나오기 전에 멈췄다)")
    t.user("계속해줘")
    now = len(t.entries) - 1
    text = compose(t, len(t.entries), now, fits=lambda x: "고친다." not in x and len(x) < 9000)
    assert text.count("limit=30") == 200 and "read_file(big.py)" in text and "read_file(m1.py)" not in text


def test_words_added_to_a_request_do_not_end_it():
    t = long_session(3)
    t.user("큰 일을 해줘")
    memo(t, "알아낸 것: " + "limit=30 " * 200)
    t.user("아, 주석은 한국어로 달아줘")
    step(t, "read_file", {"path": "big.py"}, "x\n")
    t.note("stopped", "(koda: 앞 요청은 답이 나오기 전에 멈췄다)")
    t.user("계속해줘")
    text = compose(t, len(t.entries), len(t.entries) - 1, fits=lambda x: "고친다." not in x and len(x) < 9000)
    assert text.count("limit=30") == 200 and "read_file(m1.py)" not in text


def test_memos_of_the_running_job_outlive_old_requests():
    t = Transcript()
    t.add("head", system="x")           # a real log begins with it
    t.user("커밋은 절대 하지 마.")
    t.ai(AIMessage("알겠습니다"))
    for i in range(40):
        t.user(f"질문 {i}")
        t.ai(AIMessage(f"답 {i} " * 60))
    now = t.user("전부 옮겨줘").n
    for i in range(6):
        memo(t, f"메모{i}. " * 100)
        step(t, "read_file", {"path": f"m{i}.py"}, "x\n")
    text = compose(t, len(t.entries), now, fits=lambda x: len(x) < 9000)
    assert [text.count(f"메모{i}.") for i in range(6)] == [100] * 6 and "커밋은 절대" in text and "질문 5\n" not in text and "질문 39" in text
    least = compose(t, len(t.entries), now, fits=lambda x: len(x) < 2500)
    assert least.count("메모5.") == 100 and least.count("메모0.") < 100 and "커밋은 절대" in least


def test_a_paste_that_was_refused_is_not_carried_along():
    t = Transcript()
    t.user("이 로그를 봐줘\n" + "ERROR worker\n" * 20_000)
    t.note("stopped", "(koda: 앞 요청은 답이 나오기 전에 멈췄다)")
    now = t.user("파일로 저장했어. 그걸 봐줘").n
    step(t, "read_file", {"path": "log.txt"}, "x\n")
    text = compose(t, len(t.entries), now, fits=lambda x: len(x) < 9000)
    assert len(text) < 9000 and "이 로그를 봐줘" in text and "recall(step=0)" in text


def test_what_the_user_wrote_outlives_the_list_of_calls():
    t = Transcript()
    t.user("규칙 " * 1500)
    t.ai(AIMessage("알겠습니다"))
    t.user("전부 옮겨줘")
    for i in range(300):
        step(t, "edit_file", {"path": f"pkg/mod{i}.py", "old": "a", "new": "b"}, f"수정함: pkg/mod{i}.py", text="고친다. " * 5)
    text = compose(t, len(t.entries), 2, fits=lambda x: text_tokens(x) <= 7000)
    assert text.count("규칙 ") >= 1500 and "호출 240번은 뺐다" in text and text.count("고친다.") == 300 and text_tokens(text) <= 7000
