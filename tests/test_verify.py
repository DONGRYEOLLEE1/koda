from __future__ import annotations

import pytest

from koda.agent.verify import Name, _parse_verdict_text, _parts, renamed


def test_parse_verdict_text_only_when_exact():
    assert _parse_verdict_text("PASS\n근거...") == "pass"
    assert _parse_verdict_text("PASS.") == "pass"
    assert _parse_verdict_text("FAIL\n누락됨") == "fail"
    # Anything else decided nothing: it neither passes the work nor sends the agent back.
    for text in ("PASS 기준 미달: return 누락", "", "<think>reasoning</think>", "UNVERIFIED"):
        assert _parse_verdict_text(text) == "unverified", text


def test_judge_falls_back_to_text_when_schema_unsupported():
    # 폴백 경계: json_schema 미지원 endpoint → 텍스트 첫 줄 파싱으로 판정
    import asyncio

    from langchain_core.messages import AIMessage

    from koda.agent.verify import _judge

    class FakeStructured:
        async def ainvoke(self, msgs, config=None):
            raise RuntimeError("response_format not supported")

    class FakeModel:
        def with_structured_output(self, *a, **k):
            return FakeStructured()

        async def ainvoke(self, msgs, config=None):
            return AIMessage("PASS\n증거 확인됨")

    verdict, detail = asyncio.run(_judge(FakeModel(), "판정 과제"))
    assert verdict == "pass" and "증거" in detail


def test_judge_that_cannot_run_decides_nothing():
    import asyncio

    from koda.agent.verify import _judge

    class Broken:
        def with_structured_output(self, *a, **k):
            return self

        async def ainvoke(self, msgs, config=None):
            raise RuntimeError("dead endpoint")

    verdict, detail = asyncio.run(_judge(Broken(), "판정 과제"))
    assert verdict == "unverified" and "RuntimeError" in detail


def test_fail_must_name_what_is_missing():
    import asyncio

    from langchain_core.runnables import RunnableLambda

    from koda.agent.verify import Verdict, _judge

    class Model:
        def __init__(self, missing):
            self.missing = missing

        def with_structured_output(self, schema, method=None):
            return RunnableLambda(lambda _: Verdict(reasoning="이유", missing=self.missing, verdict="fail"))

    assert asyncio.run(_judge(Model("  "), "과제"))[0] == "unverified"
    verdict, detail = asyncio.run(_judge(Model("README 예시가 없다"), "과제"))
    assert verdict == "fail" and "README 예시가 없다" in detail


def test_bare_fail_in_text_names_nothing():
    import asyncio
    from types import SimpleNamespace

    from koda.agent.verify import _judge

    class TextOnly:
        def __init__(self, text):
            self.text = text

        def with_structured_output(self, *a, **k):
            raise ValueError("no structured output")

        async def ainvoke(self, msgs, config=None):
            return SimpleNamespace(content=self.text)

    assert asyncio.run(_judge(TextOnly("FAIL"), "과제"))[0] == "unverified"
    assert asyncio.run(_judge(TextOnly("FAIL\nREADME 예시가 없다"), "과제"))[0] == "fail"


def test_nothing_done_fails_without_asking_a_model():
    import asyncio

    from koda.agent.toollog import ToolLog
    from koda.agent.verify import verify_edit

    def verdict(answer):
        return asyncio.run(verify_edit(None, "x", answer, ToolLog(), [], ""))[0]

    assert verdict("설정 파일이 두 개 있습니다. 어느 것을 고칠까요?") == "unverified"
    assert verdict("파일을 고쳤습니다.") == "fail"


SAID = "보고는 세 가지. 첫째 low. 둘째 expiring DAYS. 할 일 주소는 GET /todos, 키는 total, 파일은 notes.md. index() 와 pop(3.0) 도"


@pytest.mark.parametrize("said, made, word", [
    ("low", "report low", "report"), ("low.", "report low [--json]", "report"), ("report low", "report low", "report"),       # the last one is no quote: nobody said report
    ("expiring DAYS", "report expiring [DAYS]", "report"), ("GET /todos", "GET /api/todos", "api"), ("notes.md", "docs/notes.md", "docs"), ("total", "order.total", "order")])
def test_a_word_in_front_of_the_name_the_user_gave_makes_another_name(said, made, word):
    assert renamed([Name(said=said, made=made)], set(_parts(SAID))) == {made: word}


@pytest.mark.parametrize("said, made", [
    ("low", "low"), ("low", "low [--json]"), ("expiring DAYS", "expiring [days]"), ("expiring DAYS", "expiring source"), ("GET /todos", "GET /todos/<id>"), ("total", "total_price"),
    ("low", "report low, low"), ("low", "report low / low"),               # it can be called by the user's name, too
    ("notes.md", "./notes.md"), ("index()", "index"), ("7일까지는 0원", "days <= 7"), ("예약", "reservations.json"), ("", ""), ("low", ""),
    ("low", "run 의 commands 'low' 서브파서"), ("low", "test_that_a_low_stock_is_found")])
def test_what_is_no_other_name_or_not_for_code_to_judge(said, made):
    assert renamed([Name(said=said, made=made)], set(_parts(SAID))) == {}


def test_a_word_the_user_or_the_project_has_used_is_none_of_the_agents():
    names = [Name(said="low", made="report low")]
    assert renamed(names, set(_parts(SAID + " report 명령에 넣어줘"))) == {} and renamed(names, set(_parts(SAID)), lambda word: word == "report") == {}


def test_another_name_sends_work_back_that_the_judge_would_have_passed():
    import asyncio

    from langchain_core.runnables import RunnableLambda

    from koda.agent.toollog import ToolLog
    from koda.agent.verify import Verdict, verify_edit

    class Model:
        def with_structured_output(self, schema, method=None):
            return RunnableLambda(lambda _: Verdict(names=[Name(said="low", made="report low")], reasoning="됐다", verdict=self.verdict, missing=self.missing))

        verdict, missing = "pass", ""

    ask = lambda diff="+sub.add_parser('report')", **kw: asyncio.run(verify_edit(Model(), "회의록에서 정한 보고를 만들어줘", "했습니다", ToolLog(), ["M a.py"], diff, **kw))
    verdict, why = ask(words=SAID)
    assert verdict == "fail" and "`report low` 에서 앞의 `report` 는 사용자도 이 프로젝트도 쓴 적이 없는 말이다" in why
    assert ask(words=SAID + "\nreport 밑에 넣자")[0] == "pass" and ask(words=SAID, had=lambda word: True)[0] == "pass" and ask(" sub.add_parser('report')\n+x", words=SAID)[0] == "pass"
    Model.verdict, Model.missing = "fail", "번호가 틀렸다"
    verdict, why = ask(words=SAID)
    assert verdict == "fail" and "번호가 틀렸다" in why and "앞의 `report` 는" in why         # both at once, because the work goes back only once
    Model.missing = " "
    assert ask(words=SAID)[0] == "fail" and ask(words=SAID, had=lambda word: True)[0] == "unverified"
