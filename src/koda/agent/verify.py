"""Whether a turn has done what was asked, judged by a model call without tools from what koda has recorded."""
from __future__ import annotations

from collections.abc import Callable
from functools import partial
from typing import Literal

from langchain_core.messages import HumanMessage, SystemMessage
from pydantic import BaseModel, Field

from ..facts import fact
from ..llm import astructured, explain, no_default, structured
from ..prompts import load_prompt
from ..textfile import both_ends
from ..words import screen
from .context import share, text_tokens

_MOST = 20_000      # tokens the judge reads, at most half of a small window. They are read anew for every verdict
_GLANCE = 4000      # ... and for the question that comes after every answer without a tool call
_ALL = 10**9


class Verdict(BaseModel):
    """The reasoning comes first, so that the verdict follows from it."""

    reasoning: str = Field(description=f"판정 근거. 사용자가 요청에 쓴 언어나 {screen()} 로 두세 문장")
    missing: str = Field(default="", json_schema_extra=no_default, description="fail 이나 unverified 일 때만. fail: 이루어지지 않은 요구와, 그것을 보여 주는 diff 줄이나 출력. unverified: 확인되지 않은 것과, 무엇을 보면 확인되는지. 근거와 같은 언어로")
    verdict: Literal["pass", "fail", "unverified"] = Field(description="요청이 이루어졌으면 pass, 이루어지지 않은 것을 증거로 보일 수 있으면 fail, 둘 다 아니면 unverified")


async def judge(model, text: str, config=None) -> tuple[str, str]:
    """(verdict, reason). A judge that could not run has found no fault, and a fail has to name what is missing."""
    try:
        v = await structured(model, Verdict, [SystemMessage(load_prompt("verifier").format(language=screen())), HumanMessage(text)], config)
    except Exception as e:
        return "unverified", fact("verdict_not_judged", why=explain(e).splitlines()[0])
    if v is None:
        return "unverified", fact("verdict_no_judge")
    missing = v.missing.strip()
    if v.verdict == "pass" or not missing:
        return "pass" if v.verdict == "pass" else "unverified", v.reasoning
    return v.verdict, fact("verdict_missing" if v.verdict == "fail" else "verdict_unseen", reasoning=v.reasoning, missing=missing)


Part = str | Callable[[int], str]       # a text, or a function that gives it within so many characters


def _fitting(way: Callable[[int], str], text: str, most: int) -> str:
    """The text in so many tokens. What stays can weigh more for each letter than the whole did, as Korean notes behind pages of code, so it is weighed again."""
    size = len(text)
    for _ in range(5):
        if (tokens := text_tokens(text)) <= most:
            break
        text = way(size := size * max(0, most) // tokens)
    return text


def case_file(parts: list[tuple[str, Part]], room: int) -> str:
    """The parts that say something, within so many tokens in all. One that is too long becomes shorter in its own way, a plain text by its middle."""
    ways = [(title, part if callable(part) else partial(both_ends, part)) for title, part in parts]
    whole = [(title, way, text, text_tokens(text)) for title, way in ways if (text := way(_ALL))]
    most = share([tokens for *_, tokens in whole], room)
    cut = [(title, _fitting(way, text, most)) for title, way, text, _ in whole]
    return "\n\n".join(f"[{title}]\n{text}" for title, text in cut if text)


async def verify(model, window: int, config=None, *, asked: list[str], answer: str, calls: Part, changed: list[str], diff: Part,
                 looked: Part = "", earlier: Part = "", before: str = "", named: str = "", rules: str = "", noted: str = "") -> tuple[str, str]:
    """asked: the request, and what the user has added during the work. earlier: the requests before it. before: the answer it replies to.
    named: the files it speaks of. looked: what the agent has read. noted: what koda remembers from one conversation to the next."""
    first, *later = asked
    parts = [
        ("앞선 요청", earlier),
        ("직전 답변", before),
        ("지금 요청", first),
        ("일하는 도중에 사용자가 덧붙인 말. 앞의 말과 엇갈리면 이 말이 맞다. 하지 말라거나 빼라고 한 것은 요청에서 빠졌으니, 되어 있지 않은 것이 맞는 결과다",
         "\n".join(f"- {text}" for text in later)),
        ("요청이 이름을 댄 파일", named),
        ("에이전트의 답. 주장이지 증거가 아니다", answer),
        ("지금 요청에서 koda 가 기록한 도구 실행. 길이 때문에 뺀 것은 적혀 있고, 그 밖에 없는 것은 이 요청에서 일어나지 않았다", calls),
        ("지금 요청을 시작할 때와 달라진 파일. A 생김, M 바뀜, D 없어짐, R 이름 바뀜", "\n".join(changed) or "(없음)"),
        ("diff", diff),
        ("프로젝트 규칙", rules),
        ("기억해 둔 것. 다음 세션도 이것은 안다", noted or "(없음)"),
    ]
    text = case_file(parts, room := min(_MOST, window // 2))
    # Last, and only in what the others leave: no diff becomes shorter for a page that was read.
    read = case_file([("읽은 것. 위에서 첫 줄만 보인 출력을 자리가 남는 만큼 실었다", looked)], room - text_tokens(text))
    return await judge(model, "\n\n".join(filter(None, [text, read])), config)


class Grounds(BaseModel):
    """What speaks against an answer that came without a single tool call."""

    work: bool = Field(description="요청이 파일을 바꾸거나 명령을 실행하라는 것이면 true")
    unseen: bool = Field(description="답이 이 세션에서 본 적 없는 워크스페이스의 사실을 말하면 true")


async def lacks_grounds(model, config=None, *, asked: list[str], before: str, answer: str, seen: str) -> Grounds:
    """seen: the calls of the session before this request. A judge that could not run has found no fault."""
    parts = [("앞서 한 도구 호출", seen or "(없음)"), ("직전 답변", before), ("요청", "\n".join(asked)), ("답", answer)]
    try:
        found = await astructured(model, Grounds, [SystemMessage(load_prompt("grounds")), HumanMessage(case_file(parts, _GLANCE))], config)
    except Exception:
        found = None
    return found or Grounds(work=False, unseen=False)
