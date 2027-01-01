from __future__ import annotations

import datetime
import re
import time
from collections import Counter
from collections.abc import Callable, Container, Sequence
from dataclasses import dataclass
from functools import partial
from itertools import groupby
from math import inf
from typing import Protocol

from markdown_it import MarkdownIt
from pygments.token import Token
from rich.cells import cell_len, set_cell_size
from rich.console import Console, ConsoleOptions, Group, RenderableType, RenderResult
from rich.segment import Segment
from rich.style import Style
from rich.text import Text
from textual import widgets
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Vertical, VerticalScroll
from textual.content import Content
from textual.events import Click, Focus, Key, Paste
from textual.highlight import HighlightTheme
from textual.message import Message
from textual.screen import ModalScreen
from textual.selection import Selection
from textual.strip import Strip
from textual.widget import Widget
from textual.widgets import Collapsible, Input, OptionList, Static, TextArea, _collapsible
from textual.widgets.markdown import MarkdownFence
from textual.widgets.option_list import Option, OptionDoesNotExist

from .. import __version__
from ..config import PROVIDER_PROFILES
from ..facts import again, names
from ..mcp import child_log_path
from ..mcpcli import SCOPES
from ..notes import SUB_AGENTS
from ..proc import exit_code, was_running
from ..prompts import LANGUAGE, is_section, section
from ..session import Session
from ..textfile import tame, visible
from ..toolnames import DELETE_TOOLS, EDIT_TOOLS, SHELL_TOOLS
from ..tools.undo import partial_undo
from ..words import language, phrase, said
from .colors import QUIET
from .diff import Diff, DiffView, chosen_ground
from .model import ToolStart
from .question import A_MOMENT_S, DELETES, NEWLINE_KEYS, Question, confirmation
from .tool_handler import LOOKS, about, changed, edit_label, end_of, from_home, label_of, shown, title_of


class _Code(MarkdownFence):
    DEFAULT_CSS = "_Code > Label { width: 100%; }"          # folds long lines. Textual cuts them, and shows the rest only to who turns a wheel with Shift held

    """A block that names no language has no colors. Textual would guess, and take the output of a program for Markdown: a line of dashes made a heading of the one above it."""

    def __init__(self, markdown: Markdown, token, code: str) -> None:
        super().__init__(markdown, token if token.info else token.copy(info="text"), code)

    @classmethod
    def highlight(cls, *args, **colors) -> Content:
        """Without the red of what a lexer cannot read. An answer shows pieces of code, and `...` in one is no error."""
        painted = super().highlight(*args, **colors)
        return Content(painted.plain, [span for span in painted.spans if span.style != HighlightTheme.STYLES[Token.Error]])


def _parser() -> MarkdownIt:
    """Without a guess at what is an address: `store.py` is a file, and not a host in Paraguay."""
    parser = MarkdownIt("gfm-like")
    parser.linkify.set({"fuzzy_link": False, "fuzzy_email": False})
    return parser


class Markdown(widgets.Markdown):
    BLOCKS = {**widgets.Markdown.BLOCKS, "fence": _Code, "code_block": _Code}

    def __init__(self, text: str | None = None, **more) -> None:
        super().__init__(text, parser_factory=_parser, **more)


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
        """Through the conversation, -1 for a page up and 1 for one down, and to its beginning or its end."""

        step: float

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
        if event.is_printable:
            if question.picks(event.character, self.text, event.time):
                self.clear()
                return True
            if typed := question.typed():
                self.insert(typed)
            return False
        if self.text or key not in ("up", "down", *DELETES):
            return False
        if key in DELETES:
            question.takes_back(key)
        else:
            question.action_move(-1 if key == "up" else 1)
        return True

    def on_focus(self, event: Focus) -> None:
        if self.question is not None:
            self.question.gets_keys(True, by_a_key=not event.from_app_focus)

    def on_blur(self) -> None:
        if self.question is not None:
            self.question.gets_keys(False)

    def complete(self, start: tuple[int, int], text: str) -> None:
        """Puts what was picked in the place of what was typed."""
        self.replace(text, start, self.cursor_location)

    def _on_paste(self, event: Paste) -> None:
        if self.question is not None and (typed := self.question.typed()):
            self.insert(typed)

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
        if event.key in ("ctrl+home", "ctrl+end") or event.key in ("home", "end") and not self.text:
            event.stop()
            event.prevent_default()
            self.post_message(self.Page(-inf if event.key.endswith("home") else inf))
            return
        await super()._on_key(event)


MAX_EXPLORE = 32        # looks in one line
_NAMED = 6              # files in the line of an undo
_BRIEF_S = 2            # seconds after which the time of a step is shown
_REMARK = "(koda: "     # below an output, for the model


def elapsed_text(secs: int) -> str:
    """47s / 4m 07s / 1h 02m 09s"""
    minutes, secs = divmod(secs, 60)
    hours, minutes = divmod(minutes, 60)
    if hours:
        return f"{hours}h {minutes:02d}m {secs:02d}s"
    return f"{minutes}m {secs:02d}s" if minutes else f"{secs}s"


