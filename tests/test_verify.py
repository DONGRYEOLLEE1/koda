from __future__ import annotations

import asyncio

import httpx
import pytest
from langchain_core.runnables import RunnableLambda

import koda.agent.verify as V
import koda.llm as L
from koda.agent.context import text_tokens
from koda.textfile import both_ends
from koda.words import said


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
                               diff="+x = 2", earlier=lambda room: "Request 1: 탭 대신 빈칸", rules="영어로"))
    return out, given[0]


@pytest.mark.parametrize("answer, verdict", [
    ({"reasoning": "됐다", "verdict": "pass"}, "pass"), ({"reasoning": "빠졌다", "missing": "b.py", "verdict": "fail"}, "fail"),
    ({"reasoning": "이상하다", "verdict": "fail"}, "unverified"),       # a fail that names nothing leaves the agent nothing to mend
    ({"reasoning": "돌리지 않았다", "missing": "테스트 결과", "verdict": "unverified"}, "unverified"),
    (None, "unverified"), (RuntimeError("tool_choice is not supported"), "unverified"),
])
def test_a_judge_that_cannot_say_what_is_wrong_has_found_no_fault(answer, verdict):
    (given, why), _ = _judged(answer)
    assert given == verdict and ("tool_choice is not supported" in why) is isinstance(answer, Exception)          # what the user needs to set it right


@pytest.mark.parametrize("verdict, missing, expected, detail", [
    ("pass", "", "unverified", "호출 규약"),
    ("unverified", "", "unverified", "호출 규약"),
    ("fail", "", "unverified", "호출 규약"),
    ("fail", "테스트 실패", "fail", "테스트 실패"),
    ("unverified", "실행 불가", "unverified", "실행 불가"),
])
def test_an_unsupported_contract_cannot_pass_or_trigger_a_retry_by_itself(verdict, missing, expected, detail):
    (given, why), _ = _judged({"reasoning": "검토", "contract_gap": "호출 규약", "missing": missing, "verdict": verdict})
    assert given == expected and detail in said(why)


@pytest.mark.parametrize("verdict, first", [("fail", "빠진 것: 테스트"), ("unverified", "확인하지 못한 것: 테스트"), ("pass", "요청은 …")])
def test_a_person_reads_first_what_is_missing(verdict, first):
    # The reasons begin with what was asked, and the two lines that are seen said nothing.
    (_, why), _ = _judged({"reasoning": "요청은 …", "missing": "테스트", "verdict": verdict})
    assert said(why).splitlines()[0] == first and why.splitlines()[0] == "요청은 …"


@pytest.mark.parametrize("breaks, verdict, tries", [([True, True], "pass", 3), ([True] * 9, "unverified", 5), ([False], "unverified", 1)])
def test_a_dropped_line_costs_no_verdict(breaks, verdict, tries):
    # The call of a judge was made once, and a network that is away for ten seconds took the verdict on ten minutes of work with it.
    asked = []

    class Judge:
        def with_structured_output(self, schema):
            def ask(messages):
                asked.append(1)
                if len(asked) <= len(breaks):
                    raise httpx.RemoteProtocolError("peer closed connection") if breaks[len(asked) - 1] else ValueError("no such model")
                return schema(reasoning="됐다", verdict="pass")
            return RunnableLambda(ask)

    assert asyncio.run(V.judge(Judge(), "x"))[0] == verdict and len(asked) == tries


