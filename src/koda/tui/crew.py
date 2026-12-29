"""Sub-agents on the screen: a line for each, with its state, its name, what it does or what came of it, and its time. Above several of them stands one that counts."""
from __future__ import annotations

import time
from collections import Counter

from rich.cells import cell_len, set_cell_size
from rich.segment import Segment
from textual.app import ComposeResult
from textual.containers import Vertical
from textual.content import Content
from textual.events import Click
from textual.geometry import Size
from textual.strip import Strip
from textual.widget import Widget
from textual.widgets import Collapsible, Markdown, Static

from ..words import phrase
from .model import ToolEnd, ToolOutput, ToolStart
from .past import Call, drawn
from .tool_handler import label_of, title_of
from .widgets import ProcessGroup, came_of, elapsed_text

_GLYPHS = {"works": "●", "asks": "?", "waits": "○", "done": "✓", "failed": "✗", "stopped": "■"}      # each differs without its colour as well
_LOUD = ("asks", "failed", "stopped")       # these are seen whatever is folded
_ORDER = ("works", "asks", "waits", "done", "failed", "stopped")        # in the line that counts ...
_LEAST = ("waits", "done", "works")         # ... and what goes first from it where there is no room
_NAME, _TIME, _CALLS = 14, 7, 9             # cells a name has at least, and the columns behind
_WIDE = 100         # cells of a line that has room for the number of calls
_MANY = 9           # lines, from which on those that are done are only counted
_STEPS = 40         # calls that are kept with their output
_NEWEST = 2         # lines of an output that are seen while it grows


def fitted(text: str, width: int) -> str:
    """In exactly so many cells."""
    return set_cell_size(text if cell_len(text) <= width else set_cell_size(text, max(0, width - 1)).rstrip() + "…", width)


class _Call(Call):
    def __init__(self, start: ToolStart) -> None:
        super().__init__(start.run_id, start.name)
        self.runs, self.about, self._start = True, start.about, start

    def start(self) -> ToolStart:
        return self._start


class _Gone:
    """A call of which only its kind is left."""

    def __init__(self, call: Call) -> None:
        self.labels, self.failures, self.title = call.labels, call.failures, call.labels[0]


class _Head(Widget):
    """The line itself. Only its own cells are drawn anew when it changes, and nothing is laid out."""

    COMPONENT_CLASSES = {f"agent--{state}" for state in _GLYPHS} | {"agent--name", "agent--quiet"}
    BINDINGS = [("enter", "turn", phrase("step.fold"))]
    ALLOW_SELECT = False
    can_focus = True

    def __init__(self, row: AgentRow) -> None:
        super().__init__(classes="agent-head")
        self._row, self.took = row, ""

    def get_content_height(self, container: Size, viewport: Size, width: int) -> int:
        return 1

    def render_line(self, y: int) -> Strip:
        row, width, look = self._row, self.content_size.width, self.get_component_rich_style
        quiet, state, self.took = look("agent--quiet"), look(f"agent--{row.state}"), row.took
        calls = _CALLS if width >= _WIDE else 0
        name, took = row.columns(width)
        room = max(0, width - 2 - name - 2 - calls - took)
        used = phrase("sub_agent.calls", n=row.used) if calls and row.used else ""
        return Strip([
            Segment(f"{row.glyph} ", state), Segment(fitted(row.title, name) + "  ", look("agent--name")), Segment(fitted(row.says, room), state if row.state in _LOUD else quiet),
            Segment(used.rjust(calls - (cell_len(used) - len(used))) if calls else "", quiet), Segment(self.took.rjust(took), quiet)]).adjust_cell_length(width, quiet)

    def on_click(self, event: Click) -> None:
        self.action_turn()

    def action_turn(self) -> None:
        self._row.turn()


