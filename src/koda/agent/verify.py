from __future__ import annotations

import asyncio
import re
from collections.abc import Callable
from typing import Literal

from langchain_core.messages import HumanMessage, SystemMessage
from pydantic import BaseModel, Field

from ..llm import astructured, no_default
from ..prompts import load_prompt
from ..transcript import ADDED, text_of

VERDICTS = ("pass", "fail", "unverified")


class Name(BaseModel):
    """Something this request has built, by the name the user has given it."""

    said: str = Field(description="사용자가 적은 이름 그대로 (예: low / GET /todos / total)")
    made: str = Field(description="diff 에서 거기에 실제로 붙은 이름. 명령이면 프로그램 이름 뒤에 쳐야 하는 말 전부, 주소면 경로 전부 (예: report low / GET /api/todos / total_price)")


# Asked whether the names are right, a judge that had read "first: low" let `report low` pass 35 times of 40. When it has to write both down first and code compares them, it lets 20 of 60 pass.
_NAMES = Field(default_factory=list, description="이번에 새로 만든 명령, 주소, 키, 파일 가운데 사용자가 (앞선 요청에서라도) 이름을 글자로 적어 준 것마다 하나씩. 사용자가 이름을 적지 않은 것은 뺀다. 없으면 빈 목록")


class Verdict(BaseModel):
    """검증 판정 (구조화 출력). 근거를 먼저 쓰게 해 판정이 근거를 따르게 한다."""

    names: list[Name] = _NAMES
    reasoning: str = Field(description="판정 근거 (한국어, 2문장 이내)")
    missing: str = Field(default="", json_schema_extra=no_default, description="fail 일 때만: 충족되지 않은 요구와, 그것을 보여 주는 diff 줄이나 도구 출력 인용. 댈 수 없으면 fail 이 아니라 unverified 다")
    verdict: Literal["pass", "fail", "unverified"] = Field(description="요청을 만족하면 pass, 증거가 미충족을 보여 주면 fail, 증거로 확인할 수 없으면 unverified")


def _parse_verdict_text(text: str) -> str:
    """폴백 텍스트 판정. 첫 비어있지 않은 줄이 정확히 PASS 나 FAIL 일 때만 그 판정이고, 그 외는 확인하지 못한 것이다."""
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    first = lines[0].upper().rstrip(".!:") if lines else ""
    return {"PASS": "pass", "FAIL": "fail"}.get(first, "unverified")


class LaterVerdict(BaseModel):
    """The same for a request the user has added to while the work went on. What was taken out of it is named first, or it comes back as something that is missing."""

    withdrawn: str = Field(description="사용자가 덧붙인 말로 요청에서 뺀 일. 건드리지 말라고 한 파일이나 부분에 대한 문의, 기능, 테스트가 모두 여기에 든다. 없으면 빈 글자")
    names: list[Name] = _NAMES
    reasoning: str = Field(description="withdrawn 을 뺀 나머지 요청이 이루어졌는지에 대한 근거 (한국어, 2문장 이내). withdrawn 에 적은 일이 되어 있지 않은 것은 맞는 결과다")
    missing: str = Field(default="", json_schema_extra=no_default, description="fail 일 때만: withdrawn 을 뺀 나머지에서 충족되지 않은 요구나 어긴 금지와, 그것을 보여 주는 diff 줄이나 도구 출력 인용. 댈 수 없으면 fail 이 아니다")
    verdict: Literal["pass", "fail", "unverified"] = Field(description="withdrawn 을 뺀 나머지 요청을 만족하고 금지를 지켰으면 pass, 증거가 미충족이나 금지 위반을 보여 주면 fail, 증거로 확인할 수 없으면 unverified")


_VALUE = re.compile(r"\[[^\]]*\]|<[^>]*>|\{[^}]*\}|\([^)]*\)|(?<![\w-])--?\w[\w-]*(?:[ =][A-Z]+)?|\b[A-Z][A-Z_]+\b")       # what stands for a value, or may be left out, when a command is typed


_FRONT = 2          # words in front of a name. With more of them it is the name of something else


def _parts(text: str) -> list[str]:
    """The words of a name: todoList, todo_list and /todo/list are todo and list."""
    return [word.lower() for word in re.findall(r"[A-Z]?[a-z]+|[A-Z]+(?![a-z])", text)]


def renamed(names: list[Name], known: set[str], had: Callable[[str], bool] = lambda word: False) -> dict[str, str]:
    """{name: the word in front of it that neither the user nor the project has ever used}: `report low` for `low`, `/api/todos` for `/todos`. Any other difference is for the judge, because an argument is no name and code cannot tell a better word from a wrong one. had: whether the project used a word before."""
    def strange(said: set[str], name: str) -> str:
        parts = _parts(_VALUE.sub(" ", name)) if name.isascii() else []         # else it is a description
        front = parts[:next((i for i, part in enumerate(parts) if part in said), 0)]
        return next((part for part in front if part not in known and not had(part)), "") if len(front) <= _FRONT else ""
    out = {}
    for n in names:         # what the judge gives as the user's name may be the new one, so only words count that were really said
        found = [strange(set(_parts(n.said)) & known, way) for way in re.split(r"\s*,\s*|\s+/\s+|\s+또는\s+", n.made)]
        if all(found):          # built under both names, it has the user's too
            out[n.made] = found[0]
    return out


