"""Small jobs beside the work itself: a title for a session, and what of it is worth keeping."""
from __future__ import annotations

from typing import Literal

from langchain_core.messages import HumanMessage, SystemMessage
from pydantic import BaseModel, Field

from ..config import load_model_settings
from ..llm import _no_think, astructured, build_model
from ..memory import Memory
from ..prompts import load_prompt
from ..session import Session
from ..transcript import text_of

_TITLE_LIMIT = 15
_ANSWER_CHARS, _REVIEW_CHARS = 600, 24_000
_MAX_KEPT = 3


def _clean_title(text: str) -> str:
    return " ".join(text.split()).strip("\"'“”「」 ")[:_TITLE_LIMIT].strip()


def _fast_model(settings):
    settings = settings or load_model_settings()
    return _no_think(build_model(settings)[0], settings)


async def make_title(task: str, answer: str = "", settings=None) -> str:
    """세션 제목(10~15자)을 질의와 첫 답변으로 짓는다. 내용이 빈약하거나(LLM 이 `없음`) 호출이 실패하면 빈 문자열을 돌려 호출자가 다음 실질 턴에서 재시도하게 한다."""
    try:
        reply = await _fast_model(settings).ainvoke([SystemMessage(load_prompt("session_title")), HumanMessage(f"[질의]\n{task[:4000]}\n\n[답변]\n{answer[:500]}")])
        title = _clean_title(text_of(reply.content))
    except Exception:
        return ""
    return "" if title == "없음" else title


class _Found(BaseModel):
    text: str = Field(description="기억할 한 문장. 200자 이내")
    scope: Literal["user", "project"] = Field(description="user: 어느 프로젝트에서나 통하는 사용자의 선호, project: 이 프로젝트의 사실이나 규칙")
    evidence: str = Field(description="근거. [사용자] 줄에서 그대로 옮긴 말, 또는 [성공한 명령] 줄에서 그대로 옮긴 명령")
    replaces: str = Field(default="", description="이미 기억한 것 중 이것으로 바뀌어야 하는 항목에 들어 있는 글자. 없으면 빈 문자열")


class _Review(BaseModel):
    found: list[_Found] = Field(default_factory=list, description="기억할 것. 대부분의 세션에는 없다")


def _flat(text: str) -> str:
    return " ".join(text.split())


async def review_session(session: Session, memory: Memory, settings=None) -> list[tuple[str, str]]:
    """What the turns since the last review said that later sessions should know: [(scope, text)] as saved. Only what can be traced to the user's own words or to a command that worked is kept, because a wrong memory misleads every session after it."""
    turns = session.turns[session.reviewed:]
    if not turns:
        return []
    told, commands, lines = [], [], []
    for t in turns:
        told.append(t["task"])
        lines.append(f"[사용자] {t['task']}")
        if t.get("verdict") in ("fail", "unverified"):
            continue
        lines.append(f"[koda] {(t.get('answer') or '')[:_ANSWER_CHARS]}")
        worked = [c for c in t.get("worked") or []]
        commands += worked
        lines += [f"[성공한 명령] {c}" for c in worked[-5:]]
    text = f"[이미 기억한 것]\n{memory.read() or '(없음)'}\n\n" + "\n".join(lines)[-_REVIEW_CHARS:]
    review = await astructured(_fast_model(settings), _Review, [SystemMessage(load_prompt("memory_review")), HumanMessage(text)])
    if review is None:
        return []
    session.reviewed = len(session.turns)
    words, saved = _flat("\n".join(told)), []
    for f in review.found[:_MAX_KEPT]:
        proof = _flat(f.evidence)
        if len(proof) < 4 or not (proof in words or proof in map(_flat, commands)):
            continue
        try:
            if memory.remember(f.text, f.scope, f.replaces):
                saved.append((f.scope, f.text))
        except ValueError:
            continue
    return saved
