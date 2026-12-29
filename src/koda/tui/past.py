"""A turn that is over, drawn again from the log of its session: what was said on the way to the answer, a line for the steps in between, and the pictures."""
from __future__ import annotations

from functools import cache, partial
from typing import NamedTuple

from textual.widget import Widget
from textual.widgets import Markdown, Static

from ..artifacts import ArtifactStore
from ..prompts import note_text
from ..session import Session
from ..textfile import tame
from ..tools import ask, todo
from ..transcript import FAILED, Entry, text_of
from ..words import phrase
from .model import ToolStart
from .pictures import Pictures, is_new
from .tool_handler import LOOKS, about, label_of, shown
from .widgets import ExploreStep, ProcessGroup, StepLine, WorkLine, elapsed_text, in_short, line_for, not_run, went_wrong

STOPPED = phrase("step.cut_off")


def finish_step(step: StepLine, run_id: str, output: str, ok: bool) -> None:
    if isinstance(step, ExploreStep):
        step.finish_one(run_id, output, ok)
    else:
        step.finish(output, ok)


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


class Call:
    """A call, and its line only when somebody wants to see it: a session has thousands."""

    def __init__(self, id: str, name: str) -> None:
        self.id, self.name = id, name
        self.runs = False
        self.output, self.ok, self.cut = STOPPED, False, True           # until ends()
        self.line: StepLine | None = None       # the one that was drawn last

    def ends(self, output: str, ok: bool) -> None:
        self.output, self.ok, self.runs, self.cut = output, ok, False, False

    @property
    def labels(self) -> list[str]:
        return [label_of(self.name)]

    @property
    def failures(self) -> int:
        return int(not self.runs and went_wrong(self.output, self.ok))

    @property
    def title(self) -> object:
        """In the words of its line, whether that stands somewhere or not."""
        shown = self.line
        text = drawn([self])[0].title
        self.line = shown
        return text

    def start(self) -> ToolStart:
        raise NotImplementedError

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
            finish_step(self.line, self.id, shown(tame(self.output)), self.ok)


class _Past(Call):
    def __init__(self, number: int, name: str, args: dict, result: Entry | None) -> None:
        super().__init__(str(number), name)
        self._args = args
        if result:
            said, ok = result.data["content"], result.data.get("ok", True)
            self.ends(said if ok or not said.startswith(FAILED) else phrase("tool.error", text=said.removeprefix(FAILED)), ok)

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
    return FAILED + note_text("interrupted")


def _fate(result: Entry | None) -> str:
    """Of a call, see Transcript.tool. "" when it has run to its end."""
    if result is None or result.data["content"] == _cut_before_04():
        return "cut"
    return result.data.get("fate") or ""


def way_of(session: Session, turn: dict) -> Way:
    log = session.transcript.entries
    start = turn.get("request", -1 if "answer" in turn else session.transcript.unfinished)      # koda was killed in it, or another one is at it
    if not 0 <= start < len(log) or log[start].kind != "user" or not turn["task"].startswith(log[start].data["text"]):
        return Way(turn["task"], [], 0)         # a session of an older koda has no log, and one that has lost its end counts its entries anew
    stop = next((n for n in range(start + 1, len(log)) if log[n].kind == "end" or log[n].kind == "note" and log[n].data["note"] == "stopped"), len(log))
    entries, results, reply = log[start + 1:stop], {}, None
    for e in entries:
        if e.kind == "ai":
            reply = e.n
        elif e.kind == "tool":
            results[reply, e.data["call"]] = e          # some servers number the calls of every reply from 0

    files, out, calls, pictured, now, lines = ArtifactStore(session.root, session.id).dir, [], [], {}, _Stretch(log[start].at), 0

    def ends(at: float) -> None:
        nonlocal now, lines
        if now.calls:
            out.append(ProcessGroup.of(now.calls, int(now.ended - now.began), partial(drawn, now.calls)))
            calls.extend(now.calls)
        if pictures := [files / name for name in now.pictures if is_new(name, pictured) and (files / name).is_file()]:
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
                    out.append(not_run(name, call["args"]))
                    continue
                if name == ask.NAME:
                    question_text = str(call["args"].get("question") or "").strip()
                    if not any(later.kind == "user" and later.data["text"].startswith(ask.reply(question_text, "")) for later in entries):       # there it stands with its answer
                        said(question_text, e.at)
                    continue
                if now.lines >= ProcessGroup.FULL:
                    ends(e.at)
                now.add(_Past(len(calls) + len(now.calls), name, result and result.data.get("args") or call["args"], None if fate == "cut" else result))
                if fate != "cut":
                    now.pictures += result.data.get("pictures", ())
                    now.ended = max(now.ended, result.at)
    ends(0)
    if len(out) > 1 and calls:
        took = max((e.at for e in entries if e.kind != "tool" or _fate(e) != "cut"), default=log[start].at) - log[start].at
        out.append(WorkLine(phrase("turn.worked", time=elapsed_text(int(took)), steps=in_short(calls)), [w for w in out if not w.has_class("user-turn")]))
    return Way(log[start].data["text"], out, lines)
