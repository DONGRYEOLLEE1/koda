from __future__ import annotations

import datetime
import re
import time
from collections import Counter
from collections.abc import Callable, Container
from dataclasses import dataclass
from functools import partial
from itertools import groupby
from typing import Protocol

from rich.cells import cell_len
from rich.console import Group, RenderableType
from rich.syntax import Syntax
from rich.text import Text
from textual.app import ComposeResult
from textual.containers import Vertical, VerticalScroll
from textual.content import Content
from textual.events import Click, Key, Paste
from textual.message import Message
from textual.screen import ModalScreen
from textual.widget import Widget
from textual.widgets import Collapsible, Input, OptionList, Static, TextArea
from textual.widgets.option_list import Option, OptionDoesNotExist

from ..config import PROVIDER_PROFILES
from ..mcp import child_log_path
from ..mcpcli import SCOPES
from ..prompts import LANGUAGE, is_section, section
from ..toolnames import EDIT_TOOLS, SHELL_TOOLS
from ..words import language, phrase, said
from .model import DIFF_TOOLS, ToolStart
from .question import A_MOMENT_S, NEWLINE_KEYS, Question, confirmation
from .tool_handler import LOOKS, about, label_of, shown, title_of


class PromptArea(TextArea):
    """The prompt. Enter sends, and it grows with its text."""

    _PICKER_KEYS = ("up", "down", "tab", "enter", "escape")

    @dataclass
    class Submitted(Message):
        value: str
        reply: bool = False         # written while a question was open, so it is the answer to that

    @dataclass
    class PickerNav(Message):
        """A key for the list of paths or commands above the prompt."""

        key: str

    @dataclass
    class Page(Message):
        """Through the conversation, -1 for up and 1 for down."""

        step: int

    # Set by the app.
    picker_open = False         # the keys of the list go to it then
    commands: Container[str] = ()       # koda's own
    question: Question | None = None        # what is asked above. With nothing written here it takes the keys
    _rests_until = 0.0

    def rests(self) -> None:
        """Enter does nothing for a moment."""
        self._rests_until = time.monotonic() + A_MOMENT_S

    def slash_token(self) -> tuple[str, tuple[int, int]] | None:
        """(the command that is being typed, where it begins)."""
        row, col = self.cursor_location
        head = self.document.get_line(0)[:col]
        if row != 0 or not head.startswith("/") or any(c.isspace() for c in head):
            return None
        return head, (0, 0)

    def at_token(self) -> tuple[str, tuple[int, int]] | None:
        """(what stands behind an @ in front of the cursor, where that begins). An @ inside a word is none."""
        row, col = self.cursor_location
        line = self.document.get_line(row)[:col]
        i = line.rfind("@")
        if i < 0 or (i > 0 and not line[i - 1].isspace()):
            return None
        query = line[i + 1:]
        if any(c.isspace() for c in query):
            return None
        return query, (row, i)

    def _answers(self, question: Question, event: Key) -> bool:
        """Whether a key was for the question."""
        key = event.key
        if key == "enter":
            if question.request is None and next(iter(self.text.split()), "") in self.commands:
                return False        # the person asks koda for something else
            if taken := question.takes(self.text, event.time):
                self.clear()
            return taken is not False
        if key in ("pageup", "pagedown"):
            return question.turn_page(-1 if key == "pageup" else 1)
        if self.text or key not in ("up", "down"):
            return False
        question.action_move(-1 if key == "up" else 1)
        return True

    def on_focus(self) -> None:
        if self.question is not None:
            self.question.gets_keys(True)

    def on_blur(self) -> None:
        if self.question is not None:
            self.question.gets_keys(False)

    def complete(self, start: tuple[int, int], text: str) -> None:
        """Puts what was picked in the place of what was typed."""
        self.replace(text, start, self.cursor_location)

    async def _on_key(self, event) -> None:
        if self.picker_open and event.key in self._PICKER_KEYS:
            event.stop()
            event.prevent_default()
            self.post_message(self.PickerNav(event.key))
            return
        if self.question is not None and self._answers(self.question, event):
            event.stop()
            event.prevent_default()
            return
        if event.key == "enter" and event.time < self._rests_until:
            event.stop()
            event.prevent_default()
            return
        if event.key == "enter":
            event.stop()
            event.prevent_default()
            text, reply = self.text, self.question is not None and not self.question.older
            self.clear()        # here and not in the app: keys of the next request can already be waiting
            self.post_message(self.Submitted(text, reply))
            return
        if event.key in NEWLINE_KEYS:
            event.stop()
            event.prevent_default()
            self.insert("\n")
            return
        if event.key in ("pageup", "pagedown") and not self.max_scroll_y:         # it has pages of its own only where not all of its text can be seen
            event.stop()
            event.prevent_default()
            self.post_message(self.Page(-1 if event.key == "pageup" else 1))
            return
        await super()._on_key(event)


MAX_EXPLORE = 32        # looks in one line
_BRIEF_S = 2            # seconds after which the time of a step is shown
_EXIT = re.compile(r"^exit_code=(-?\d+)\n")
_REMARK = "(koda: "     # below an output, for the model