async def _judge(model, vtask: str, config=None, schema=Verdict, misnamed=lambda names: {}) -> tuple[str, str]:
    """단일 구조화 판정 (tool-loop 없음 → 빠르고 안정적). 실패 시 텍스트 파싱 폴백. 판정하지 못한 것은 실패가 아니라 unverified 다. misnamed: {name: the word in it that is not the user's}."""
    msgs = [SystemMessage(load_prompt("verifier")), HumanMessage(vtask)]
    v = await astructured(model, schema, msgs, config)
    if v is not None:
        missing = [v.missing.strip()] if v.verdict == "fail" else []
        if v.names and (off := await asyncio.to_thread(misnamed, v.names)):         # said together with the rest: the work goes back only once
            missing.append("이름을 사용자가 적은 그대로 쓰지 않았다. " + "; ".join(f"`{name}` 에서 앞의 `{word}` 는 사용자도 이 프로젝트도 쓴 적이 없는 말이다" for name, word in off.items()) + ". 이 말을 빼고 사용자가 적은 이름만으로 쓸 수 있어야 한다.")
        if any(missing):
            return "fail", f"{v.reasoning}\n미충족: " + "\n".join(filter(None, missing))
        return "unverified" if v.verdict == "fail" else v.verdict, v.reasoning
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


def _as_it_stands(task: str) -> str:
    """The request with what the user has added during the work set apart. A judge that read both in one breath called it a failure, ten times of ten, that a file was left alone which the user had taken out of the request."""
    first, *later = task.split(ADDED)
    if not later:
        return task
    return (f"{first}\n\n[일하는 도중에 사용자가 덧붙인 말. 앞의 요청과 어긋나면 이 말이 이긴다. 여기서 하지 말라거나 빼라고 한 일은 요청에서 빠졌다. "
            "그 일이 되어 있지 않은 것과 그 때문에 남은 실패는 누락이 아니라 맞는 결과다. 그것을 했으면 금지를 어긴 것이다]\n" + "\n".join(f"- {text}" for text in later))


async def verify_edit(model, task: str, answer: str, log, changed: list[str], diff: str, config=None, context: str = "", rules: str = "", noted: str = "", named: str = "", number: str = "", words: str = "", had: Callable[[str], bool] = lambda word: False) -> tuple[str, str]:
    """(verdict, reason) for a turn that changed something or should have, from the diff and the tool log. The answer is passed along as a claim. noted: what koda remembers of earlier conversations. named: what stands in the files the request names. number: which request of the session it is. words: all that was said to the user and by them, whole. had: whether the project used a word before."""
    if not log.calls and not changed:
        if log.refused:
            return "unverified", "사용자가 승인을 거부했거나 안전 규칙이 막아 실행된 도구가 없다. 바뀐 것도 없다."
        if answer.rstrip().endswith("?"):       # a question is an honest answer to a request that leaves something open
            return "unverified", "실행된 것도 바뀐 것도 없다. 답변이 무엇을 했다고 적었다면 사실이 아니다."
        return "fail", "이 턴에서 실행된 도구가 없고 워크스페이스 변경도 없다. 답변의 수행 주장은 근거가 없다."
    vtask = load_prompt("verifier_task").format(
        number=f" ({number})" if number else "", task=_as_it_stands(task) + (f"\n\n[요청이 이름을 댄 파일]\n{named}" if named else ""), answer=answer, observed=log.evidence(), changed="\n".join(changed) or "(변경 없음)", diff=diff or "(없음)")
    if context:
        vtask = f"[앞선 요청]\n{context}\n\n{vtask}"
    if rules:
        vtask += f"\n\n[프로젝트 규칙 (요청과 함께 지켜야 한다. 충돌하면 요청이 우선이다)]\n{rules}"
    if noted:
        vtask += f"\n\n[지난 대화에서 기억해 둔 것 (지금 요청과 파일이 우선이다)]\n{noted}"
    known = set(_parts("\n".join([task, words or context, named, rules, noted, *(line for line in diff.splitlines() if not line.startswith("+"))])))
    return await _judge(model, vtask, config, LaterVerdict if ADDED in task else Verdict, lambda names: renamed(names, known, had))


class Grounds(BaseModel):
    """Whether an answer with no work behind it may stand."""

    work: bool = Field(description="요청이 파일을 바꾸거나 명령을 실행하라는 것이면 true")
    unseen: bool = Field(description="답이 이 세션에서 본 적 없는 워크스페이스의 사실을 말하면 true")


async def lacks_grounds(model, task: str, answer: str, seen: str, config=None) -> Grounds | None:
    """Small models sometimes answer from the shape of earlier answers: they name line numbers of a file nobody has opened, or report work they have not done. None when the model cannot judge."""
    return await astructured(model, Grounds, [SystemMessage(load_prompt("grounds")), HumanMessage(
        f"[이 세션에서 본 것]\n{seen or '(없음)'}\n\n[요청]\n{task[-4000:]}\n\n[답]\n{answer[:4000]}")], config)
