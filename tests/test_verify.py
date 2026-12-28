from __future__ import annotations

import asyncio

import pytest
from langchain_core.runnables import RunnableLambda

import koda.agent.verify as V
from koda.agent.context import text_tokens
from koda.textfile import both_ends


def _judged(answer) -> tuple[tuple[str, str], str]:
    """((verdict, reason), what the judge was given)"""
    given = []

    class Judge:
        def with_structured_output(self, schema):
            def ask(messages):
                given.append(messages[1].text)
                if isinstance(answer, Exception):
                    raise answer
                return answer and schema(**answer)
            return RunnableLambda(ask)

    out = asyncio.run(V.verify(Judge(), 122_000, asked=["버그를 모두 고쳐줘", "b.py 는 두고"], answer="고쳤다", calls="- #1 edit_file(a.py)", changed=["M a.py"],
                               diff="+x = 2", earlier=lambda room: "1번째: 탭 대신 빈칸", rules="영어로"))
    return out, given[0]


@pytest.mark.parametrize("answer, verdict", [
    ({"reasoning": "됐다", "verdict": "pass"}, "pass"), ({"reasoning": "빠졌다", "missing": "b.py", "verdict": "fail"}, "fail"),
    ({"reasoning": "이상하다", "verdict": "fail"}, "unverified"),       # a fail that names nothing leaves the agent nothing to mend
    (None, "unverified"), (RuntimeError("tool_choice is not supported"), "unverified"),
])
def test_a_judge_that_cannot_say_what_is_wrong_has_found_no_fault(answer, verdict):
    (given, why), _ = _judged(answer)
    assert given == verdict and ("tool_choice is not supported" in why) is isinstance(answer, Exception)          # what the user needs to set it right


def test_the_judge_reads_what_was_recorded():
    _, given = _judged({"reasoning": "됐다", "verdict": "pass"})
    places = [given.index(part) for part in ("탭 대신 빈칸", "버그를 모두 고쳐줘", "- b.py 는 두고", "고쳤다", "#1 edit_file", "M a.py", "+x = 2", "영어로")]
    assert places == sorted(places) and "직전 답변" not in given         # nothing is said of what there is not
    assert given.endswith("(없음)")          # but that nothing is remembered is something to go by


def test_all_that_the_judge_reads_fits_into_one_budget():
    # Korean takes three times the tokens of code. A diff of 32,000 characters alone would have been two thirds of a small window.
    long, code = "가나다라마바사 " * 20_000, "value = compute(value)\n" * 5000
    parts = [("요청", "버튼을 고쳐줘"), ("실행", lambda room: both_ends(code, room)), ("diff", long), ("규칙", ""), ("기억", long)]
    text = V.case_file(parts, 8000)
    assert text_tokens(text) < 8200 and "버튼을 고쳐줘" in text and "[규칙]" not in text and text.count("자 생략)…") == 3
    sizes = [text_tokens(part) for part in text.split("[")[2:]]
    assert max(sizes) < 1.2 * min(sizes)                        # what is too long shares the room alike
    assert V.case_file(parts[:2], 10**6) == f"[요청]\n버튼을 고쳐줘\n\n[실행]\n{code}"