def elapsed_text(secs: int) -> str:
    """47s / 4m 07s / 1h 02m 09s"""
    minutes, secs = divmod(secs, 60)
    hours, minutes = divmod(minutes, 60)
    if hours:
        return f"{hours}h {minutes:02d}m {secs:02d}s"
    return f"{minutes}m {secs:02d}s" if minutes else f"{secs}s"


def _end_of(line: str, width: int) -> str:
    """As much of the end of a line as there are cells for it. width: 0 and less where nobody knows it yet."""
    if width < 2 or cell_len(line) <= width:
        return line
    start, room = len(line), width - 1
    while start and room >= (cells := cell_len(line[start - 1])):
        start, room = start - 1, room - cells
    return f"…{line[start:]}"


def gist(output: str) -> str:
    """An output in one line: its first. A program says at its end how it went, so of a command it is the last, and the exit code goes first when it has failed."""
    m = _EXIT.match(output)
    lines = [" ".join(line.split()) for line in (output[m.end():] if m else output).splitlines() if line.strip()]
    if not m:
        return lines[0] if lines else ""
    last = next((line for line in reversed(lines) if not line.startswith(_REMARK)), "").replace(section("command", "no_output"), phrase("step.no_output"))
    return " · ".join(filter(None, [f"exit_code={m[1]}" if m[1] != "0" else "", last]))


def came_of(tool: str, output: str, ok: bool, about: str = "") -> str:
    """What came of a call, in one line. koda has written its results for the model, so whoever reads another language gets that in words of their own.
    What a file, a program or a server has said stays as it is. about: see ToolStart."""
    line = gist(output)
    if line in ("", phrase("step.cut_off")):
        return line
    if tool in (*SHELL_TOOLS, "job") and ok and not _EXIT.match(output):
        return phrase("came_of.goes_on") if any(is_section(output, "command", name) for name in ("goes_on", "started", "job_runs")) else \
            phrase("came_of.stopped") if is_section(output, "command", "job_stopped") else phrase("came_of.done")
    if language() == LANGUAGE or _EXIT.match(output) or tool.startswith("mcp__") and not is_section(line.partition(": ")[2].partition(": ")[2], "server_gone"):
        return line
    if not ok:
        return phrase("came_of.failed")
    if tool in DIFF_TOOLS and (counts := re.search(r"\(\+(\d+)/-(\d+)\)$", line)):
        return phrase("came_of.edited", path=about, added=counts[1], gone=counts[2])
    if tool == "search_text":
        return phrase("came_of.hits", n=int(re.findall(r"\d+", line.partition("]")[0])[-1]))
    if tool in ("read_file", "list_files"):         # a remark of koda stands in brackets, in place of lines or names
        return phrase("came_of.nothing") if line.startswith("(") and line.endswith(")") else line
    return line if tool == "analyze_image" else phrase("came_of.done")


def _opened(tool: str, output: str, ok: bool) -> str:
    """The output below a step that was opened. Where it is koda that speaks to the model there, whoever reads another language is told so."""
    if not output or _EXIT.match(output):
        return output.replace(section("command", "no_output"), phrase("step.no_output")) or phrase("step.no_output")
    own = language() != LANGUAGE and not output.startswith(phrase("step.cut_off")) and not tool.startswith("mcp__") and (not ok or tool in EDIT_TOOLS)
    return f"{phrase('step.for_the_model', language=phrase(f'lang.{LANGUAGE}'))}\n{output}" if own else output


def went_wrong(output: str, ok: bool) -> bool:
    """With an error, or as a command with another exit code than 0. That is a normal step of the work, so it is counted and not painted red."""
    m = _EXIT.match(output)
    return not ok or bool(m and m.group(1) != "0")


