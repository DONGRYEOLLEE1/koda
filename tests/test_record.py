"""What is left of the beginning of a conversation."""
from __future__ import annotations

from langchain_core.messages import AIMessage, ToolMessage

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


def test_words_stay_and_calls_become_one_line():
    out = lines(worked().entries)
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
    assert [x.split("→ ")[1] for x in lines(t.entries)] == ["1줄 읽음", "2줄 읽음", "3줄 읽음"]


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
    out = lines(t.entries)
    assert out[0].endswith("→ 오류: 'nope' 이(가) 없다. 비슷한 것: no.py") and out[1] == "[2] run_command(`x`) → 결과 없음"