class AgentRow(Vertical):
    def __init__(self, tool: str, title: str, task: str = "") -> None:
        """tool: what has set it to work. title: its name. task: what it was given to do."""
        super().__init__(classes="agent-row")
        self.tool, self.title, self._given = tool, title, task
        self.state, self.says = "works", phrase("sub_agent.thinking")
        self.used = 0               # calls
        self.files = 0              # that its edit tools have changed
        self.spin = ""              # the sign of the spinner, "" where nothing moves
        self._began, self._took = time.monotonic(), -1
        self._at_work: dict[str, _Call] = {}
        self.calls: list[_Call] = []
        self.gone: list[_Gone] = []         # the calls before these
        self._report = ""
        self._head = _Head(self)
        self._opened, self._steps = False, None

    def compose(self) -> ComposeResult:
        yield self._head

    # --- what it shows ---

    @property
    def glyph(self) -> str:
        return self.spin or _GLYPHS["works"] if self.state == "works" else _GLYPHS[self.state]

    @property
    def seconds(self) -> int:
        return self._took if self._took >= 0 else int(time.monotonic() - self._began)

    @property
    def took(self) -> str:
        return "" if self.state == "waits" else elapsed_text(self.seconds)

    @property
    def ended(self) -> bool:
        return self.state in ("done", "failed", "stopped")

    @property
    def _crew(self) -> CrewGroup | None:
        return self.parent.parent if self.parent is not None and isinstance(self.parent.parent, CrewGroup) else None

    def columns(self, width: int) -> tuple[int, int]:
        """(cells of the name, cells of the time), the same for all that stand together."""
        rows = crew.rows if (crew := self._crew) else [self]
        took = max(_TIME, *(len(row.took) + 1 for row in rows))
        return max(min(_NAME, width - 4), min(max(cell_len(row.title) for row in rows), (width - took) * 2 // 5)), took

    def _tell(self, state: str, says: str) -> None:
        if (state, says) != (self.state, self.says):
            changed, self.state, self.says = state != self.state, state, says
            self._head.refresh()
            if changed and (crew := self._crew):
                crew.counts()

    def tick(self, spin: str) -> None:
        """Several times a second. Only the line of one at work moves, and otherwise a line is drawn anew when its time has changed."""
        if self.state == "works" and spin != self.spin or self.took != self._head.took:
            self.spin = spin
            self._head.refresh()

    # --- what becomes of it ---

    def _does(self) -> None:
        """What it is at now: the call that runs, one of several, or its own thoughts."""
        if not self.ended:
            call = next(reversed(self._at_work.values()), None)
            self._tell("works", title_of(call.name, call.about) if call else phrase("sub_agent.thinking"))

    def hears(self, event: dict) -> None:
        """An event of the agent about it, see notes.agent_event."""
        state = event["state"]
        self.title = event["title"] or self.title
        if state == "waits":
            self._tell("waits", phrase("sub_agent.waits"))
        elif state == "begins":
            self._began = time.monotonic()
            self._does()
        elif state == "asks":
            self._tell("asks", phrase("sub_agent.asks", what=event["what"]))
        elif state == "goes_on":
            self._does()
        else:
            self.files, self._took, self._report = event["files"], event["seconds"], event["words"]
            changed = phrase("sub_agent.files", n=self.files) if self.files else ""
            how = event["why"] if state == "breaks" else phrase(f"sub_agent.{event['how']}") if event["how"] != "done" or not changed else ""
            self._tell({"stopped": "stopped", "breaks": "failed"}.get(state, "done"), " · ".join(filter(None, [how, changed])))
            self._is_over()

    def starts(self, msg: ToolStart) -> None:
        call = self._at_work[msg.run_id] = _Call(msg)
        self.calls.append(call)
        self.used += 1
        self.gone += map(_Gone, self.calls[:-_STEPS])
        del self.calls[:-_STEPS]
        self._does()
        if self._steps:
            self._steps.goes_on(call)
        elif self._opened:
            self._show_steps()

    def prints(self, msg: ToolOutput) -> None:
        """Only where somebody has opened the steps. The line itself stays quiet."""
        if self._steps and (call := self._at_work.get(msg.run_id)) and call.line and call.line.is_attached:
            call.line.prints(msg.text, _NEWEST)

    def finishes(self, msg: ToolEnd) -> None:
        if call := self._at_work.pop(msg.run_id, None):
            call.ends(msg.output, msg.ok)
            self._does()
            if self._steps:
                self._steps.goes_on(call)

    def finish(self, output: str, ok: bool) -> None:
        """The call is over. When nobody has begun to work for it, all there is to say is what came of the call."""
        if not self.ended:
            self._took, self._report = 0, output
            self._tell("done" if ok else "failed", phrase("sub_agent.done") if ok else came_of("", output, ok))
            self._is_over()

    def stops(self) -> None:
        """With the turn. Whoever has ended before is not touched."""
        if not self.ended:
            self._took = self.seconds if self.state != "waits" else 0
            self._tell("stopped", phrase("sub_agent.stopped"))
            self._is_over()

    def _is_over(self) -> None:
        for call in self._at_work.values():         # its end will not come any more
            call.runs = False
            if self._steps:
                self._steps.goes_on(call)
        self._at_work = {}
        if self._opened and self._report:
            self.mount(Markdown(self._report, classes="agent-body"), before=self._steps)
        if self._steps:
            self._steps.goes_on()

    # --- opened ---

    @property
    def labels(self) -> list[str]:
        return [label_of(self.tool)]

    @property
    def failures(self) -> int:
        return int(self.state == "failed")

    def turn(self) -> None:
        """What it was given to do, its report, and its steps in one line, which goes on while it works."""
        self._opened = not self._opened
        if not self._opened:
            self._steps = None
            self.query(".agent-body").remove()
            return
        if self._given:
            self.mount(Static(self._given, markup=False, classes="agent-body agent-task"))
        if self._report:
            self.mount(Markdown(self._report, classes="agent-body"))
        if self.used:
            self._show_steps()

    def _show_steps(self) -> None:
        self._steps = _Steps(self)
        self.mount(self._steps)


class _Steps(ProcessGroup):
    """The calls of a sub-agent. All are counted, and the last ones can be looked at."""

    def __init__(self, row: AgentRow) -> None:
        super().__init__()
        self.add_class("agent-body")
        self._row, self._older = row, Static(classes="agent-task")
        self.goes_on()
        self.told = self.collapsed = True
        self._away = lambda: [self._older, *drawn(row.calls)]

    def goes_on(self, call: Call | None = None) -> None:
        """call: it has begun, or its end has come."""
        row = self._row
        self.sums_up([*row.gone, *row.calls], row.seconds)
        self._older.display = bool(row.gone)
        self._older.update(phrase("sub_agent.older", n=len(row.gone)))
        if self._away or call is None:
            return
        if call.line is not None:
            call.finish()
            return
        last = row.calls[-2].line if len(row.calls) > 1 else None
        if call.draw(last) is not last:
            self.query_one(Collapsible.Contents).mount(call.line)
        for line in self.steps()[:-_STEPS]:
            line.remove()


class CrewGroup(Vertical):
    """The sub-agents of one reply. It folds into its first line once the agent goes on, but for those that failed or were stopped."""

    def __init__(self) -> None:
        super().__init__(classes="crew")
        self.rows: list[AgentRow] = []
        self._line = _Counts("", classes="crew-line", markup=False)
        self._place = Vertical(classes="crew-rows")
        self._folded = False
        self.by_hand: bool | None = None        # whether somebody has opened or closed it

    def compose(self) -> ComposeResult:
        yield from (self._line, self._place)

    def add(self, row: AgentRow) -> None:
        self.rows.append(row)
        self._place.mount(row)
        self.counts()

    @property
    def open(self) -> bool:
        return self.by_hand if self.by_hand is not None else not self._folded

    def _shows(self, row: AgentRow) -> bool:
        if len(self.rows) == 1 or self.by_hand or row.state in _LOUD:
            return True
        return self.open and (len(self.rows) < _MANY or row.state != "done")

    def fold(self) -> None:
        """The agent goes on, so nothing more joins."""
        self._folded = True
        self.counts()

    def turn(self) -> None:
        self.by_hand = not all(row.display for row in self.rows)
        self.counts()

    def on_resize(self) -> None:
        self.counts()

    def counts(self) -> None:
        for row in self.rows:
            if row.display != (shows := self._shows(row)):
                row.display = shows
        self._line.display = several = len(self.rows) > 1
        self.set_class(several, "-several")
        if several:
            self._line.update(self._counted(self.size.width or 80))

    def _counted(self, width: int) -> Content:
        have = Counter(row.state for row in self.rows)
        parts = {state: phrase(f"sub_agent.count.{state}", n=have[state]) for state in _ORDER if have[state]}
        first = f"{'▾' if self.open else '▸'} {phrase('sub_agent.all', n=len(self.rows))}"
        ends = []
        if all(row.ended for row in self.rows):
            files, took = sum(row.files for row in self.rows), max(row._took for row in self.rows)
            ends = [phrase("sub_agent.files", n=files)] * bool(files) + [elapsed_text(took)]
        for state in (None, *_LEAST):
            parts.pop(state, None)
            text = " · ".join([first, *parts.values(), *ends])
            if cell_len(text) <= width:
                break
        return Content(text)


class _Counts(Static):
    BINDINGS = [("enter", "turn", phrase("step.fold"))]
    can_focus = True

    def on_click(self) -> None:
        self.action_turn()

    def action_turn(self) -> None:
        self.query_ancestor(CrewGroup).turn()