class StepLine(Collapsible):
    """One step: `⏺ title ⎿ first line of what came back`. A click opens the whole output. How it stands is told by the color alone."""

    def __init__(self, title: str, name: str = "", glyph: str = "⏺", command: str = "", about: str = "") -> None:
        """command, about: see ToolStart."""
        self._label, self._command, self.about = title, command, about
        self._tool_name = name      # Textual has a _name of its own
        self._glyph = glyph
        self._summary = ""
        self._began, self._secs = time.monotonic(), 0
        self._output, self._rows = "", 0        # what it has printed until now, and how many lines of that are seen
        self.failed = False
        self._state: bool | None = None
        self._said: tuple[str, bool] | None = None      # what came back, and whether it went well
        self._body = Static(f"$ {command}" if command else phrase("step.running"), markup=False)
        # Textual sets -collapsed when it mounts the widget. Until then the output would count, and the view jump by its height.
        super().__init__(self._body, title="", collapsed=True, collapsed_symbol="", expanded_symbol="", classes="-run -collapsed")
        self._refresh_title()

    @property
    def labels(self) -> list[str]:
        """What was done here, one entry for each call."""
        return [label_of(self._tool_name)]

    @property
    def failures(self) -> int:
        return int(self.failed)

    @property
    def ended(self) -> bool:
        return self._state is not None

    def _refresh_title(self) -> None:
        text = f"{self._glyph} {self._label}"
        if self._summary:
            text += f"  ⎿ {self._summary}"
        elif not self.ended and self._secs:
            text += "\n".join([f" · {elapsed_text(self._secs)}", *(f"  {' ' if n else '⎿'} {line}" for n, line in enumerate(self._newest() if self.collapsed else []))])
        self.title = Content(text)      # brackets in it are no markup

    def _newest(self) -> list[str]:
        """The last lines of what it prints. Of the very last one, which may go on, the end: a row of dots would seem to stand still."""
        lines = [line.rstrip() for line in self._output.splitlines() if line.strip()][-self._rows:]
        return [*lines[:-1], _end_of(lines[-1], self.size.width - 6)] if lines else []

    def tick(self) -> None:
        """While it runs. One that is over in a moment never shows its time."""
        secs = int(time.monotonic() - self._began)
        if not self.ended and secs > max(self._secs, _BRIEF_S - 1):
            self._secs = secs
            self._refresh_title()

    def prints(self, output: str, rows: int, run_id: str = "") -> None:
        """The end of what has come out until now. So many lines of it are seen below the title, and all of it when the step is open. run_id: the call, where several share a line."""
        if self.ended:
            return
        self._output, self._rows, self._secs = output, rows, max(1, int(time.monotonic() - self._began))
        self._refresh_title()
        if not self.collapsed:
            self._show_output()

    def goes_on(self, began: float) -> None:
        """It has been at work since then, and is drawn only now."""
        self._began = began
        self.tick()

    def _show_output(self) -> None:
        self._body.update("\n".join(filter(None, [self._command and f"$ {self._command}", self._output or phrase("step.running")])))

    def _watch_collapsed(self, collapsed: bool) -> None:
        super()._watch_collapsed(collapsed)
        if self._output and not self.ended:
            self._refresh_title()
            self._show_output()

    def scroll_visible(self, *args, **kwargs) -> None:
        """Textual moves the view to the beginning of what was opened. Of a step that runs its end is what somebody wants to see."""
        if self.ended:
            super().scroll_visible(*args, **kwargs)

    @property
    def printed(self) -> str:
        return self._output

    def keeps_its_height(self) -> None:
        """When it ends its last lines go. Whoever reads above it must not be moved by that."""
        self.styles.min_height = self.size.height

    def set_state(self, ok: bool | None) -> None:
        """None: it runs. False: it was cut off."""
        self._state = ok
        self.remove_class("-run", "-ok", "-fail", update=False)
        self.add_class("-run" if ok is None else ("-ok" if ok else "-fail"), update=self.is_attached)        # styles cost more than all the rest of a step that nobody sees

    def again(self) -> Callable[[], StepLine]:
        """Draws it once more. A widget that has left the screen cannot come back."""
        made, said, state = (self._label, self._tool_name, self._glyph, self._command, self.about), self._said, self._state

        def draw() -> StepLine:
            step = StepLine(*made)
            if said:
                step.finish(*said)
            step.set_state(state)
            return step
        return draw

    def finish(self, output: str, ok: bool) -> None:
        self._said = output, ok
        self.set_state(True)
        self.failed = went_wrong(output, ok)
        self._summary = came_of(self._tool_name, output, ok, self.about)
        self._refresh_title()
        body = output.partition("\n")[2]
        if self._tool_name in DIFF_TOOLS and body.startswith("@@"):
            self._body.update(Group(Text(self._summary), _diff(body)))
        else:
            self._body.update((f"$ {self._command}\n" if self._command else "") + _opened(self._tool_name, output, ok))


def _diff(text: str) -> Syntax:
    return Syntax(text, "diff", theme="ansi_dark", word_wrap=False)


class ExploreStep(StepLine):
    """Calls that only look, one after the other in one line. Their outputs stand below in the order of the calls."""

    def __init__(self) -> None:
        self._calls: dict[str, tuple[str, str, str]] = {}       # by the id: (tool, what it is about, command)
        self._outputs: dict[str, tuple[str, bool]] = {}
        self._live: dict[str, str] = {}         # what those that run have printed
        super().__init__(phrase("step.looks"))

    @property
    def labels(self) -> list[str]:
        return [label_of(tool) for tool, *_ in self._calls.values()]

    @property
    def failures(self) -> int:
        return sum(went_wrong(*output) for output in self._outputs.values())

    @property
    def open(self) -> bool:
        """Whether another one may join: there is room, and none of them has failed."""
        return len(self._calls) < MAX_EXPLORE and not self.has_class("-fail")

    def add(self, run_id: str, tool: str, about: str, command: str = "") -> None:
        if self.ended:          # the time of the looks before it is not its own
            self._began, self._secs = time.monotonic(), 0
        self._calls[run_id] = tool, about, command
        self.set_state(None)
        parts = [phrase("step.looks")]
        for same, calls in groupby(self._calls.values(), key=lambda call: call[0]):
            parts.append(f"{label_of(same)} {', '.join(what for _, what, _ in calls)}")
        self._label = " · ".join(parts)
        self._refresh_title()

    def again(self) -> Callable[[], StepLine]:
        calls, outputs, state = self._calls, self._outputs, self._state

        def draw() -> StepLine:
            step = ExploreStep()
            for run_id, call in calls.items():
                step.add(run_id, *call)
            for run_id, output in outputs.items():
                step.finish_one(run_id, *output)
            step.set_state(state)
            return step
        return draw

    def prints(self, output: str, rows: int, run_id: str = "") -> None:
        if run_id in self._calls and run_id not in self._outputs:
            self._live[run_id] = output
            super().prints(output, rows)

    def printed_by(self, run_id: str) -> str:
        return self._live.get(run_id, "")

    def _newest(self) -> list[str]:
        """Of several that print at the same time the last line of each, with its name."""
        lines = {run_id: last for run_id, text in self._live.items() if (last := next((line.rstrip() for line in reversed(text.splitlines()) if line.strip()), ""))}
        if len(lines) < 2:
            self._output = next(iter(self._live.values()), "")
            return super()._newest()
        return [f"{self._calls[run_id][1]}: {line}" for run_id, line in lines.items()][-self._rows:]

    def _show_output(self) -> None:
        parts = []
        for key, (tool, what, command) in self._calls.items():
            body = _opened(tool, *self._outputs[key]) if key in self._outputs else self._live.get(key) or phrase("step.running")
            parts.append(f"--- {title_of(tool, what)}\n" + (f"$ {command}\n" if command else "") + body)
        self._body.update("\n".join(parts))

    def finish_one(self, run_id: str, output: str, ok: bool) -> None:
        self._outputs[run_id] = output, ok
        self._live.pop(run_id, None)
        if len(self._outputs) == len(self._calls):
            self.set_state(True)
        self._refresh_title()
        self._show_output()


