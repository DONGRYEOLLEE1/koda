"""Small jobs beside the work itself: a title for a session, and what of it is worth keeping."""
from __future__ import annotations

import re
from typing import Literal

from langchain_core.messages import AIMessage, HumanMessage, SystemMessage
from pydantic import BaseModel, Field
from rich.cells import cell_len

from ..config import load_model_settings
from ..connections import connections
from ..llm import astructured, build_model, match_local_server, no_default
from ..letters import foreign, strange
from ..memory import Memory, WouldLose, quoted
from ..prompts import load_prompt, note_text
from ..session import Session
from ..textfile import both_ends, tame
from ..tracing import private_trace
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
    A small model slips into another language, or thinks aloud. Told of it, it mends that."""
    with private_trace():
        return await _title(task, answer, settings, model)


async def _title(task, answer, settings, model) -> str:
    try:
        talk, model = [SystemMessage(load_prompt("session_title")), HumanMessage(f"[request]\n{task[:4000]}\n\n[answer]\n{answer[:500]}")], model or _fast_model(settings)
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

    evidence: str = Field(description=f"The words of the user that this rests on. Copy only that sentence, letter for letter, from the text after {_USER}")
    why: str = Field(description="Why this is needed even in entirely different work after this request is over. If you cannot say why, leave this entry out")
    text: str = Field(description="One sentence to remember. In the same language as evidence")
    scope: Literal["user", "project"] = Field(description="user: a preference of the user that holds in every project, project: a fact or a rule of this project")
    replaces: str = Field(default="", json_schema_extra=no_default, description="Text from the already remembered entry that this one has to replace. An empty string when there is none")


class _Review(BaseModel):
    found: list[_Found] = Field(default_factory=list, description="What to remember. Most sessions have nothing")


def _kept(memory: Memory, text: str, f: _Found) -> bool:
    try:
        return memory.remember(text, f.scope, f.replaces)
    except WouldLose:           # nobody is there to be asked, so the older entry stays, and the newer one counts where they differ
        return memory.remember(text, f.scope)


def _review_tail(turns: list[dict]) -> tuple[str, list[str]]:
    """The exact suffix sent to the reviewer and the user words visible in it, before any turn can change."""
    lines, evidence, left = [], [], _REVIEW
    for turn in reversed(turns):
        task, answer = turn["task"], ""
        if turn.get("verdict") not in ("fail", "unverified"):
            answer = f"\n[koda] {both_ends(turn.get('answer') or '', _ANSWER)}"
        line = f"{_USER} {task}{answer}"
        lines.append(line[max(0, len(line) - left):])
        visible = left - len(answer)
        if visible > 0:
            evidence.append(task[-visible:])
        left -= len(line) + 1       # the newline between turns
        if left < 0:
            break
    return "\n".join(reversed(lines)), evidence


async def review_session(session: Session, memory: Memory, settings=None) -> list[tuple[str, str]]:
    """What the turns since the last review said that later sessions should know: [(scope, text)] as saved.
    An entry whose proof does not stand in the user's own words is skipped, because a wrong memory misleads every session after it."""
    end = len(session.turns)
    turns = session.turns[session.reviewed:end]
    if not turns:
        return []
    tail, evidence = _review_tail(turns)
    text = f"[Already remembered]\n{memory.read() or '(none)'}\n\n{tail}"
    async with connections():
        with private_trace():
            review = await astructured(_fast_model(settings), _Review, [SystemMessage(load_prompt("memory_review")), HumanMessage(text)])
    if review is None:
        return []
    # The model saw only the tail up to this point. New turns still need their own review.
    session.reviewed = max(session.reviewed, end)
    saved = []
    for f in review.found:
        proof = f.evidence[label.end() if (label := _LABEL.match(f.evidence)) else 0:].replace(_USER, "").strip()
        text = proof if foreign(f.text, proof) else f.text      # a later session would slip into that language
        try:
            if any(quoted(proof, words) for words in evidence) and _kept(memory, text, f):
                saved.append((f.scope, text))
        except ValueError:          # a full memory, a secret, or nothing that this could replace
            continue
    return saved
