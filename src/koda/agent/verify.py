"""Whether a turn has done what was asked, judged by a model call without tools from what koda has recorded."""
from __future__ import annotations

from collections.abc import Callable
from functools import partial
from typing import Annotated, Literal

from langchain_core.messages import HumanMessage, SystemMessage
from pydantic import BaseModel, Field

from ..facts import fact
from ..llm import astructured, explain, no_default, structured
from ..prompts import load_prompt
from ..textfile import both_ends
from ..words import screen
from .context import share, text_tokens

_MOST = 20_000      # tokens the judge reads, at most half of a small window. They are read anew for every verdict
_GLANCE = 4000      # ... and in each half of the short question after an answer that has changed nothing
_ALL = 10**9


_Decision = Annotated[Literal["pass", "fail", "unverified"], Field(description="pass when what was asked for is done, fail when you can show by evidence that it is not, unverified when neither holds")]


class Verdict(BaseModel):
    """The reasoning comes first, so that the verdict follows from it."""

    reasoning: str = Field(description=f"What the verdict rests on. One brief sentence in {screen()}")
    verdict: _Decision
    missing: str = Field(default="", json_schema_extra=no_default, description="Only for fail or unverified. fail: the requirement that is not met, and the lines of the diff or the output that show it. unverified: what is not confirmed, and what to look at to confirm it. In the same language as the reasoning")


class CallerVerdict(BaseModel, title="Verdict"):
    """The reasoning comes first, so that the verdict follows from it."""

    reasoning: str = Field(description=f"One short sentence in {screen()} citing the decisive evidence.")
    risk: Literal["none", "assumption", "regression"] = Field(default="none", json_schema_extra=no_default, description="none if supported or merely speculative. assumption if a realistic caller depends on an unresolved behavior. regression for a concrete conflict with the contract.")
    verdict: _Decision
    missing: str = Field(default="", json_schema_extra=no_default, description="Empty on pass. Otherwise state the contradiction or the decisive check still needed, briefly in the language of the reason.")


async def judge(model, text: str, config=None, *, cross_file: bool = False) -> tuple[str, str]:
    """(verdict, reason). A judge that could not run has found no fault, and a fail has to name what is missing."""
    schema, prompt = (CallerVerdict, "verifier_callers") if cross_file else (Verdict, "verifier")
    try:
        v = await structured(model, schema, [SystemMessage(load_prompt(prompt).format(language=screen())), HumanMessage(text)], config)
    except Exception as e:
        return "unverified", fact("verdict_not_judged", why=explain(e).splitlines()[0])
    if v is None:
        return "unverified", fact("verdict_no_judge")
    missing = v.missing.strip()
    # An explicit contradiction cannot prove success. A qualification alone does not overturn a pass.
    if isinstance(v, CallerVerdict) and v.verdict == "pass" and v.risk == "regression":
        return "unverified", v.reasoning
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


def _fit_parts(parts: list[tuple[str, Part]], room: int) -> list[tuple[str, str]]:
    """The parts that say something, within so many tokens in all. One that is too long becomes shorter in its own way, a plain text by its middle."""
    ways = [(title, part if callable(part) else partial(both_ends, part)) for title, part in parts]
    whole = [(title, way, text, text_tokens(text)) for title, way in ways if (text := way(_ALL))]
    most = share([tokens for *_, tokens in whole], room)
    return [(title, _fitting(way, text, most)) for title, way, text, _ in whole]


def _render(cut: list[tuple[str, str]]) -> str:
    return "\n\n".join(f"[{title}]\n{text}" for title, text in cut if text)


def case_file(parts: list[tuple[str, Part]], room: int) -> str:
    return _render(_fit_parts(parts, room))


def _cross_file(diff: str) -> bool:
    """Review callers when the judge can compare old behavior on both sides of a possible contract change."""
    files = set()
    header = ""
    in_hunk = False
    for line in diff.split("\n"):
        if line.startswith("diff --git "):
            header, in_hunk = line, False
        elif line.startswith("@@ -"):
            in_hunk = True
        elif header and in_hunk and line.startswith("-") and line[1:].strip():
            files.add(header)
            if len(files) > 1:
                return True
    return False


async def verify(model, window: int, config=None, *, asked: list[str], answer: str, calls: Part, changed: list[str], diff: Part,
                 looked: Part = "", earlier: Part = "", before: str = "", named: str = "", rules: str = "", noted: str = "") -> tuple[str, str]:
    """asked: the request, and what the user has added during the work. earlier: the requests before it. before: the answer it replies to.
    named: the files it speaks of. looked: what the agent has read. noted: what koda remembers from one conversation to the next."""
    first, *later = asked
    parts = [
        ("Earlier requests", earlier),
        ("Previous answer", before),
        ("Current request", first),
        ("What the user has added during the work. Where it conflicts with what was said before, this holds. What they said not to do or to leave out is no longer part of the request, so the right result is that it is not done",
         "\n".join(f"- {text}" for text in later)),
        ("Files that the request names", named),
        ("The agent's answer. A claim and not evidence", answer),
        ("Tool runs that koda has recorded in the current request. What was left out for length is noted, and whatever else is not here has not happened in this request", calls),
        ("Files that are different from when the current request began. A new, M changed, D gone, R renamed", "\n".join(changed) or "(none)"),
        ("diff", diff),
        ("Project rules", rules),
        ("Memory. The next session knows this as well", noted or "(none)"),
    ]
    room = min(_MOST, window // 2)
    fitted = _fit_parts(parts, room)
    text = _render(fitted)
    cross_file = any(_cross_file(body) for title, body in fitted if title == "diff")
    # Last, and only in what the others leave: no diff becomes shorter for a page that was read.
    read = case_file([("What was read. Output of which only the first line is shown above, as much of it as there is room for", looked)], room - text_tokens(text))
    return await judge(model, "\n\n".join(filter(None, [text, read])), config, cross_file=cross_file)


class Grounds(BaseModel):
    """The answer after no action, possibly after inspecting the workspace."""

    work: bool = Field(description="A requested change or command is missing, or the answer claims work that did not happen")
    unseen: bool = Field(description="The answer states workspace facts unsupported by this session")
    blocked: bool = Field(default=False, json_schema_extra=no_default, description="The answer explains why the requested work cannot be completed")


async def lacks_grounds(model, config=None, *, asked: list[str], before: str, answer: str, seen: str, current: Part = "",
                        earlier: Part = "", rules: str = "", noted: str = "") -> Grounds | None:
    """None when the check could not run. earlier, rules, noted: see verify(). They have a room of their own, or long rules would push out what was seen."""
    known = case_file([("Project rules", rules), ("Memory", noted), ("Earlier requests", earlier)], _GLANCE)
    parts = [("Earlier tool calls", seen or "(none)"), ("Previous answer", before), ("Request", "\n".join(asked)), ("Current tool results", current or "(none)"), ("Answer", answer)]
    return await astructured(model, Grounds, [SystemMessage(load_prompt("grounds")), HumanMessage("\n\n".join(filter(None, [known, case_file(parts, _GLANCE)])))], config)