def line_for(call: ToolStart, last: StepLine | None) -> StepLine:
    """The line of a call. One that only looks joins the looks right in front of it, everything else has a line of its own."""
    if call.name not in LOOKS:
        return StepLine(title_of(call.name, call.about), call.name, command=call.command, about=call.about)
    line = last if isinstance(last, ExploreStep) and last.open else ExploreStep()
    line.add(call.run_id, call.name, call.about, call.command)
    return line


def not_run(tool: str, args: dict) -> Static:
    """A call that the person did not let run. Its card has gone, and later nobody could see what it was."""
    what = " ".join(shown(str(args.get("command") or "")).split()) or about(tool, args)
    return Static(Content(f"⊘ {title_of(tool, what)}  ⎿ {phrase('step.not_run')}"), classes="not-run")


class ReasoningStep(StepLine):
    """The thoughts of one reply. A click opens all of them."""

    labels = [phrase("step.thought")]

    def __init__(self, text: str) -> None:
        super().__init__(text.strip().partition("\n")[0], glyph="∙")
        self._text = text
        self.set_state(True)
        self._body.update(text)

    def again(self) -> Callable[[], StepLine]:
        return partial(ReasoningStep, self._text)


class Steps(Collapsible):
    """Something that holds steps. Folded, and with newer requests below it, it lets go of them until somebody opens it: each step is four widgets,
    and a day of work left 15,000 of them, 700 MB and twice the work for every piece of an answer."""

    _away: Callable[[], list[StepLine]] | None = None       # draws them while it rests

    def steps(self) -> list[StepLine]:
        return self._away() if self._away else [s for s in self.query_one(Collapsible.Contents).children if isinstance(s, StepLine)]

    async def rest(self) -> None:
        """Not while one of them runs: its end would find nobody."""
        if self.collapsed and not self._away and (steps := self.steps()) and all(step.ended for step in steps):
            drawn = [step.again() for step in steps]
            self._away = lambda: [draw() for draw in drawn]
            await self.query_one(Collapsible.Contents).remove_children(steps)

    def _watch_collapsed(self, collapsed: bool) -> None:
        super()._watch_collapsed(collapsed)
        if self._away and not collapsed:
            drawn, self._away = self._away(), None
            self.query_one(Collapsible.Contents).mount_all(drawn, before=0 if self.query_one(Collapsible.Contents).children else None)


def _in_place(widget: Widget, turn: Callable[[], None]) -> None:
    """Folds something without moving what the reader has clicked on: what is above it gets longer or shorter."""
    place = widget.query_ancestor(VerticalScroll)
    row = lambda: widget.virtual_region.y - place.scroll_offset.y       # its region is that of the last drawing, which knows nothing of a shorter conversation yet
    before = max(row(), 0)      # of a long one that is folded from its middle the title comes into sight

    def back() -> None:
        if moved := row() - before:
            place.scroll_relative(y=moved, animate=False)
    turn()
    widget.call_after_refresh(back)


class DiffBlock(Static):
    """What an edit has changed. It is no step but a result, so it is seen without a click. A long one folds into its title once the answer has been read."""

    SHORT = 12      # lines that never fold. Half of all changes are longer, and those of one request often fill several windows
    BINDINGS = [("enter", "turn", phrase("step.fold"))]

    def __init__(self, title: str, diff: str) -> None:
        self._title, self._lines = title, diff
        self._folds = diff.count("\n") >= self.SHORT
        self._whole = True
        super().__init__(self._drawn(), classes="diff-block", markup=False)
        self.can_focus = self._folds

    def _drawn(self) -> RenderableType:
        title = Text(f"{'▾' if self._whole else '▸'} {self._title}" if self._folds else self._title, style="bold")
        return Group(title, _diff(self._lines)) if self._whole else title

    def show_whole(self, whole: bool) -> None:
        if self._folds and whole != self._whole:
            self._whole = whole
            self.update(self._drawn())

    def action_turn(self) -> None:
        _in_place(self, partial(self.show_whole, not self._whole))

    def on_click(self, event: Click) -> None:
        if event.y == 0 or not self._whole:        # the title. Lines are clicked on to select them
            self.action_turn()