def gist(output: str, tool: str = "run_command") -> str:
    """An output in one line: its first. A program says at its end how it went, so of a command it is the last that says something, and the exit code goes first when it has failed."""
    code = exit_code(tool, output)
    body = output if code is None else output.partition("\n")[2]
    lines = [" ".join(line.split()) for line in body.splitlines() if line.strip()]
    if code is None:
        return lines[0] if lines else ""
    lines = [line for line in lines if not line.startswith(_REMARK)]
    last = next((line for line in reversed(lines) if any(map(str.isalnum, line))), lines[-1] if lines else "").replace(section("command", "no_output"), phrase("step.no_output"))
    return " · ".join(filter(None, [f"exit_code={code}" if code or not last else "", last]))


def _by_a_server(tool: str, text: str) -> bool:
    """Whether a server has said this, and not koda of a server that is gone."""
    return tool.startswith("mcp__") and not is_section(text.partition(": ")[2].partition(": ")[2], "server_gone")


def came_of(tool: str, output: str, ok: bool, diff: str = "", recorded: bool = False) -> str:
    """What came of a call, in one line. koda has written its results for the model, so whoever reads another language gets that in words of their own.
    What a file, a program or a server has said stays as it is. diff: see ToolEnd."""
    line = gist(output, tool if ok else "")
    if tool in EDIT_TOOLS and ok:
        return changed(diff) or phrase("came_of.done")
    if line in ("", phrase("step.cut_off")):
        return line
    if ok and (tool in SHELL_TOOLS or tool == "job"):
        if exit_code(tool, output) is not None:
            return line
        if was_running(tool, output):
            return phrase("came_of.was_running" if recorded else "came_of.goes_on")
        if tool == "job":
            return phrase("came_of.stopped") if is_section(output, "command", "job_stopped") else phrase("came_of.done")
        return phrase("came_of.unknown_exit")
    if _by_a_server(tool, line):
        return line
    if not ok:
        return _why_not(output.removeprefix(phrase("tool.error", text="")))
    if language() == LANGUAGE:
        return line
    if tool == "search_text":
        return phrase("came_of.hits", n=int(re.findall(r"\d+", line.partition("]")[0])[-1]))
    if tool in ("read_file", "list_files"):         # a remark of koda stands in brackets, in place of lines or names
        return phrase("came_of.nothing") if line.startswith("(") and line.endswith(")") else line
    if tool == "screen_diff":
        found = re.match(r"Equal\b|Differences: (\d+)", line)
        return line if not found else phrase("came_of.differs", n=int(found[1])) if found[1] else phrase("came_of.equal")       # an old log says it in Korean
    return line if tool in ("analyze_image", *SUB_AGENTS) else phrase("came_of.done")


# Sections of prompts/files.md by the entry in [came_of.not_done].
_NOT_DONE = {"none": "no_file", "folder": "folder", "device": "no_text", "no_text": "no_text", "no_text_to_change": "no_text", "encoding": "encoding", "in_git": "kept", "in_koda": "kept", "root": "kept", "not_seen": "not_seen",
             "changed_since": "changed_since", "changed_while_asked": "changed_since", "no_match": "no_place", "edits_no_match": "no_place", "patch_anchor": "no_place", "matches": "many_places", "edits_matches": "many_places"}


def _why_not(said: str) -> str:
    """What koda says of a call that has failed tells the model what to do next."""
    if is_section(said, "command", "stopped"):
        return phrase("came_of.took_too_long")
    why = next((words for name, words in _NOT_DONE.items() if is_section(said, "files", name)), "")
    return " · ".join(filter(None, [phrase("came_of.failed"), why and phrase(f"came_of.not_done.{why}")]))


_FROM_ELSEWHERE = LOOKS | {"analyze_image", "read_artifact", "recall", "skill", *SUB_AGENTS}         # what these give back a file, a model or the conversation has said


def _opened(tool: str, output: str, ok: bool) -> str:
    """The output below a step that was opened. Where it is koda that speaks to the model there, that is said."""
    if not output or exit_code(tool, output) is not None:
        return output.replace(section("command", "no_output"), phrase("step.no_output")) or phrase("step.no_output")
    if output.startswith(phrase("step.cut_off")) or _by_a_server(tool, output) or ok and (tool in _FROM_ELSEWHERE or language() == LANGUAGE):
        return output
    return f"{phrase('step.for_the_model')}\n{output}"


def went_wrong(output: str, ok: bool, tool: str = "run_command") -> bool:
    """With an error, or as a command with another exit code than 0. That is a normal step of the work, so it is counted and not painted red."""
    return not ok or bool(exit_code(tool, output))


_CAME = "  ⎿ "          # between what a step was about and what came of it


