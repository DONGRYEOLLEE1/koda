"""Small jobs beside the work itself: a title for a session, what of it is worth keeping, and an answer in one language."""
from __future__ import annotations

import json
import re
from typing import Literal

from langchain_core.messages import HumanMessage, SystemMessage
from pydantic import BaseModel, Field

from ..config import load_model_settings
from ..llm import _no_think, astructured, build_model, close_connections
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


async def make_title(task: str, answer: str = "", settings=None, model=None) -> str:
    """세션 제목(10~15자)을 질의와 첫 답변으로 짓는다. 내용이 빈약하거나(LLM 이 `없음`) 호출이 실패하면 빈 문자열을 돌려 호출자가 다음 실질 턴에서 재시도하게 한다."""
    try:
        reply = await (model or _fast_model(settings)).ainvoke([SystemMessage(load_prompt("session_title")), HumanMessage(f"[질의]\n{task[:4000]}\n\n[답변]\n{answer[:500]}")])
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
    try:
        review = await astructured(_fast_model(settings), _Review, [SystemMessage(load_prompt("memory_review")), HumanMessage(text)])
    finally:
        await close_connections()
    if review is None:
        return []
    session.reviewed = len(session.turns)
    words, saved = _flat("\n".join(told)), []
    for f in review.found[:_MAX_KEPT]:
        proof = _flat(f.evidence)
        if len(proof) < 4 or not (proof in words or f.scope == "project" and proof in map(_flat, commands)):
            continue
        try:
            if memory.remember(f.text, f.scope, f.replaces):
                saved.append((f.scope, f.text))
        except ValueError:
            continue
    return saved


# --- words of another language in an answer ---

_FOREIGN = re.compile("[\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff]+")
_HANGUL = re.compile("[가-힣]")
_CODE = re.compile(r"```.*?```|`[^`\n]*`", re.S)
_NOT = re.compile("[不无無未非没別别勿]"), re.compile("않|없|못|아니|아닌|금지|제외|말고|말아|(?<![가-힣])[안불비무미부]")
_GLOSS = re.compile("[(\\[「『“‘\"'][^()\\[\\]「」『』“”‘’\"']*[)\\]」』”’\"']")      # 각주구검(刻舟求劍), '你好'
_MEANT = re.compile(r"중국|일본|한자|한문|간체|번체|번역|어원|사자성어|chinese|japanese|kanji|i18n|locale|\bzh\b|\bja\b", re.I)
_MOST_SPOTS = 30


class _Spots(BaseModel):
    spots: list[str] = Field(description="고친 말. 받은 항목과 같은 수, 같은 순서")


def _rest(text: str) -> str:
    """What a correction has to leave alone: everything but words."""
    return re.sub(r"[가-힣\s]", "", _FOREIGN.sub("", text))


def _spots(answer: str, known: str) -> list[tuple[int, int]]:
    """Where words of Chinese or Japanese stand that neither the user nor a file has used, each with what is written together with it."""
    code, out = [m.span() for pattern in (_CODE, _GLOSS) for m in pattern.finditer(answer)], []
    for m in _FOREIGN.finditer(answer):
        if m[0] in known or any(a <= m.start() < b for a, b in code):
            continue
        start = max(answer.rfind(c, 0, m.start()) for c in " \n\t") + 1
        end = min((i for c in " \n\t" if (i := answer.find(c, m.end())) >= 0), default=len(answer))
        if out and start <= out[-1][1]:
            out[-1] = out[-1][0], max(end, out[-1][1])
        else:
            out.append((start, end))
    return out[:_MOST_SPOTS]


def has_chinese(text: str) -> bool:
    return bool(_FOREIGN.search(_CODE.sub("", text)))


def about_chinese(words: str) -> bool:
    """Whether somebody who asks this may well want to read Chinese or Japanese."""
    return bool(_MEANT.search(words) or _FOREIGN.search(words))


def is_korean(text: str) -> bool:
    """Whether a text is Korean, stray words of another language or not."""
    return len(_HANGUL.findall(text)) > sum(map(len, _FOREIGN.findall(text)))


async def in_korean(answer: str, known: str, model, config=None) -> str:
    """The answer with stray words of Chinese put into Korean. Qwen models mix them into a third of their Korean answers, whatever the prompt says. A correction that touches anything else, or loses a "not", is dropped: a foreign word is better than a wrong one. known: what was said and read, which an answer may quote."""
    spots = _spots(answer, known) if is_korean(answer) else []
    if not spots:
        return answer
    items = [{"line": answer[answer.rfind("\n", 0, a) + 1:].split("\n", 1)[0][:600], "spot": answer[a:b]} for a, b in spots]
    got = await astructured(model, _Spots, [SystemMessage(load_prompt("wording")), HumanMessage(json.dumps(items, ensure_ascii=False, indent=0))], config)
    if got is None or len(got.spots) != len(spots):
        return answer
    for (a, b), new in reversed(list(zip(spots, got.spots))):
        old, new = answer[a:b], new.strip()
        around = answer[:a].split()[-1:] + answer[b:].split()[:1]
        doubled = {new.split()[0], new.split()[-1]} & (set(around) - set(old.split())) if new else set()        # it took a word along that stands beside the spot
        lost = _NOT[0].search("".join(_FOREIGN.findall(old))) and not _NOT[1].search(new)
        if new and "\n" not in new and not lost and not doubled and not _FOREIGN.search(new) and _rest(new) == _rest(old) and len(new) <= 3 * len(old) + 10:
            answer = answer[:a] + new + answer[b:]
    return answer