class Step(Protocol):
    """What the line of a group tells of the steps in it: StepLine, and what past.py knows of one that nobody has asked to see."""

    title: object
    labels: list[str]
    failures: int


def in_short(steps: list[Step]) -> str:
    """What was done in these steps: `읽기 6 · 검색 2 · 명령 10 · 실패 1`. Thoughts count when there is nothing else."""
    acts = [s for s in steps if not isinstance(s, ReasoningStep)] or steps
    done = [*Counter(what for s in acts for what in s.labels).items(), (phrase("step.failed"), sum(s.failures for s in acts))]
    return " · ".join(f"{what} {n}" for what, n in done if n)


class ProcessGroup(Steps):
    """The steps between two things the agent says. Open while they run, then one line that says what was done."""

    FULL = 40       # steps. Each one more has the whole open group laid out again: after 400 calls the screen stood still for 0.7 s at every call

    def __init__(self) -> None:
        self._t0 = time.monotonic()
        self._added = 0
        self._folding = self.told = False
        self.last: StepLine | None = None
        super().__init__(title=phrase("step.group_running"), collapsed=False, collapsed_symbol="▸", expanded_symbol="▾")

    @property
    def full(self) -> bool:
        return self._added >= self.FULL

    async def add(self, step: StepLine) -> None:
        self._added += 1
        self.last = step
        await self.query_one(Collapsible.Contents).mount(step)

    @classmethod
    def of(cls, steps: list[Step], secs: int, draw: Callable[[], list[StepLine]]) -> ProcessGroup:
        """One that is over. Nothing but its line is drawn until somebody opens it."""
        group = cls()
        group._tell(steps, secs)
        group._away = draw
        return group

    def sums_up(self, steps: list[Step], secs: int) -> None:
        acts = [s for s in steps if not isinstance(s, ReasoningStep)]
        done = str(acts[0].title) if len(acts) == 1 and len(acts[0].labels) == 1 else in_short(steps)        # a single one says more by itself
        self.title = Content(f"{done} · {elapsed_text(secs)}")

    def _tell(self, steps: list[Step], secs: int) -> None:
        self.sums_up(steps, secs)
        self.told = self.collapsed = True

    def summarize(self) -> None:
        """Folds the group, once: whoever opens it again wants to read it."""
        if not self.told:
            for step in self.steps():
                step.styles.min_height = None
            self._folding = not self.collapsed
            self._tell(self.steps(), int(time.monotonic() - self._t0))

    def scroll_visible(self, *args, **kwargs) -> None:
        """Textual moves the view to what was opened or folded. At the end of a turn it is koda that folds, and the user wants to see the answer."""
        if not self._folding:
            super().scroll_visible(*args, **kwargs)
        self._folding = False


class WorkLine(Static):
    """Stands between all a turn did on its way and the answer, which looks like the words before it, and says how much that was. A click folds it away.
    What was changed stays."""

    can_focus = True
    BINDINGS = [("enter", "turn", phrase("step.fold"))]

    def __init__(self, text: str, way: list) -> None:
        self._says, self._way = text, way
        self.by_hand = False        # somebody has opened or folded it, and it stays that way
        super().__init__(f"▾ {text}", classes="work-line", markup=False)

    def show_way(self, shown: bool) -> None:
        for w in self._way:
            w.display = shown
        self.update(f"{'▾' if shown else '▸'} {self._says}")

    def action_turn(self) -> None:
        self.by_hand = True
        _in_place(self, partial(self.show_way, not (self._way and self._way[0].display)))

    def on_click(self) -> None:
        self.action_turn()


def todo_text(todos: list[dict], rows: int = 6) -> Text:
    """The list for the screen: around what is being done when it is longer than there is room for."""
    now = next((i for i, t in enumerate(todos) if t["status"] != "completed"), len(todos))
    first = max(0, min(now - 2, len(todos) - rows))
    out = Text(phrase("todo.title", done=sum(t["status"] == "completed" for t in todos), all=len(todos)), style="bold")
    for t in todos[first:first + rows]:
        mark, style = {"completed": ("✓", "dim"), "in_progress": ("▸", "bold")}.get(t["status"], ("○", ""))
        out.append(f"\n {mark} {' '.join(t['content'].split())}", style=style)
    if len(todos) > rows:
        out.append(f"\n   {phrase('todo.more', n=len(todos) - rows)}", style="dim")
    return out


_STATUS = {
    "connecting": ("⋯", "dim", phrase("mcp.window.connecting")),
    "ok": ("✔", "green", phrase("mcp.window.connected")),
    "fail": ("✘", "red", phrase("mcp.window.failed")),
    "off": ("⊘", "dim", phrase("mcp.window.off")),
}


def _server_state(server, connecting: bool) -> str:
    if not server.enabled:
        return "off"
    if connecting:
        return "connecting"
    return "fail" if server.error else "ok"


