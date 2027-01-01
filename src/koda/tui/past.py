"""A turn that is over, drawn again from the log of its session: what was said on the way to the answer, a line for the steps in between, and the pictures."""
from __future__ import annotations

import os
from abc import ABC, abstractmethod
from functools import cache, partial
from itertools import takewhile
from typing import NamedTuple

from textual.widget import Widget
from textual.widgets import Static

from ..artifacts import ArtifactStore
from ..facts import again
from ..prompts import section
from ..session import Session
from ..textfile import tame
from ..tools import ask, todo
from ..transcript import FAILED, SUMMARY, Entry, answered_calls, text_of
from ..words import phrase
from .model import ToolStart, tamed
from .pictures import Pictures, is_new
from .tool_handler import LOOKS, about, label_of, shown
from .widgets import DiffBlock, doubted_line, ExploreStep, in_short, line_for, Markdown, NotRun, passed_over, ProcessGroup, shrunk_line, StepLine, undone_line, went_wrong, WorkLine

STOPPED = phrase("step.cut_off")


def finish_step(step: StepLine, run_id: str, output: str, ok: bool, diff: str = "", recorded: bool = False) -> None:
    if isinstance(step, ExploreStep):
        step.finish_one(run_id, output, ok)
    else:
        step.finish(output, ok, diff, recorded)


def cut_step(step: StepLine, run_id: str) -> None:
    """A call whose end never came. What it has printed is often why somebody has stopped it."""
    printed = step.printed_by(run_id) if isinstance(step, ExploreStep) else step.printed
    finish_step(step, run_id, f"{STOPPED}\n{printed}".rstrip(), ok=False)
    step.set_state(False)


def question(text: str, added: bool = False) -> Static:
    """What the user has said, in a box of its own color. In the color of the text alone it was lost between long answers.
    added: during the work on another request, which it belongs to."""
    return Static(text, classes="user-turn added" if added else "user-turn", markup=False)


class Way(NamedTuple):
    request: str                # alone, without what was added during the work
    widgets: list[Widget]       # between it and its answer
    lines: int                  # about so many will be drawn


class Call(ABC):
    """A call, and its line only when somebody wants to see it: a session has thousands."""

    recorded = False

    def __init__(self, id: str, name: str) -> None:
        self.id, self.name = id, name
        self.runs = False
        self.output, self.ok, self.diff, self.cut = STOPPED, False, "", True           # until ends()
        self.line: StepLine | None = None       # the one that was drawn last

    def ends(self, output: str, ok: bool, diff: str = "") -> None:
        self.output, self.ok, self.diff, self.runs, self.cut = output, ok, diff, False, False

    @property
    def labels(self) -> list[str]:
        return [label_of(self.name)]

    @property
    def failures(self) -> int:
        return int(not self.runs and went_wrong(self.output, self.ok, self.name))

    @property
    def title(self) -> object:
        """In the words of its line, whether that stands somewhere or not."""
        shown = self.line
        text = drawn([self])[0].title
        self.line = shown
        return text

    @abstractmethod
    def start(self) -> ToolStart:
        """Describe the call without constructing its widget."""

    def draw(self, last: StepLine | None) -> StepLine:
        """last: the line in front of it, which this call may join."""
        self.line = line_for(self.start(), last)
        self.finish()
        return self.line

    def finish(self) -> None:
        """Its end, in the line that stands there."""
        if self.cut and not self.runs:
            cut_step(self.line, self.id)
        elif not self.runs:
            finish_step(self.line, self.id, shown(tame(self.output)), self.ok, tame(self.diff), recorded=self.recorded)


_FAILED = FAILED, section("korean", "failed") + " "       # the second in a log of koda 0.5


class _Past(Call):
    recorded = True

    def __init__(self, number: int, name: str, args: dict, result: Entry | None) -> None:
        super().__init__(str(number), name)
        self._args = args
        if result:
            said, ok = text_of(result.data["content"]), result.data.get("ok", True)
            sign = "" if ok else next(filter(said.startswith, _FAILED), "")
            self.ends(phrase("tool.error", text=said.removeprefix(sign)) if sign else said, ok, result.data.get("diff") or "")

    def start(self) -> ToolStart:
        return ToolStart(self.id, self.name, about(self.name, self._args), shown(str(self._args.get("command") or "")))


def drawn(calls: list[Call]) -> list[StepLine]:
    lines: list[StepLine] = []
    for call in calls:
        line = call.draw(lines[-1] if lines else None)
        if not lines or line is not lines[-1]:
            lines.append(line)
    return lines


class _Stretch:
    """What was done between two things that were said."""

    def __init__(self, began: float) -> None:
        self.began = self.ended = began
        self.calls: list[Call] = []
        self.lines = 0          # of them, about: looks share one
        self.pictures: list[str] = []

    def add(self, call: Call) -> None:
        self.lines += not (self.calls and call.name in LOOKS and self.calls[-1].name in LOOKS)
        self.calls.append(call)


@cache
def _cut_before_04() -> str:
    """What stands in place of the result where nobody has seen the end of a call. A log of koda 0.3 tells it by these words alone."""
    return section("korean", "cut_before_04")


