from __future__ import annotations

from koda.agents import _parse_verdict_text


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

    from koda.agents.verify import _judge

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

    from koda.agents.verify import _judge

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

    from koda.agents.verify import Verdict, _judge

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

    from koda.agents.verify import _judge

    class TextOnly:
        def __init__(self, text):
            self.text = text

        def with_structured_output(self, *a, **k):
            raise ValueError("no structured output")

        async def ainvoke(self, msgs, config=None):
            return SimpleNamespace(content=self.text)

    assert asyncio.run(_judge(TextOnly("FAIL"), "과제"))[0] == "unverified"
    assert asyncio.run(_judge(TextOnly("FAIL\nREADME 예시가 없다"), "과제"))[0] == "fail"


def test_question_to_the_user_is_not_a_false_claim():
    import asyncio

    from koda.agents.toollog import ToolLog
    from koda.agents.turn import Turn
    from koda.agents.verify import verify_edit

    def verdict(answer):
        return asyncio.run(verify_edit(None, Turn("x", [], ToolLog()), answer, [], "", lambda p: None))[0]

    assert verdict("어느 설정 파일을 고칠까요, config.toml 인가요 .env 인가요?") == "unverified"
    assert verdict("수정하고 테스트까지 완료했습니다. 더 도와드릴까요?") == "fail"
    assert verdict("파일을 고쳤습니다.") == "fail"