class McpScreen(ModalScreen[None]):
    """The servers, and below them the tools of the one that is highlighted."""

    BINDINGS = [
        ("escape", "close", phrase("window.close")),
        ("a", "add", phrase("mcp.window.add")),
        ("x", "delete", phrase("mcp.window.delete")),
        ("r", "reconnect", phrase("mcp.window.reconnect")),
        ("d", "toggle", phrase("mcp.window.toggle")),
        ("A", "persist", phrase("mcp.window.persist")),
    ]

    def __init__(self, servers: list, dirs: list, connecting: bool, on_toggle, on_reconnect, on_add, on_delete, on_persist) -> None:
        super().__init__()
        self._servers = servers
        self._dirs = dirs
        self._connecting = connecting
        self._on_toggle = on_toggle
        self._on_reconnect = on_reconnect
        self._on_add = on_add
        self._on_delete = on_delete
        self._on_persist = on_persist
        self._selected = servers[0].name if servers else None

    def _row(self, s) -> Text:
        glyph, style, label = _STATUS[_server_state(s, self._connecting)]
        t = Text()
        t.append(f"{glyph} ", style=f"bold {style}")
        t.append(f"{s.name:<14}", style="bold")
        t.append(f" {label:<{max(4, *(len(name) for *_, name in _STATUS.values()))}} ", style=style)
        t.append(f" {SCOPES[s.scope]} · {s.transport} ", style="dim")
        t.append(f" {phrase('mcp.window.tools', n=len(s.tools))}" if not s.error else f" {said(s.error)[:50]}", style="dim" if not s.error else "red")
        return t

    def _detail(self, s) -> str:
        lines = [f"{s.target}"]
        if s.error:
            lines.append(phrase("mcp.window.error", error=s.error))
        if s.error and s.transport == "stdio":
            lines.append(phrase("mcp.window.log", path=child_log_path(s.conn.get("cwd"))))
        for t in s.tools:
            desc = next(iter((getattr(t, "description", "") or "").strip().splitlines()), "")[:70]
            lines.append(f"  · {t.name}" + (f"  {desc}" if desc else ""))
        return "\n".join(lines) or phrase("mcp.window.no_tools")

    def compose(self) -> ComposeResult:
        with Vertical(id="mcp_dialog"):
            yield Static(phrase("mcp.window.title"), id="mcp_title", markup=False)
            yield OptionList(id="mcp_list")
            yield Static("", id="mcp_detail", markup=False)
            yield Static(phrase("mcp.window.folders", folders=" · ".join(str(d) for d in self._dirs)), id="mcp_dirs", markup=False)

    def on_mount(self) -> None:
        self.refresh_servers(self._connecting)

    def _current(self):
        return next((s for s in self._servers if s.name == self._selected), None)

    def refresh_servers(self, connecting: bool = False, servers: list | None = None) -> None:
        """servers: when one was added or deleted."""
        self._connecting = connecting
        if servers is not None:
            self._servers = servers
            if self._selected not in [s.name for s in servers]:
                self._selected = servers[0].name if servers else None
        lst = self.query_one("#mcp_list", OptionList)
        lst.display = bool(self._servers)       # it can be empty at first: while koda still connects, or before the first server is added
        lst.clear_options()
        if not self._servers:
            self.query_one("#mcp_detail", Static).update(phrase("mcp.window.all_connecting" if connecting else "mcp.window.none"))
            return
        lst.add_options([Option(self._row(s), id=s.name) for s in self._servers])
        names = [s.name for s in self._servers]
        lst.highlighted = names.index(self._selected) if self._selected in names else 0
        if self.focused is None:
            lst.focus()
        self._show_detail()

    def _show_detail(self) -> None:
        s = self._current()
        self.query_one("#mcp_detail", Static).update(self._detail(s) if s else "")

    def on_option_list_option_highlighted(self, event: OptionList.OptionHighlighted) -> None:
        self._selected = event.option.id
        self._show_detail()

    def action_close(self) -> None:
        self.dismiss(None)

    def action_toggle(self) -> None:
        if (s := self._current()) is not None:
            self._on_toggle(s)
            self.refresh_servers(self._connecting)

    def action_reconnect(self) -> None:
        if (s := self._current()) is not None:
            self._on_reconnect(s)

    def action_add(self) -> None:
        self._on_add()

    def action_delete(self) -> None:
        s = self._current()
        if s is None or self.query(Question):
            return

        dialog = self.query_one("#mcp_dialog")

        def answered(yes) -> None:
            dialog.remove_class("-asks")
            self.query_one("#mcp_list").focus()
            if yes:
                self._on_delete(s)

        question = confirmation(phrase("mcp.window.delete_title"), phrase("mcp.window.delete_what", server=s.name), phrase("mcp.window.delete"), answered)
        question.can_focus = True
        dialog.add_class("-asks")       # the tools of a server alone can fill the window
        dialog.mount(question)
        self.call_after_refresh(question.focus)

    def action_persist(self) -> None:
        if (s := self._current()) is not None:
            self._on_persist(s)


class _AnyLines(Input):
    """Takes all lines that are pasted, and not the first alone."""

    def _on_paste(self, event: Paste) -> None:
        event.text = " ".join(event.text.splitlines())