def _with_its_end(line: Content, width: int) -> Content:
    """Of one line that is longer than its place: how it ended is what somebody looks for who scrolls back, so what it was about gives way, and of a path the folders."""
    about, sign, came = line.plain.rpartition(_CAME)
    room = max(width * 2 // 5, width - cell_len(sign + came))
    if not sign or width < 1 or "\n" in line.plain or cell_len(about) <= room:
        return line
    does, dot, what = about.rpartition(" · ")
    short = f"{does}{dot}{end_of(what, max(8, room - cell_len(does + dot)))}" if "/" in what and " " not in what else f"{set_cell_size(about, room - 1).rstrip()}…"
    return Content(f"{short}{sign}{came}")


class CollapsibleTitle(_collapsible.CollapsibleTitle):
    """Of a step, and of several."""

    def render(self) -> Content:
        return _with_its_end(self.visual, self.content_size.width)

    @classmethod
    def of(cls, line: Collapsible) -> None:
        """In place of the title that Textual has given it, which cuts a long line at its end."""
        old = line._title
        line._title = cls(label=old.label, collapsed_symbol=old.collapsed_symbol, expanded_symbol=old.expanded_symbol, collapsed=old.collapsed)


class StepLine(Collapsible):
    """One step: `⏺ title ⎿ first line of what came back`. A click opens the whole output. How it stands is told by the color alone."""

    def __init__(self, title: str, name: str = "", glyph: str = "⏺", command: str = "") -> None:
        """command: see ToolStart."""
        self._label, self._command = title, command
        self._tool_name = name      # Textual has a _name of its own
        self._glyph = glyph
        self._summary = ""
        self.path = ""              # of the file an edit is at
        self._began, self._secs = time.monotonic(), 0
        self._output, self._rows = "", 0        # what it has printed until now, and how many lines of that are seen
        self.failed = False
        self._state: bool | None = None
        self._said: tuple[str, bool, str, bool] | None = None      # arguments for drawing the same step again
        self._body = DiffView(f"$ {command}" if command else phrase("step.running"), markup=False)
        # Textual sets -collapsed when it mounts the widget. Until then the output would count, and the view jump by its height.
        super().__init__(self._body, title="", collapsed=True, collapsed_symbol="", expanded_symbol="", classes="-run -collapsed")
        CollapsibleTitle.of(self)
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
            text += f"{_CAME}{self._summary}"
        elif not self.ended and self._secs:
            text += "\n".join([f" · {elapsed_text(self._secs)}", *(f"  {' ' if n else '⎿'} {line}" for n, line in enumerate(self._newest() if self.collapsed else []))])
        self.title = Content(text)      # brackets in it are no markup
        self._title._layout_updates += 1            # Textual 8.2 counts two changes in a row as one, and could go on with the height it has measured between them

    def _newest(self) -> list[str]:
        """The last lines of what it prints. Of the very last one, which may go on, the end: a row of dots would seem to stand still."""
        lines = [line.rstrip() for line in self._output.splitlines() if line.strip()][-self._rows:]
        return [*lines[:-1], end_of(lines[-1], self.size.width - 6)] if lines else []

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
        made, said, state = (self._label, self._tool_name, self._glyph, self._command), self._said, self._state

        def draw() -> StepLine:
            step = StepLine(*made)
            if said:
                step.finish(*said)
            step.set_state(state)
            return step
        return draw

    def finish(self, output: str, ok: bool, diff: str = "", recorded: bool = False) -> None:
        self._said = output, ok, diff, recorded
        self.set_state(True)
        self.failed = went_wrong(output, ok, self._tool_name)
        self._summary = came_of(self._tool_name, output, ok, diff, recorded)
        self._refresh_title()
        self._body.update(Diff(diff, self) if diff else (f"$ {self._command}\n" if self._command else "") + _opened(self._tool_name, output, ok))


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
        return sum(went_wrong(*output, self._calls[key][0]) for key, output in self._outputs.items())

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
            parts.append(" ".join(filter(None, [label_of(same), ", ".join(filter(None, (what for _, what, _ in calls)))])))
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
        line = StepLine(title_of(call.name, call.about), call.name, command=call.command)
        line.path = call.about
        return line
    line = last if isinstance(last, ExploreStep) and last.open else ExploreStep()
    line.add(call.run_id, call.name, call.about, call.command)
    return line


class NotRun(Static):
    """A call that the person did not let run. Its card has gone, and later nobody could see what it was."""

    def __init__(self, tool: str, args: dict) -> None:
        what = " ".join(visible(shown(str(args.get("command") or ""))).split()) or about(tool, args)
        said = phrase("step.not_made") if tool in EDIT_TOOLS else phrase("step.not_deleted") if tool in DELETE_TOOLS else phrase("step.not_run")
        super().__init__(Content(f"⊘ {title_of(tool, what)}{_CAME}{said}"), classes="not-run")

    def render(self) -> Content:
        return _with_its_end(self.visual, self.content_size.width)


def passed_over() -> Static:
    """Below a question of the agent."""
    return Static(f"⊘ {phrase('step.passed_over')}", classes="not-run", markup=False)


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


class DiffBlock(DiffView):
    """An edit with what it has changed. That is a result, so it is seen without a click. A long one folds into its title once the answer has been read."""

    SHORT = 12      # lines that never fold. Half of all changes are longer, and those of one request often fill several windows
    BINDINGS = [("enter", "turn", phrase("step.fold"))]
    failures = 0

    def __init__(self, tool: str, path: str, diff: str, whole: bool = True) -> None:
        self.labels, self._label, self._path = [label_of(tool)], edit_label(tool, diff), path
        self._change, self._counts = Diff(diff, self), changed(diff).split()
        self._folds = len(self._change.rows) > self.SHORT
        self._whole = whole or not self._folds
        super().__init__("", classes="diff-block", markup=False)
        self.can_focus = self._folds

    @property
    def title(self) -> str:
        return f"{self._label} · {self._path} {' '.join(self._counts)}"

    def render(self) -> Content | Diff:
        front, counts = f"{'⏺' if not self._folds else '▾' if self._whole else '▸'} {self._label} · ", [f"  {count}" for count in self._counts]
        path = end_of(self._path, self.content_size.width - cell_len("".join([front, *counts])))            # the end names the file
        title = self._change.title = Content.assemble(front, (path, "bold"), *((count, "$text-success" if "+" in count else "$text-error") for count in counts))
        return self._change if self._whole else title

    def show_whole(self, whole: bool) -> None:
        if self._folds and whole != self._whole:
            self._whole = whole
            self.refresh(layout=True)

    def action_turn(self) -> None:
        _in_place(self, partial(self.show_whole, not self._whole))

    def on_click(self, event: Click) -> None:
        if (event.y == 0 or not self._whole) and not self.screen.get_selected_text():         # the title. In the lines the mouse chooses text
            self.action_turn()


class Step(Protocol):
    """What the line of a group tells of the steps in it: StepLine, and what past.py knows of one that nobody has asked to see."""

    @property
    def title(self) -> object: ...

    @property
    def labels(self) -> Sequence[str]: ...

    @property
    def failures(self) -> int: ...


def in_short(steps: Sequence[Step]) -> str:
    """What was done in these steps: `Read 6 · Search 2 · Command 10 · failed 1`. Thoughts count when there is nothing else."""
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
        CollapsibleTitle.of(self)

    @property
    def full(self) -> bool:
        return self._added >= self.FULL

    async def add(self, step: StepLine) -> None:
        self._added += 1
        self.last = step
        await self.query_one(Collapsible.Contents).mount(step)

    @classmethod
    def of(cls, steps: Sequence[Step], secs: int, draw: Callable[[], list[StepLine]]) -> ProcessGroup:
        """One that is over. Nothing but its line is drawn until somebody opens it."""
        group = cls()
        group._tell(steps, secs)
        group._away = draw
        return group

    def sums_up(self, steps: Sequence[Step], secs: int) -> None:
        acts = [s for s in steps if not isinstance(s, ReasoningStep)]
        done = str(acts[0].title) if len(acts) == 1 and len(acts[0].labels) == 1 else in_short(steps)        # a single one says more by itself
        self.title = Content(f"{done} · {elapsed_text(secs)}")

    def _tell(self, steps: Sequence[Step], secs: int) -> None:
        self.sums_up(steps, secs)
        self.told = self.collapsed = True

    def summarize(self) -> None:
        """Folds the group, once: whoever opens it again wants to read it."""
        if not self.told:
            for step in self.steps():
                step.styles.min_height = None
            self._folding = not self.collapsed
            self._tell(self.steps(), int(time.monotonic() - self._t0))

    def _watch_collapsed(self, collapsed: bool) -> None:
        super()._watch_collapsed(collapsed)
        if self.told and not collapsed and len(steps := self.steps()) == 1 and steps[0].ended:         # its line says the same once more
            steps[0].collapsed = False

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


class TurnEnd(Static):
    """The last line of a request: how it ended, how long it took, and what the check says of it. That is quiet when all is well. The reasons stand behind it, and of a doubt the
    first words are seen at once. It says so too when the request was taken back later."""

    BINDINGS = [("enter", "turn", phrase("step.fold"))]
    _SEEN = 2           # lines of the reasons, while it is folded
    # Mark, color and words, by the verdict.
    _VERDICTS = {
        "pass": ("✓", "success", phrase("verdict.pass")),
        "unverified": ("?", "warning", phrase("verdict.unverified")),
        "fail": ("✗", "error", phrase("verdict.fail")),
    }

    def __init__(self, turn: dict, hint: str = "") -> None:
        """turn: as the session keeps it, see Session.add_turn(). hint: what the person can do about it."""
        self.key, self._undone, self._hint, self._whole = Session.key_of(turn), self._undo_status(turn), hint, False
        how, verdict, took, answered = names(turn.get("ended")), turn.get("verdict") or "", turn.get("took"), bool(turn.get("answer"))
        why, did = (tame(said(again(it or ""))) for it in (turn.get("why") or "end_failed" in how and turn["ended"], turn.get("did") or turn.get("record")))          # koda 0.4.0 kept less of it
        self._time = [elapsed_text(took)] if took else []
        self._why = self._seen = ""             # what a click opens, and what is always seen
        if turn.get("elsewhere"):
            self._mark, self._color, words = "◌", "accent", [phrase("turn.elsewhere")]
        elif not answered and (turn.get("left") or "end_killed" in how):
            self._mark, self._color, words = "◌", "accent", [phrase("turn.left"), did]
            self._hint = self._hint or phrase("turn.go_on")
        elif "did_no_answer" in how:
            self._mark, self._color, words = "?", "warning", [phrase("turn.no_answer"), *self._time, did]
        elif "end_stopped" in how and not turn.get("left"):
            self._mark, self._color, words = "■", "warning", [phrase("turn.stopped"), *self._time, did or phrase("turn.nothing_ran")]
        elif "end_failed" in how:
            self._mark, self._color, words, self._seen = "✗", "error", [phrase("turn.failed"), *self._time], why
            self._seen += f"\n{phrase('turn.did_before', did=did)}" * bool(did)
        elif verdict == "unverified" and "verdict_nothing_done" in names(turn.get("why")):          # somebody has said no, for one, and that is no reason to worry
            self._mark, self._color, words = "⊘", "", [phrase("turn.nothing_changed"), *self._time]
        else:
            self._mark, self._color, judged = self._VERDICTS.get(verdict, ("✓", "success", ""))
            words = [judged, *self._time] if verdict in ("fail", "unverified") else [phrase("turn.done"), *self._time, judged]
            self._why = why if judged else ""
        if how and isinstance(way := turn.get("undo"), dict) and way.get("record") and not self._hint:
            self._hint = phrase("turn.undo_can")
        self._words, self._loud = " · ".join(filter(None, words)), verdict in ("unverified", "fail") and self._mark != "⊘" or bool(how)
        super().__init__(classes="turn-footer", markup=False)
        self.can_focus = bool(self._why)

    @staticmethod
    def _undo_status(turn: dict) -> str:
        return phrase("turn.undone") if turn.get("undone") else tame(said(partial_undo(turn) or ""))

    def set_undone(self, turn: dict) -> None:
        undone = self._undo_status(turn)
        if undone != self._undone:
            self._undone = undone
            self.refresh(layout=True)

    def render(self) -> RenderableType:
        colors = self.app.theme_variables
        color, quiet = (colors.get(name, "").removeprefix("ansi_") for name in (f"text-{self._color}", QUIET))
        if self._undone:
            return Text(f"  ↶ {self._undone}", quiet)
        line = Text("▾ " if self._why and self._whole else "▸ " if self._why else "  ", quiet)
        line.append(f"{self._mark} ", color)
        line.append(self._words, f"bold {color}" if self._loud else quiet)
        whole = self._seen or self._whole
        reasons = _Lines(self._seen or self._why, quiet, 0 if whole else self._SEEN) if whole or self._loud and self._why else None
        return Group(*filter(None, [line, reasons, self._hint and _Lines(self._hint, quiet)]))

    def action_turn(self) -> None:
        self._whole = not self._whole
        self.refresh(layout=True)
        if self._whole:         # it stands at the end of the conversation, where nothing below it could be seen
            self.call_after_refresh(self.scroll_visible, animate=False)

    def on_click(self) -> None:
        if self._why and not self.screen.get_selected_text():
            self.action_turn()

    def get_selection(self, selection: Selection) -> tuple[str, str]:
        """All that is said, whatever part of it the mouse was drawn over: an error is looked up as a whole."""
        return "\n".join(filter(None, [f"{self._mark} {self._words}", self._seen or (self._loud or self._whole) and self._why, self._hint])), "\n"

    def render_line(self, y: int) -> Strip:
        strip = super().render_line(y)
        if self.text_selection is None:
            return strip
        ground = chosen_ground(self)
        return Strip([Segment(text, (style or Style()) + ground) for text, style, _ in strip], strip.cell_length)


class Fitted(Static):
    """A line that is made for the width it has, which Textual tells it only when it has changed."""

    def __init__(self, draw: Callable[[], None], id: str) -> None:
        super().__init__("", id=id, markup=False)
        self._draws = draw

    def on_resize(self) -> None:
        self._draws()


class _Lines:
    """A text set in, and no more of it than so many lines."""

    def __init__(self, text: str, style: str, most: int = 0) -> None:
        self._text, self._most = Text(text, style), most

    def __rich_console__(self, console: Console, options: ConsoleOptions) -> RenderResult:
        lines = self._text.wrap(console, max(8, options.max_width - 4))
        if 0 < self._most < len(lines):
            lines = lines[:self._most]
            lines[-1].truncate(max(8, options.max_width - 5), overflow="crop")
            lines[-1].rstrip()
            lines[-1].append("…")
        for line in lines:
            yield Text("    ") + line


def undone_line(files: list[str], aside: str) -> Static:
    """What /undo has done, in the place where it was done."""
    shown_files = ", ".join(files[:_NAMED]) + (f" {phrase('undo.and_more', n=len(files) - _NAMED)}" if len(files) > _NAMED else "")
    text = "\n".join(filter(None, [f"↶ {phrase('undo.done', n=len(files))} · {shown_files}" if files else f"↶ {phrase('undo.done_before')}", aside and f"  {phrase('undo.put_aside', folder=from_home(aside))}"]))
    return Static(text, classes="trace undone", markup=False)


def doubted_line(why: object = "") -> Static:
    """Between an answer that the verifier has objected to and the work that goes on."""
    return Static(" · ".join(filter(None, [f"↻ {phrase('turn.doubted')}", tame(said(why)).partition("\n")[0]])), classes="trace", markup=False)


def shrunk_line(before: int = 0, after: int = 0) -> Static:
    """Where a summary has taken the place of what stands above, for the model. Tokens, where they are known."""
    return Static(" · ".join([f"≡ {phrase('compact.done')}", *[phrase("compact.tokens", before=before, after=after)] * bool(after)]), classes="trace", markup=False)


def todo_text(todos: list[dict], rows: int = 6) -> Content:
    """The list for the screen: around what is being done when it is longer than there is room for."""
    now = next((i for i, t in enumerate(todos) if t["status"] != "completed"), len(todos))
    first = max(0, min(now - 2, len(todos) - rows))
    parts = [(phrase("todo.title", done=sum(t["status"] == "completed" for t in todos), all=len(todos)), "bold")]
    for t in todos[first:first + rows]:
        mark, style = {"completed": ("✓", "$text-quiet"), "in_progress": ("▸", "bold")}.get(t["status"], ("○", ""))
        parts.append((f"\n {mark} {' '.join(t['content'].split())}", style))
    return Content.assemble(*parts, (f"\n   {phrase('todo.more', n=len(todos) - rows)}" if len(todos) > rows else "", "$text-quiet"))


_STATUS = {
    "connecting": ("⋯", "$text-quiet", phrase("mcp.window.connecting")),
    "ok": ("✓", "$text-success", phrase("mcp.window.connected")),
    "fail": ("✗", "$text-error", phrase("mcp.window.failed")),
    "off": ("⊘", "$text-quiet", phrase("mcp.window.off")),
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
        ("d", "delete", phrase("mcp.window.delete")),
        ("r", "reconnect", phrase("mcp.window.reconnect")),
        ("space", "toggle", phrase("mcp.window.toggle")),
        ("p", "persist", phrase("mcp.window.persist")),
        Binding("pageup", "turn_page(-1)", show=False, priority=True),
        Binding("pagedown", "turn_page(1)", show=False, priority=True),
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

    def _row(self, s) -> Content:
        glyph, style, label = _STATUS[_server_state(s, self._connecting)]
        name = max(cell_len(server.name) for server in self._servers)
        return Content.assemble(
            (f"{glyph} ", f"bold {style}"), (set_cell_size(s.name, name), "bold"), (f"  {set_cell_size(label, max(cell_len(it) for *_, it in _STATUS.values()))}  ", style),
            (f"{SCOPES[s.scope]} · {s.transport}  ", "$text-quiet"), (said(s.error), "$text-error") if s.error else (phrase("mcp.window.tools", n=len(s.tools)) if s.enabled else "", "$text-quiet"))

    def _detail(self, s) -> str:
        lines = [f"{s.target}"]
        if s.error:
            lines.append(phrase("mcp.window.error", error=s.error))
        if s.error and s.transport == "stdio":
            lines.append(phrase("mcp.window.log", path=child_log_path(s.conn.get("cwd"))))
        for t in s.tools:
            desc = next(iter((getattr(t, "description", "") or "").strip().splitlines()), "")[:70]
            lines.append(f"  · {t.name.removeprefix(f'mcp__{s.name}__')}" + (f"  {desc}" if desc else ""))
        return "\n".join(lines) or phrase("mcp.window.no_tools")

    def compose(self) -> ComposeResult:
        with Vertical(id="mcp_dialog"):
            yield Static(phrase("mcp.window.title"), id="mcp_title", markup=False)
            yield OptionList(id="mcp_list")
            with VerticalScroll(id="mcp_more", can_focus=False):
                yield Static("", id="mcp_detail", markup=False)
            yield Static(phrase("mcp.window.folders", folders=" · ".join(str(d) for d in self._dirs)), id="mcp_dirs", markup=False)

    def on_mount(self) -> None:
        self.refresh_servers(self._connecting)

    def action_turn_page(self, way: int) -> None:
        """Of what is said of the server, which can have many tools."""
        self.query_one("#mcp_more").scroll_page_down() if way > 0 else self.query_one("#mcp_more").scroll_page_up()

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
            self._fit()
            return
        lst.add_options([Option(self._row(s), id=s.name) for s in self._servers])
        names = [s.name for s in self._servers]
        lst.highlighted = names.index(self._selected) if self._selected in names else 0
        if self.focused is None:
            lst.focus()
        self._fit()
        self._show_detail()

    def _fit(self) -> None:
        """As high as the longest text needs, so that nothing moves from one server to the next."""
        width = max(1, min(110, self.size.width * 9 // 10) - 6)
        high = lambda widget: Content(str(widget.content)).get_height(widget.styles, width) + widget.styles.margin.height
        rows = max((Content(self._detail(s)).get_height({}, width) for s in self._servers), default=1)
        others = sum(map(high, (self.query_one("#mcp_title"), self.query_one("#mcp_dirs")))) + min(len(self._servers), 10) + 7           # with the frames of the window and of the list
        self.query_one("#mcp_more").styles.height = max(3, min(rows, self.size.height * 8 // 10 - others))

    def on_resize(self) -> None:
        self._fit()

    def _show_detail(self) -> None:
        s = self._current()
        self.query_one("#mcp_detail", Static).update(self._detail(s) if s else "")
        self.query_one("#mcp_more").scroll_home(animate=False)

    def on_option_list_option_highlighted(self, event: OptionList.OptionHighlighted) -> None:
        self._selected = event.option.id
        self._show_detail()

    def action_close(self) -> None:
        self.dismiss(None)

    def check_action(self, action: str, parameters: tuple[object, ...]) -> bool:
        """While it asks, Space is a key of the question, and not one for the server behind it."""
        return action == "close" or not self.query(Question)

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
        if s is None:
            return

        dialog = self.query_one("#mcp_dialog")

        def answered(yes) -> None:
            dialog.remove_class("-asks")
            self.query_one("#mcp_list").focus()
            if yes:
                self._on_delete(s)

        question = confirmation(phrase("mcp.window.delete_title"), phrase("mcp.window.delete_what", server=s.name), phrase("mcp.window.delete"), answered)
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

    @property
    def _in_use(self) -> str:
        return "local" if self._st.primary == "local" else self._st.cloud

    def _row(self, provider: str) -> Content:
        model, url = self._defaults(provider)
        return Content.assemble((f"{provider:<11}", "bold"), ("   ".join(filter(None, [url, phrase("model.now", model=model) if provider == self._in_use else model])), "$text-quiet"))

    def on_mount(self) -> None:
        self.query_one("#model_form").display = False
        providers = self.query_one("#model_providers", OptionList)
        providers.highlighted = next((n for n, option in enumerate(providers.options) if option.id == self._in_use), 0)

    def _defaults(self, provider: str) -> tuple[str, str]:
        """(model, address) as they are set now. No model for a provider that is not in use."""
        st = self._st
        if provider == "local":
            return st.local_model, st.local_base_url
        if self._in_use == provider:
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


def _fits_below_its_title(widget: Widget) -> None:
    """The one that scrolls in a window which is at most 80 % as high as the screen. In CSS 100 % of that is the whole window, and its last lines stand below the edge."""
    widget.styles.max_height = max(1, widget.screen.size.height * 8 // 10 - 6)


class InfoScreen(ModalScreen[None]):
    """Something to read, such as /status and /context."""

    BINDINGS = [("escape", "close", phrase("window.close"))]

    def __init__(self, title: str, body: RenderableType | Content) -> None:
        super().__init__()
        self._title = title
        self._body = body

    def compose(self) -> ComposeResult:
        with Vertical(id="info_dialog"):
            yield Static(self._title, id="info_title", markup=False)
            with VerticalScroll(id="info_scroll"):       # /status alone is longer than a window of 24 lines
                yield Static(self._body, id="info_body", markup=False)

    def on_resize(self) -> None:
        _fits_below_its_title(self.query_one("#info_scroll"))

    def action_close(self) -> None:
        self.dismiss(None)


def ago(ts: float) -> str:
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


STATES = {
    "running": ("", "bold $text-accent", phrase("session.working")),           # in front of it stands the spinner
    "approval": ("◐", "bold $text-warning", phrase("session.waits")),
    "failed": ("✗", "bold $text-error", phrase("session.failed")),
    "new": ("●", "bold $text-success", phrase("session.new_answer")),
    "left": ("◌", "bold", phrase("session.left")),
    "idle": ("○", "$text-quiet", ""),
}


def named(s: dict) -> str:
    """What a session is called in a list."""
    return s.get("title") or " ".join((s.get("first_task") or "").split()) or phrase("session.untitled")


class SessionPanel(Vertical):
    """The sessions of the workspace, with the state of each. The colored row is the one on the screen, or the one that was picked while the list has the keys."""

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
        self._current = ""

    def compose(self) -> ComposeResult:
        yield Static(f"📁 {self._workspace}", id="sp_title", markup=False)
        yield OptionList(id="sp_list")
        yield Static(phrase("session.keys_away"), id="sp_hint", markup=False)

    @property
    def _list(self) -> OptionList:
        return self.query_one("#sp_list", OptionList)

    @property
    def in_use(self) -> bool:
        """Whether the keys are for the list."""
        return self.screen.focused is self._list

    def _row(self, s: dict, spin: str) -> Content:
        """Two lines. What is too long for the panel is cut at the end, so the time stands in front of the branch."""
        mark, style, says = STATES[s["state"]]
        more = [] if s["state"] in ("running", "approval") else [ago(s["updated"]) if s["turns"] else phrase("session.empty"), s["branch"] and f"⎇ {s['branch']}"]
        return Content.assemble((f"{mark or spin} ", style), (named(s), "bold" if s["id"] == self._current else ""), "\n  ", (says, style),
                                ("".join(f"{' · ' * bool(n or says)}{part}" for n, part in enumerate(filter(None, more))), "$text-quiet"))

    def _key(self, s: dict, spin: str) -> tuple:
        return named(s), s["branch"], s["turns"], ago(s["updated"]), s["id"] == self._current, s["state"], spin if s["state"] == "running" else ""

    def refresh_sessions(self, rows: list[dict], current_id: str, spin: str) -> None:
        """Draws the list anew. Whoever is at work in it keeps their place, otherwise the session on the screen is highlighted."""
        lst, self._current = self._list, current_id
        keep = str(lst.get_option_at_index(lst.highlighted).id) if self.in_use and lst.highlighted is not None and lst.option_count else ""
        self._drawn = {s["id"]: self._key(s, spin) for s in rows}
        lst.clear_options()
        lst.add_options([Option(self._row(s, spin), id=s["id"]) for s in rows])
        self._mark(keep if keep in self._drawn else current_id)

    def set_states(self, rows: list[dict], current_id: str, spin: str) -> None:
        """Only the rows of the open sessions, so that the list stands still."""
        self._current = current_id
        for s in rows:
            key = self._key(s, spin)
            if self._drawn.get(s["id"]) == key:
                continue
            try:
                self._list.replace_option_prompt(s["id"], self._row(s, spin))
            except OptionDoesNotExist:      # refresh_sessions() will draw it
                continue
            self._drawn[s["id"]] = key

    def _mark(self, session_id: str) -> None:
        if session_id in self._drawn:
            self._list.highlighted = self._list.get_option_index(session_id)

    def take_keys(self, session_id: str) -> None:
        """The keys are for the list from now on, and this one is picked."""
        self._list.focus()
        self._mark(session_id)

    def on_descendant_focus(self) -> None:
        self.query_one("#sp_hint", Static).update(phrase("session.keys"))

    def on_descendant_blur(self) -> None:
        self.query_one("#sp_hint", Static).update(phrase("session.keys_away"))
        self._mark(self._current)

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        event.stop()
        self.post_message(self.Resume(str(event.option.id)))

    def action_new_session(self) -> None:
        self.post_message(self.New())

    def action_delete_session(self) -> None:
        if (at := self._list.highlighted) is not None:
            self.post_message(self.Delete(str(self._list.get_option_at_index(at).id)))


class _Left(Static):
    """A session in which koda was closed in the middle of its work. Enter or a click opens it."""

    can_focus = True
    BINDINGS = [("enter", "open", phrase("session.open"))]

    def __init__(self, s: dict) -> None:
        self._session = s["id"]
        super().__init__(Content.assemble(("◌ ", "$text-accent"), named(s), (f"  {ago(s['updated'])}", "$text-quiet")), classes="left-open", markup=False)

    def action_open(self) -> None:
        self.post_message(SessionPanel.Resume(self._session))

    def on_click(self) -> None:
        self.action_open()


class Older(Static):
    """In place of the oldest requests of a long session. Enter or a click brings some of them back."""

    class Asked(Message):
        pass

    can_focus = True
    BINDINGS = [("enter", "bring", phrase("session.older_show"))]

    def __init__(self, n: int) -> None:
        super().__init__(f"↑ {phrase('session.older', n=n)}", classes="turn-footer older", markup=False)

    def action_bring(self) -> None:
        self.post_message(self.Asked())

    def on_click(self) -> None:
        self.action_bring()


class Welcome(Vertical):
    """What an empty conversation says: which koda this is and what folder it works in, whether it asks, and what was left unfinished there."""

    _MOST = 4           # sessions that are named

    def __init__(self, folder: str, branch: str, asks: bool, left: list[dict], first: bool) -> None:
        """left: rows of Session.summaries(). first: there has been no session in this folder yet."""
        super().__init__(classes="welcome")
        self._folder, self._branch, self._asks, self._unfinished, self._first = folder, branch, asks, left[:self._MOST], first

    def compose(self) -> ComposeResult:
        yield Static(Content.assemble(("koda", "bold $text-accent"), (f" {__version__}", "$text-quiet")), markup=False)
        yield Static(Content.assemble((self._folder, "bold"), (f" · ⎇ {self._branch}" if self._branch else "", "$text-quiet")), markup=False)
        yield Static(Content.styled(phrase("welcome.asks" if self._asks else "welcome.asks_nothing"), "$text-quiet" if self._asks else "$text-warning"), markup=False)
        if self._unfinished:
            with Vertical(classes="welcome-more"):
                yield Static(Content.styled(phrase("welcome.left"), "bold"), markup=False)
                yield from map(_Left, self._unfinished)
                yield Static(Content.styled(phrase("welcome.how_to_go_on"), "$text-quiet"), markup=False)
        elif self._first:
            yield Static(Content.styled(phrase("welcome.first"), "$text-quiet"), classes="welcome-more", markup=False)

    def over(self) -> None:
        """The person has begun with something."""
        self.query(".welcome-more").remove()


class SessionPicker(ModalScreen[str | None]):
    """/resume without an id."""

    BINDINGS = [("escape", "cancel", phrase("window.close"))]

    def __init__(self, sessions: list[dict]) -> None:
        super().__init__()
        self._sessions = sessions

    def _rows(self, width: int) -> list[Content]:
        """Each session in one line: a long name gives way, and in a narrow window the number that only `/resume <number>` asks for."""
        left = [f"  ◌ {phrase('session.left')}" * (s["state"] == "left") for s in self._sessions]
        about = [f"{ago(s['updated'])} · {phrase('session.turns', n=s['turns'])}" + f" · {s['id']}" * (width >= 80) for s in self._sessions]
        most = max(12, width - max(map(cell_len, about), default=0) - 2)
        names = [name if cell_len(name) <= (room := most - cell_len(mark)) else f"{set_cell_size(name, max(1, room - 1)).rstrip()}…" for name, mark in zip(map(named, self._sessions), left)]
        column = max((cell_len(name + mark) for name, mark in zip(names, left)), default=0) + 2
        return [Content.assemble((name, "bold"), mark, " " * (column - cell_len(name + mark)), (what, "$text-quiet")) for name, mark, what in zip(names, left, about)]

    def compose(self) -> ComposeResult:
        with Vertical(id="session_dialog"):
            yield Static(phrase("session.pick"), id="session_title", markup=False)
            yield OptionList(*(Option(row, id=s["id"]) for row, s in zip(self._rows(80), self._sessions)), id="session_list")

    def on_resize(self) -> None:
        _fits_below_its_title(self.query_one("#session_list"))
        self.call_after_refresh(self._fit)

    def _fit(self) -> None:
        listed = self.query_one("#session_list", OptionList)
        for n, row in enumerate(self._rows(listed.scrollable_content_region.width - 2)):
            listed.replace_option_prompt_at_index(n, row)

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        self.dismiss(event.option.id)

    def action_cancel(self) -> None:
        self.dismiss(None)