def test_nobody_waits_for_a_verdict_longer_than_a_minute(monkeypatch):
    # The client of the server has tries of its own. Five times three requests to one that asked for a minute each were eleven minutes.
    asked = []

    class Busy(ConnectionError):
        response = httpx.Response(429, headers={"retry-after": "3600"})

    class Judge:
        def with_structured_output(self, schema):
            def ask(messages):
                asked.append(1)
                raise Busy("slow down")
            return RunnableLambda(ask)

    verdict, why = asyncio.run(V.judge(Judge(), "x"))
    assert verdict == "unverified" and len(asked) == 1
    local = L.ModelSettings(_env_file=None, primary="local", local_api_key="x", local_base_url="http://localhost:9", local_model="m")
    cloud = L.ModelSettings(_env_file=None, primary="openai", openai_api_key="x", openai_model="gpt-6-luna")
    assert [L.build_judge(s).max_retries for s in (local, cloud)] == [0, 0] and L.build_model(cloud, quick=True).max_retries == 0


def test_the_judge_reads_what_was_recorded():
    _, given = _judged({"reasoning": "됐다", "verdict": "pass"})
    places = [given.index(part) for part in ("탭 대신 빈칸", "버그를 모두 고쳐줘", "- b.py 는 두고", "M a.py", "+x = 2", "#1 edit_file", "고쳤다", "영어로")]
    assert places == sorted(places) and "Previous answer" not in given         # nothing is said of what there is not
    assert given.endswith("(none)")          # but that nothing is remembered is something to go by


def test_the_judge_reads_the_sources_in_the_room_that_is_left():
    # A table made from six notes was "unverified" two times out of three, and a wrong number in it was never seen: of what had been read the judge got one line each.
    given = []

    def ask(window, diff, looked):
        class Judge:
            def with_structured_output(self, schema):
                return RunnableLambda(lambda messages: given.append(messages[1].text) or schema(reasoning="됐다", verdict="pass"))
        asyncio.run(V.verify(Judge(), window, asked=["표로 정리해줘"], answer="했다", calls="- #1 read_file(a.md)", changed=["A t.csv"], diff=diff, looked=looked))
        return given[-1]

    sources = lambda room: "- #1 read_file(a.md) → success:\n    1| 택시 41,500원" if room > 60 else ""
    text = ask(122_000, "+택시,41500", sources)
    assert text.endswith("1| 택시 41,500원") and text.index("+택시,41500") < text.index("[What was read") and "[What was read" not in ask(122_000, "+x", "")
    diff = "+한 줄 고침\n" * 20_000
    full, without = ask(122_000, diff, sources), ask(122_000, diff, "")
    assert full.count("+한 줄 고침") == without.count("+한 줄 고침") and text_tokens(full) < 20_200         # the diff gives nothing up for it


def test_letters_that_weigh_more_take_no_more_room():
    # Of pages of code with Korean notes behind them the notes stay, and one of their letters weighs as much as three of the code.
    pages = [f"value_{i} = compute(value_{i})\n" * 60 for i in range(60)] + ["회의에서 정한 것을 적는다. " * 100 for _ in range(20)]

    def newest(room):
        out = []
        for page in reversed(pages):
            if len(page) <= room:
                out, room = [page, *out], room - len(page)
        return "".join(out)

    text = V.case_file([("What was read", newest)], 9000)
    assert 5000 < text_tokens(text) < 9100 and "회의에서 정한 것" in text


def test_all_that_the_judge_reads_fits_into_one_budget():
    # Korean takes three times the tokens of code. A diff of 32,000 characters alone would have been two thirds of a small window.
    long, code = "가나다라마바사 " * 20_000, "value = compute(value)\n" * 5000
    parts = [("Current request", "버튼을 고쳐줘"), ("Tool runs", lambda room: both_ends(code, room)), ("diff", long), ("Project rules", ""), ("Memory", long)]
    text = V.case_file(parts, 8000)
    assert text_tokens(text) < 8200 and "버튼을 고쳐줘" in text and "[Project rules]" not in text and text.count("…(characters left out: ") == 3
    sizes = [text_tokens(part) for part in text.split("[")[2:]]
    assert max(sizes) < 1.2 * min(sizes)                        # what is too long shares the room alike
    assert V.case_file(parts[:2], 10**6) == f"[Current request]\n버튼을 고쳐줘\n\n[Tool runs]\n{code}"