class McpAddScreen(ModalScreen[tuple | None]):
    """(what the documentation of a server gives, the name it shall have)"""

    BINDINGS = [("escape", "cancel", phrase("window.cancel"))]

    def compose(self) -> ComposeResult:
        with Vertical(id="mcp_add_dialog"):
            yield Static(phrase("mcp.window.add_title"), id="mcp_add_title", markup=False)
            yield Static(phrase("mcp.window.add_hint"), id="mcp_add_hint", markup=False)
            yield _AnyLines(placeholder='https://mcp.exa.ai/mcp  ·  npx @playwright/mcp@latest  ·  {"mcpServers":{…}}', id="mcp_add_input")
            yield Input(placeholder=phrase("mcp.window.name"), id="mcp_add_name")

    def on_mount(self) -> None:
        self.query_one("#mcp_add_input", Input).focus()

    def on_input_submitted(self) -> None:
        text, name = (self.query_one(f"#mcp_add_{field}", Input) for field in ("input", "name"))
        given = text.value.strip()
        if given and not given.startswith("{") and not name.value.strip():
            name.focus()
        else:
            self.dismiss((given, name.value.strip()) if given else None)

    def action_cancel(self) -> None:
        self.dismiss(None)


class ModelScreen(ModalScreen[dict | None]):
    """/model without a name: first the provider, then name, address and key one after the other."""

    BINDINGS = [("escape", "back", phrase("window.back"))]

    def __init__(self, settings) -> None:
        super().__init__()
        self._st = settings
        self._provider = ""

    def compose(self) -> ComposeResult:
        with Vertical(id="model_dialog"):
            yield Static(phrase("model.title"), id="model_title", markup=False)
            yield OptionList(*(Option(self._row(name), id=name) for name in ("local", *PROVIDER_PROFILES)), id="model_providers")
            with Vertical(id="model_form"):
                yield Static("", id="model_form_title", markup=False)
                yield Input(placeholder=phrase("model.name"), id="m_name")
                yield Input(placeholder="base_url", id="m_url")
                yield Input(placeholder=phrase("model.api_key"), id="m_key", password=True)
                yield Static(phrase("model.form_keys"), id="model_hint", markup=False)

    def _row(self, provider: str) -> Text:
        model, url = self._defaults(provider)
        t = Text(f"{provider:<11}", style="bold")
        t.append(url, style="dim")
        if model:
            t.append(f"   {phrase('model.now', model=model)}", style="dim")
        return t

    def on_mount(self) -> None:
        self.query_one("#model_form").display = False
        self.query_one("#model_providers", OptionList).highlighted = 0

    def _defaults(self, provider: str) -> tuple[str, str]:
        """(model, address) as they are set now. No model for a provider that is not in use."""
        st = self._st
        if provider == "local":
            return st.local_model, st.local_base_url
        if st.primary != "local" and st.cloud == provider:
            return st.model, st.base_url
        return "", PROVIDER_PROFILES[provider]["base_url"]

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        self._provider = str(event.option.id)
        name, url = self._defaults(self._provider)
        self.query_one("#model_form_title", Static).update(phrase("model.settings", provider=self._provider))
        self.query_one("#m_name", Input).value = name
        self.query_one("#m_url", Input).value = url
        self.query_one("#m_key", Input).value = ""
        self.query_one("#model_providers").display = False
        self.query_one("#model_form").display = True
        self.query_one("#m_name", Input).focus()

    def on_input_submitted(self, event: Input.Submitted) -> None:
        if event.input.id != "m_key":
            self.focus_next()
            return
        name = self.query_one("#m_name", Input).value.strip()
        if not name:
            self.query_one("#m_name", Input).focus()
            return
        self.dismiss({"provider": self._provider, "model": name,
                      "base_url": self.query_one("#m_url", Input).value.strip(),
                      "api_key": self.query_one("#m_key", Input).value.strip()})

    def action_back(self) -> None:
        if self.query_one("#model_form").display:
            self.query_one("#model_form").display = False
            self.query_one("#model_providers").display = True
            self.query_one("#model_providers", OptionList).focus()
        else:
            self.dismiss(None)


class InfoScreen(ModalScreen[None]):
    """Something to read, such as /status and /context."""

    BINDINGS = [("escape", "close", phrase("window.close"))]

    def __init__(self, title: str, body: RenderableType) -> None:
        super().__init__()
        self._title = title
        self._body = body

    def compose(self) -> ComposeResult:
        with Vertical(id="info_dialog"):
            yield Static(self._title, id="info_title", markup=False)
            with VerticalScroll(id="info_scroll"):       # /status alone is longer than a window of 24 lines
                yield Static(self._body, id="info_body", markup=False)

    def action_close(self) -> None:
        self.dismiss(None)


