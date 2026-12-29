"""Small jobs beside the work itself: a title for a session, and what of it is worth keeping."""
from __future__ import annotations

import re
from typing import Literal

from langchain_core.messages import AIMessage, HumanMessage, SystemMessage
from pydantic import BaseModel, Field
from rich.cells import cell_len

from ..config import load_model_settings
from ..llm import astructured, build_model, close_connections, match_local_server, no_default
from ..letters import foreign, strange
from ..memory import Memory, WouldLose, quoted
from ..prompts import load_prompt, note_text
from ..session import Session
from ..textfile import both_ends, tame
from ..transcript import text_of

_TITLE_CELLS = 60       # that a title has at most. A Korean or Chinese letter takes two
_ANSWER = 600           # characters of each answer the review reads: enough to see what the user replies to
_REVIEW = 24_000        # characters it reads in all, the newest


def _clean_title(text: str) -> str:
    """The first line. "" for one that is no title: a small model can think aloud instead."""
    title = next((" ".join(line.split()) for line in tame(text).splitlines() if line.strip()), "").strip("\"'“”「」` ")
    return title if cell_len(title) <= _TITLE_CELLS and title != "-" else ""


def _fast_model(settings):
    return build_model(match_local_server(settings or load_model_settings())[0], quick=True)


async def make_title(task: str, answer: str = "", settings=None, model=None) -> str:
    """A title for the session, made of a request and its answer. "" when there is too little to go by or the call fails: then the list shows the first words of the request.
    A small model slips into the language of koda's prompts, or thinks aloud. Told of it, it mends that."""
    try:
        talk, model = [SystemMessage(load_prompt("session_title")), HumanMessage(f"[질의]\n{task[:4000]}\n\n[답변]\n{answer[:500]}")], model or _fast_model(settings)
        for _ in range(2):
            said = text_of((await model.ainvoke(talk)).content)
            title = _clean_title(said)
            if said.strip("` \n") == "-" or title and not (words := strange(title, task)):
                return title
            talk += [AIMessage(said), HumanMessage(note_text("strange_title", words=", ".join(words)) if title else note_text("no_title"))]
    except Exception:
        pass
    return ""
_USER = "[user]"        # of no language but that of programs: a model that quotes Japanese words would translate a label along with them
_LABEL = re.compile(r"\s*\[[^\]\n]{1,20}\]\s*")       # what a model has made of it all the same


class _Found(BaseModel):
    """The proof and the reason come first, so that what neither speaks for is not kept."""

    evidence: str = Field(description=f"근거가 된 사용자의 말. {_USER} 뒤의 글에서 그 문장만 글자 그대로 옮긴다")
    why: str = Field(description="이번 요청이 끝난 뒤 전혀 다른 일을 할 때도 이것이 필요한 까닭. 댈 수 없으면 이 항목은 내지 않는다")
    text: str = Field(description="기억할 한 문장. evidence 와 같은 언어로")
    scope: Literal["user", "project"] = Field(description="user: 어느 프로젝트에서나 통하는 사용자의 선호, project: 이 프로젝트의 사실이나 규칙")
    replaces: str = Field(default="", json_schema_extra=no_default, description="이미 기억한 것 중 이것으로 바뀌어야 하는 항목에 들어 있는 글자. 없으면 빈 문자열")


class _Review(BaseModel):
    found: list[_Found] = Field(default_factory=list, description="기억할 것. 대부분의 세션에는 없다")


def _kept(memory: Memory, text: str, f: _Found) -> bool:
    try:
        return memory.remember(text, f.scope, f.replaces)
    except WouldLose:           # nobody is there to be asked, so the older entry stays, and the newer one counts where they differ
        return memory.remember(text, f.scope)


async def review_session(session: Session, memory: Memory, settings=None) -> list[tuple[str, str]]:
    """What the turns since the last review said that later sessions should know: [(scope, text)] as saved.
    An entry whose proof does not stand in the user's own words is skipped, because a wrong memory misleads every session after it."""
    turns, lines = session.turns[session.reviewed:], []
    if not turns:
        return []
    for t in turns:
        lines.append(f"{_USER} {t['task']}")
        if t.get("verdict") not in ("fail", "unverified"):
            lines.append(f"[koda] {both_ends(t.get('answer') or '', _ANSWER)}")
    text = f"[이미 기억한 것]\n{memory.read() or '(없음)'}\n\n" + "\n".join(lines)[-_REVIEW:]
    try:
        review = await astructured(_fast_model(settings), _Review, [SystemMessage(load_prompt("memory_review")), HumanMessage(text)])
    finally:
        await close_connections()
    if review is None:
        return []
    session.reviewed = len(session.turns)
    said, saved = "\n".join(t["task"] for t in turns), []
    for f in review.found:
        proof = f.evidence[label.end() if (label := _LABEL.match(f.evidence)) else 0:].replace(_USER, "").strip()
        text = proof if foreign(f.text, said) else f.text       # koda's prompts are in one language, and models slip into it
        try:
            if quoted(proof, said) and _kept(memory, text, f):
                saved.append((f.scope, text))
        except ValueError:          # a full memory, a secret, or nothing that this could replace
            continue
    return saved
