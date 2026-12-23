from __future__ import annotations

import re
from typing import Literal

from langchain_core.messages import HumanMessage, SystemMessage
from pydantic import BaseModel, Field

from ..llm import astructured
from ..prompts import load_prompt
from ..transcript import text_of

VERDICTS = ("pass", "fail", "unverified")
# Above this much change a second reader who sees only the diff is worth a call.
_REVIEW_FILES, _REVIEW_CHARS = 2, 2000
_CLAIM = re.compile(r"(했|됐|되었|하였|봤|쳤|꿨|렸)(습니다|다|어요)|완료")


class Verdict(BaseModel):
    """검증 판정 (구조화 출력). 근거를 먼저 쓰게 해 판정이 근거를 따르게 한다."""

    reasoning: str = Field(description="판정 근거 (한국어, 2문장 이내)")
    missing: str = Field(default="", description="fail 일 때만: 충족되지 않은 요구와, 그것을 보여 주는 diff 줄이나 도구 출력 인용. 댈 수 없으면 fail 이 아니라 unverified 다")
    verdict: Literal["pass", "fail", "unverified"] = Field(description="요청을 만족하면 pass, 증거가 미충족을 보여 주면 fail, 증거로 확인할 수 없으면 unverified")


def _parse_verdict_text(text: str) -> str:
    """폴백 텍스트 판정. 첫 비어있지 않은 줄이 정확히 PASS 나 FAIL 일 때만 그 판정이고, 그 외는 확인하지 못한 것이다."""
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    first = lines[0].upper().rstrip(".!:") if lines else ""
    return {"PASS": "pass", "FAIL": "fail"}.get(first, "unverified")


async def _judge(model, vtask: str, config=None) -> tuple[str, str]:
    """단일 구조화 판정 (tool-loop 없음 → 빠르고 안정적). 실패 시 텍스트 파싱 폴백. 판정하지 못한 것은 실패가 아니라 unverified 다."""
    msgs = [SystemMessage(load_prompt("verifier")), HumanMessage(vtask)]
    v = await astructured(model, Verdict, msgs, config)
    if v is not None:
        if v.verdict == "fail" and not v.missing.strip():
            return "unverified", v.reasoning
        return v.verdict, v.reasoning if v.verdict != "fail" else f"{v.reasoning}\n미충족: {v.missing.strip()}"
    try:  # 폴백: 일반 호출 + 텍스트 첫 줄 파싱
        resp = await model.ainvoke(
            [SystemMessage(load_prompt("verifier")), HumanMessage(vtask + "\n\n첫 줄에 PASS, FAIL, UNVERIFIED 중 하나만 써라.")],
            config=config,
        )
        text = text_of(resp.content).strip()
        verdict = _parse_verdict_text(text)
        if verdict == "fail" and not text.partition("\n")[2].strip():
            verdict = "unverified"      # a bare FAIL names nothing to fix
        return verdict, text or "판정 텍스트 없음"
    except Exception as e:
        return "unverified", f"검증을 실행하지 못했다: {type(e).__name__}"


async def _review(model, task: str, changed: list[str], diff: str, config=None) -> str:
    """Findings of a reader who sees nothing but the diff. A failed review never blocks the verdict."""
    try:
        reply = await model.ainvoke([SystemMessage(load_prompt("reviewer")), HumanMessage(
            load_prompt("reviewer_task").format(task=task, changed="\n".join(changed), diff=diff))], config=config)
    except Exception:
        return ""
    return text_of(reply.content).strip()


async def verify_edit(model, task: str, answer: str, log, changed: list[str], diff: str, on_phase, config=None, context: str = "", rules: str = "") -> tuple[str, str]:
    """(verdict, reason) for a turn that changed something or should have, from the diff and the tool log. The answer is passed along as a claim."""
    if not log.calls and not changed:
        if log.refused:
            return "unverified", "사용자가 승인을 거부했거나 안전 규칙이 막아 실행된 도구가 없다. 바뀐 것도 없다."
        if answer.rstrip().endswith("?") and not _CLAIM.search(answer):
            return "unverified", "작업하기 전에 사용자에게 물었다. 실행된 것도 바뀐 것도 없다."
        return "fail", "이 턴에서 실행된 도구가 없고 워크스페이스 변경도 없다. 답변의 수행 주장은 근거가 없다."
    vtask = load_prompt("verifier_task").format(
        task=task, answer=answer, observed=log.evidence(), changed="\n".join(changed) or "(변경 없음)", diff=diff or "(없음)")
    if context:
        vtask = f"[이전 대화 (현재 요청이 가리키는 맥락)]\n{context}\n\n{vtask}"
    if rules:
        vtask += f"\n\n[프로젝트 규칙 (요청과 함께 지켜야 한다. 충돌하면 요청이 우선이다)]\n{rules}"
    if len(changed) >= _REVIEW_FILES or len(diff) > _REVIEW_CHARS:
        on_phase("review")
        if review := await _review(model, task, changed, diff, config):
            vtask += f"\n\n[독립 리뷰 소견]\n{review}"
    return await _judge(model, vtask, config)


class Grounds(BaseModel):
    """Whether an answer that came without a single tool call may stand."""

    work: bool = Field(description="요청이 파일을 바꾸거나 명령을 실행하라는 것이면 true")
    unseen: bool = Field(description="답이 이 세션에서 본 적 없는 워크스페이스의 사실을 말하면 true")


async def lacks_grounds(model, task: str, answer: str, seen: str, config=None) -> Grounds | None:
    """Small models sometimes answer from the shape of earlier answers: they name line numbers of a file nobody has opened. None when the model cannot judge."""
    return await astructured(model, Grounds, [SystemMessage(load_prompt("grounds")), HumanMessage(
        f"[이 세션에서 본 것]\n{seen or '(없음)'}\n\n[요청]\n{task[-4000:]}\n\n[답]\n{answer[:4000]}")], config)