def _fate(result: Entry | None) -> str:
    """Of a call, see Transcript.tool. "" when it has run to its end."""
    if result is None or result.data["content"] == _cut_before_04():
        return "cut"
    return result.data.get("fate") or ""


def _stop(log: list[Entry], start: int) -> int:
    """Where a request ends that has begun there."""
    return next((n for n in range(start + 1, len(log)) if log[n].kind == "end" or log[n].kind == "note" and log[n].data["note"] == "stopped"), len(log))


def _begins(log: list[Entry], start: int, turn: dict) -> bool:
    """Whether a turn has its words there. One of an older koda has no log, and a log that has lost its end counts its entries anew."""
    return 0 <= start < len(log) and log[start].kind == "user" and turn["task"].startswith(log[start].data["text"])


def traces_behind(session: Session, turn: dict) -> list[Widget]:
    """What /undo and /compact have done between a turn and the next one."""
    log, start = session.transcript.entries, turn.get("request", -1)
    if not _begins(log, start, turn):
        return []
    others = {later.get("request") for later in session.turns} | {session.transcript.unfinished}            # words that the session has not kept as a request end nothing
    behind = takewhile(lambda e: e.n not in others, log[_stop(log, start) + 1:])
    return [shrunk_line() if e.kind == SUMMARY else undone_line(tamed(e.data.get("files") or []), tamed(e.data.get("aside") or ""))
            for e in behind if e.kind == SUMMARY or e.kind == "note" and e.data["note"] == "undone"]


def way_of(session: Session, turn: dict) -> Way:
    log = session.transcript.entries
    start = turn.get("request", -1 if "answer" in turn else session.transcript.unfinished)      # koda was killed in it, or another one is at it
    if not _begins(log, start, turn):
        return Way(turn["task"], [], 0)
    entries = log[start + 1:_stop(log, start)]
    results = {(reply.n, call["id"]): result for reply, call, result in answered_calls(entries)}

    files, out, calls, pictured, now, lines = ArtifactStore(session.root, session.id).dir, [], [], {}, _Stretch(log[start].at), 0

    def ends(at: float) -> None:
        nonlocal now, lines
        if now.calls:
            out.append(ProcessGroup.of(now.calls, int(now.ended - now.began), partial(drawn, now.calls)))
            calls.extend(now.calls)
        if pictures := [files / name for name in now.pictures if is_new(name, pictured) and os.path.isfile(files / name)]:
            out.append(Pictures(pictures))
        lines += 2
        now = _Stretch(at)

    def said(words: str, at: float) -> None:
        nonlocal lines
        ends(at)
        out.append(Markdown(tame(words), classes="answer"))
        lines += words.count("\n") + 1

    begun = ""      # the beginning of a remark that the output limit has cut
    for e in entries:
        if e.kind == "user":
            ends(e.at)
            out.append(question(tame(e.data["text"]), added=True))
        elif e.kind == SUMMARY:
            ends(e.at)
            out.append(shrunk_line())
        elif e.kind == "note" and e.data["note"] == "verify":
            if begun.strip():
                said(begun.strip(), e.at)
            ends(e.at)
            out.append(doubted_line(again(e.data.get("why") or "")))
            begun = ""
        elif e.kind == "note" and e.data["note"] not in ("cut", "memo"):
            begun = ""          # koda has sent the reply in front of it back
        elif e.kind == "ai":
            words, begun = begun + text_of(e.data["content"]), ""
            if not e.data["calls"]:
                begun = words
            elif words.strip():
                said(words.strip(), e.at)
            for call in e.data["calls"]:
                name, result = call["name"], results.get((e.n, call["id"]))
                fate = _fate(result)
                if fate == "never" or name == todo.NAME:
                    continue
                if fate == "declined":
                    ends(e.at)
                    out.append(NotRun(name, call["args"]))
                    continue
                if name == ask.NAME:
                    question_text = str(call["args"].get("question") or "").strip()
                    if not any(later.kind == "user" and later.data["text"].startswith(ask.reply(question_text, "")) for later in entries):       # there it stands with its answer
                        said(question_text, e.at)
                        out += [passed_over()] * (fate != "cut")
                    continue
                if now.lines >= ProcessGroup.FULL:
                    ends(e.at)
                past = _Past(len(calls) + len(now.calls), name, result and result.data.get("args") or call["args"], None if fate == "cut" else result)
                if past.diff:
                    ends(result.at)
                    calls.append(past)
                    out.append(DiffBlock(name, past.start().about, tame(past.diff), whole=False))
                    lines += 1
                    continue
                if not now.calls and fate != "cut" and (took := result.data.get("took")) is not None:
                    now.began = now.ended = result.at - took
                now.add(past)
                if fate != "cut":
                    now.pictures += result.data.get("pictures", ())
                    now.ended = max(now.ended, result.at)
    ends(0)
    way = [w for w in out if not w.has_class("user-turn") and not isinstance(w, DiffBlock)]
    if len(way) > 1 and calls:
        out.append(WorkLine(phrase("turn.worked", steps=in_short(calls)), way))
    return Way(log[start].data["text"], out, lines)