def _ago(ts: float) -> str:
    d = int(time.time() - ts)
    if d < 60:
        return phrase("ago.now")
    if d < 3600:
        return phrase("ago.minutes", n=d // 60)
    if d < 86400:
        return phrase("ago.hours", n=d // 3600)
    if d < 2 * 86400:
        return phrase("ago.yesterday")
    return datetime.datetime.fromtimestamp(ts).strftime("%m-%d")


class SessionPanel(Vertical):
    """The sessions of the workspace, with the state of each that is open."""

    BINDINGS = [("n", "new_session", phrase("session.new")), ("d", "delete_session", phrase("session.delete"))]

    @dataclass
    class Resume(Message):
        session_id: str

    class New(Message):
        pass

    @dataclass
    class Delete(Message):
        session_id: str

    def __init__(self, workspace: str, **kwargs) -> None:
        super().__init__(**kwargs)
        self._workspace = workspace
        self._drawn: dict[str, tuple] = {}      # what each row was drawn from, so that a tick draws only what has changed

    def compose(self) -> ComposeResult:
        yield Static(f"📁 {self._workspace}", id="sp_title", markup=False)
        yield OptionList(id="sp_list")
        yield Static(phrase("session.keys"), id="sp_hint", markup=False)

    _GLYPH = {
        "running": ("", "bold cyan"),           # the spinner
        "approval": ("◐ ", "bold yellow"),
        "failed": ("✕ ", "bold red"),
        "current": ("● ", "bold green"),
        "idle": ("○ ", "dim"),
    }

    @staticmethod
    def _key(s: dict, current: bool, state: str, spin: str) -> tuple:
        return (s.get("title"), s.get("first_task"), s.get("branch"), s.get("answered"), current, state,
                spin if state == "running" else "")

    @classmethod
    def _row(cls, s: dict, current: bool, state: str, spin: str) -> Text:
        """Two lines. What is too long for the panel is cut at the end, so the time stands in front of the branch."""
        glyph, style = cls._GLYPH["current" if current and state == "idle" else state]
        t = Text()
        t.append(f"{spin} " if state == "running" else glyph, style=style)
        t.append(s.get("title") or " ".join((s.get("first_task") or "").split()) or phrase("session.untitled"), style="bold" if current else "")
        if state == "running":
            t.append(f"\n  {phrase('session.answering')}", style="yellow")
            return t
        if state == "approval":
            t.append(f"\n  {phrase('session.waits')}", style="bold yellow")
            return t
        t.append("\n  ")
        if state == "failed":
            t.append(f"{phrase('session.failed')} · ", style="bold red")
        t.append(_ago(s["answered"]) if s.get("answered") else phrase("session.empty"), style="dim")
        if s.get("branch"):
            t.append(f" · ⎇ {s['branch']}", style="dim")
        return t

    def refresh_sessions(self, rows: list[dict], current_id: str, states: dict, spin: str) -> None:
        """Draws the list anew. Whoever is at work in it keeps their place, otherwise the session on the screen is highlighted."""
        lst = self.query_one("#sp_list", OptionList)
        keep = None
        if lst.has_focus and lst.highlighted is not None and lst.option_count:
            keep = str(lst.get_option_at_index(lst.highlighted).id)
        self._drawn = {}
        options = []
        for s in rows:
            state = states.get(s["id"], "idle")
            self._drawn[s["id"]] = self._key(s, s["id"] == current_id, state, spin)
            options.append(Option(self._row(s, s["id"] == current_id, state, spin), id=s["id"]))
        lst.clear_options()
        lst.add_options(options)
        ids = [s["id"] for s in rows]
        target = keep if keep in ids else current_id
        if target in ids:
            lst.highlighted = ids.index(target)

    def set_states(self, rows: list[dict], current_id: str, states: dict, spin: str) -> None:
        """Only the rows of the open sessions, so that the list stands still."""
        lst = self.query_one("#sp_list", OptionList)
        for s in rows:
            state = states.get(s["id"], "idle")
            key = self._key(s, s["id"] == current_id, state, spin)
            if self._drawn.get(s["id"]) == key:
                continue
            try:
                lst.replace_option_prompt(s["id"], self._row(s, s["id"] == current_id, state, spin))
            except OptionDoesNotExist:      # refresh_sessions() will draw it
                continue
            self._drawn[s["id"]] = key

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        event.stop()
        self.post_message(self.Resume(str(event.option.id)))

    def action_new_session(self) -> None:
        self.post_message(self.New())

    def action_delete_session(self) -> None:
        lst = self.query_one("#sp_list", OptionList)
        if lst.highlighted is not None:
            self.post_message(self.Delete(str(lst.get_option_at_index(lst.highlighted).id)))


class SessionPicker(ModalScreen[str | None]):
    """/resume without an id."""

    BINDINGS = [("escape", "cancel", phrase("window.close"))]

    def __init__(self, sessions: list[dict]) -> None:
        super().__init__()
        self._sessions = sessions

    @staticmethod
    def _label(s: dict) -> Text:
        first = s.get("title") or " ".join(s["first_task"].split())[:60] or phrase("session.no_request")
        t = Text()
        t.append(first, style="bold")
        t.append(f"  {_ago(s['updated'])}", style="dim")
        t.append(f"  {s['id']} · {phrase('session.turns', n=s['turns'])}", style="dim")
        return t

    def compose(self) -> ComposeResult:
        with Vertical(id="session_dialog"):
            yield Static(phrase("session.pick"), id="session_title", markup=False)
            yield OptionList(*(Option(self._label(s), id=s["id"]) for s in self._sessions), id="session_list")

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        self.dismiss(event.option.id)

    def action_cancel(self) -> None:
        self.dismiss(None)
