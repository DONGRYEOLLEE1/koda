from __future__ import annotations

import datetime
import re
import time
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass
from functools import partial
from itertools import groupby

from rich.console import Group, RenderableType
from rich.syntax import Syntax
from rich.text import Text
from textual.app import ComposeResult
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.content import Content
from textual.events import Key, Paste
from textual.message import Message
from textual.screen import ModalScreen
from textual.widgets import Button, Collapsible, Input, OptionList, Static, TextArea
from textual.widgets.option_list import Option, OptionDoesNotExist

from ..approvals import preview as _args_preview
from ..config import PROVIDER_PROFILES
from ..mcp import child_log_path
from ..mcpcli import SCOPES
from .model import DIFF_TOOLS, ApprovalRequest, ToolStart
from .tool_handler import LOOKS, label_of, title_of


class PromptArea(TextArea):
    """The prompt. Enter sends, and it grows with its text."""

    _NEWLINE_KEYS = ("alt+enter", "shift+enter", "ctrl+j")      # the last one for terminals that make a plain Enter of the others
    _PICKER_KEYS = ("up", "down", "tab", "enter", "escape")

    @dataclass
    class Submitted(Message):
        value: str

    @dataclass
    class PickerNav(Message):
        """A key for the list of paths or commands above the prompt."""

        key: str

    picker_open = False         # set by the app. The keys of the list go to it then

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

    def complete(self, start: tuple[int, int], text: str) -> None:
        """Puts what was picked in the place of what was typed."""
        self.replace(text, start, self.cursor_location)

    async def _on_key(self, event) -> None:
        if self.picker_open and event.key in self._PICKER_KEYS:
            event.stop()
            event.prevent_default()
            self.post_message(self.PickerNav(event.key))
            return
        if event.key == "enter":
            event.stop()
            event.prevent_default()
            text = self.text
            self.clear()        # here and not in the app: keys of the next request can already be waiting
            self.post_message(self.Submitted(text))
            return
        if event.key in self._NEWLINE_KEYS:
            event.stop()
            event.prevent_default()
            self.insert("\n")
            return
        await super()._on_key(event)


MAX_EXPLORE = 32        # looks in one line
_EXIT = re.compile(r"^exit_code=(-?\d+)\n")


def elapsed_text(secs: int) -> str:
    """47s / 4m 07s / 1h 02m 09s"""
    minutes, secs = divmod(secs, 60)
    hours, minutes = divmod(minutes, 60)
    if hours:
        return f"{hours}h {minutes:02d}m {secs:02d}s"
    return f"{minutes}m {secs:02d}s" if minutes else f"{secs}s"


def first_line(output: str) -> str:
    """What an output says in one line. Of a command that failed the exit code comes first."""
    m = _EXIT.match(output)
    body = output[m.end():] if m else output
    head = next((" ".join(line.split()) for line in body.splitlines() if line.strip()), "")
    if m and m.group(1) != "0":
        head = f"exit_code={m.group(1)}" + (f" · {head}" if head else "")
    return head


def went_wrong(output: str, ok: bool) -> bool:
    """With an error, or as a command with another exit code than 0. That is a normal step of the work, so it is counted and not painted red."""
    m = _EXIT.match(output)
    return not ok or bool(m and m.group(1) != "0")


class StepLine(Collapsible):
    """One step: `⏺ title ⎿ first line of what came back`. A click opens the whole output. How it stands is told by the color alone."""

    def __init__(self, title: str, name: str = "", glyph: str = "⏺", command: str = "") -> None:
        self._label, self._command = title, command
        self._tool_name = name      # Textual has a _name of its own
        self._glyph = glyph
        self._summary = ""
        self.failed = False
        self._state: bool | None = None
        self._said: tuple[str, bool] | None = None      # what came back, and whether it went well
        self._body = Static(f"$ {command}" if command else "실행 중…", markup=False)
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
        self.title = Content(text)      # brackets in it are no markup

    def set_state(self, ok: bool | None) -> None:
        """None: it runs. False: it was cut off."""
        self._state = ok
        self.remove_class("-run", "-ok", "-fail")
        self.add_class("-run" if ok is None else ("-ok" if ok else "-fail"))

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

    def finish(self, output: str, ok: bool) -> None:
        self._said = output, ok
        self.set_state(True)
        self.failed = went_wrong(output, ok)
        self._summary = first_line(output)
        self._refresh_title()
        summary, _, body = output.partition("\n")
        if self._tool_name in DIFF_TOOLS and body.startswith("@@"):
            self._body.update(Group(Text(summary), _diff(body)))
        else:
            self._body.update((f"$ {self._command}\n" if self._command else "") + (output or "(출력 없음)"))


def _diff(text: str) -> Syntax:
    return Syntax(text, "diff", theme="ansi_dark", word_wrap=False)


class ExploreStep(StepLine):
    """Calls that only look, one after the other in one line. Their outputs stand below in the order of the calls."""

    def __init__(self) -> None:
        self._calls: dict[str, tuple[str, str, str]] = {}       # by the id: (tool, what it is about, command)
        self._outputs: dict[str, tuple[str, bool]] = {}
        super().__init__("탐색")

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
        self._calls[run_id] = tool, about, command
        self.set_state(None)
        parts = ["탐색"]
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

    def finish_one(self, run_id: str, output: str, ok: bool) -> None:
        self._outputs[run_id] = output, ok
        if len(self._outputs) == len(self._calls):
            self.set_state(True)
        parts = []
        for key, (tool, what, command) in self._calls.items():
            body, _ = self._outputs.get(key, ("실행 중…", True))
            parts.append(f"--- {title_of(tool, what)}\n" + (f"$ {command}\n" if command else "") + (body or "(출력 없음)"))
        self._body.update("\n".join(parts))


def line_for(call: ToolStart, last: StepLine | None) -> StepLine:
    """The line of a call. One that only looks joins the looks right in front of it, everything else has a line of its own."""
    if call.name not in LOOKS:
        return StepLine(title_of(call.name, call.about), call.name, command=call.command)
    line = last if isinstance(last, ExploreStep) and last.open else ExploreStep()
    line.add(call.run_id, call.name, call.about, call.command)
    return line


class ReasoningStep(StepLine):
    """The thoughts of one reply. A click opens all of them."""

    labels = ["사고"]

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

    _away: list[Callable[[], StepLine]] = []

    def steps(self) -> list[StepLine]:
        """They are not on the screen while it rests."""
        return [draw() for draw in self._away] or [s for s in self.query_one(Collapsible.Contents).children if isinstance(s, StepLine)]

    async def rest(self) -> None:
        """Not while one of them runs: its end would find nobody."""
        if self.collapsed and not self._away and (steps := self.steps()) and all(step.ended for step in steps):
            self._away = [step.again() for step in steps]
            await self.query_one(Collapsible.Contents).remove_children(steps)

    def _watch_collapsed(self, collapsed: bool) -> None:
        super()._watch_collapsed(collapsed)
        if self._away and not collapsed:
            drawn, self._away = [draw() for draw in self._away], []
            self.query_one(Collapsible.Contents).mount_all(drawn, before=0 if self.query_one(Collapsible.Contents).children else None)


class DiffBlock(Static):
    """What an edit has changed. It is no step but a result, so it stays when the steps fold."""

    def __init__(self, title: str, diff: str) -> None:
        super().__init__(Group(Text(title, style="bold"), _diff(diff)), classes="diff-block", markup=False)


class AgentStep(StepLine, Steps):
    """A sub-agent: its state, how long it has been at it, what it does now and what it was given to do. Behind the line stand its steps and its report."""

    def __init__(self, name: str, task: str, waits: bool = False) -> None:
        """waits: only so many work at a time, and its turn is yet to come. See start()."""
        self.waits = waits
        self._t0 = time.monotonic()
        self._secs = 0
        self._doing = ""
        self._used = 0          # calls
        self._ended = ""
        self.last: StepLine | None = None
        super().__init__(task, name, glyph="◆")
        self._body.update("일하는 중…")

    def start(self) -> None:
        self.waits, self._t0 = False, time.monotonic()
        self._refresh_title()

    def _refresh_title(self) -> None:
        if not self._ended:
            self._secs = int(time.monotonic() - self._t0)
        state = self._ended or ("차례를 기다리는 중" if self.waits else "일하는 중")
        took = "" if self.waits else elapsed_text(self._secs)
        used = f"도구 {self._used}번" if self._used else ""
        self.title = Content(" · ".join(filter(None, [f"{self._glyph} {state}", took, used, self._doing, self._label])))

    def tick(self) -> None:
        """Once a second while it works."""
        if not self._ended and int(time.monotonic() - self._t0) != self._secs:
            self._refresh_title()

    def does(self, what: str) -> None:
        """A call of the sub-agent begins."""
        if self.waits:
            self.start()
        self._used, self._doing = self._used + 1, what
        self._refresh_title()

    async def add(self, step: StepLine) -> None:
        self.last = step
        await self.query_one(Collapsible.Contents).mount(step, before=self._body)

    def finish(self, output: str, ok: bool) -> None:
        self._refresh_title()
        self.set_state(True)
        self.failed = not ok
        self._ended, self._doing = "실패" if self.failed else "끝남", ""
        self._refresh_title()
        self._body.update(f"보고\n{output or '(보고 없음)'}")


def in_short(steps: list[StepLine]) -> str:
    """What was done in these steps: `읽기 6 · 검색 2 · 명령 10 · 실패 1`. Thoughts count when there is nothing else."""
    acts = [s for s in steps if not isinstance(s, ReasoningStep)] or steps
    done = Counter(what for s in acts for what in s.labels)
    done["실패"] = sum(s.failures for s in acts)
    return " · ".join(f"{what} {n}" for what, n in done.items() if n)


class ProcessGroup(Steps):
    """The steps between two things the agent says. Open while they run, then one line that says what was done."""

    FULL = 40       # steps. Each one more has the whole open group laid out again: after 400 calls the screen stood still for 0.7 s at every call

    def __init__(self) -> None:
        self._t0 = time.monotonic()
        self._added = 0
        self._folding = self.told = False
        self.last: StepLine | None = None
        super().__init__(title="실행 중", collapsed=False, collapsed_symbol="▸", expanded_symbol="▾")

    @property
    def full(self) -> bool:
        return self._added >= self.FULL

    async def add(self, step: StepLine) -> None:
        self._added += 1
        self.last = step
        await self.query_one(Collapsible.Contents).mount(step)

    def _what_was_done(self) -> str:
        acts = [s for s in self.steps() if not isinstance(s, ReasoningStep)]
        if len(acts) == 1 and len(acts[0].labels) == 1:       # a single one says more by itself
            return str(acts[0].title)
        return in_short(self.steps())

    def summarize(self) -> None:
        """Folds the group, once: whoever opens it again wants to read it."""
        if self.told:
            return
        self.told = True
        self.title = Content(f"{self._what_was_done()} · {elapsed_text(int(time.monotonic() - self._t0))}")
        self._folding, self.collapsed = not self.collapsed, True

    def scroll_visible(self, *args, **kwargs) -> None:
        """Textual moves the view to what was opened or folded. At the end of a turn it is koda that folds, and the user wants to see the answer."""
        if not self._folding:
            super().scroll_visible(*args, **kwargs)
        self._folding = False


class WorkLine(Static):
    """Stands in front of all a turn did on its way to the answer, says how much that was, and folds it away. What was changed and the answer stay."""

    can_focus = True
    BINDINGS = [("enter", "turn", "접기·펼치기")]

    def __init__(self, text: str, way: list) -> None:
        self._says, self._way = text, way
        self.touched = False
        super().__init__(f"▾ {text}", classes="work-line", markup=False)

    def show_way(self, shown: bool) -> None:
        for w in self._way:
            w.display = shown
        self.update(f"{'▾' if shown else '▸'} {self._says}")

    def action_turn(self) -> None:
        self.touched = True
        self.show_way(not (self._way and self._way[0].display))

    def on_click(self) -> None:
        self.action_turn()


def todo_text(todos: list[dict], rows: int = 6) -> Text:
    """The list for the screen: around what is being done when it is longer than there is room for."""
    now = next((i for i, t in enumerate(todos) if t["status"] != "completed"), len(todos))
    first = max(0, min(now - 2, len(todos) - rows))
    out = Text(f"할 일 {sum(t['status'] == 'completed' for t in todos)}/{len(todos)}", style="bold")
    for t in todos[first:first + rows]:
        mark, style = {"completed": ("✓", "dim"), "in_progress": ("▸", "bold")}.get(t["status"], ("○", ""))
        out.append(f"\n {mark} {' '.join(t['content'].split())}", style=style)
    if len(todos) > rows:
        out.append(f"\n   외 {len(todos) - rows}개", style="dim")
    return out


_A_MOMENT_S = 0.7


class Question(ModalScreen[object]):
    """A dialog that needs an answer: one letter alone or its number, and Enter. The mouse and Esc count at once. The numbers are for those whose keyboard writes no y.

    It can come up while the user types. So its buttons never take the focus, or the Enter at the end of a request would press one, and what is
    longer than an answer goes on to the prompt.
    """

    AUTO_FOCUS = "VerticalScroll"       # for the arrow keys
    BINDINGS = [("escape", "dismiss(False)", "거부")]

    def __init__(self, title: str, body: str, answers: list[tuple], note: str = "") -> None:
        """answers: (letter, label, variant, id, value) per button. The last one is the no, which Esc gives as well."""
        super().__init__()
        self._title, self._body, self._note = title, body, note
        self._answers = answers
        self._letters = "·".join(letter for letter, *_ in answers)
        self._line = ""         # typed since the last Enter
        self._since, self._early = time.monotonic(), False

    def compose(self) -> ComposeResult:
        with Vertical(id="question"):
            yield Static(f"{self._title}  (ESC {self._answers[-1][1]})", id="question_title", markup=False)
            with VerticalScroll():
                yield Static(self._body, id="question_body", markup=False)
            with Vertical(id="question_answers"):
                if self._note:
                    yield Static(self._note, id="question_note", markup=False)
                yield Static(f"번호나 글자({self._letters}) 하나를 누르고 Enter 로 답합니다.", id="question_keys", markup=False)
                with Horizontal():
                    for n, (letter, words, variant, id, _) in enumerate(self._answers, 1):
                        button = Button(f"{n}·{letter} {words}", variant=variant, id=id)
                        button.can_focus = False
                        yield button

    def on_button_pressed(self, event: Button.Pressed) -> None:
        self.dismiss(next(value for *_, id, value in self._answers if id == event.button.id))

    def on_paste(self, event: Paste) -> None:
        self._line += event.text

    def on_key(self, event: Key) -> None:
        if event.key == "backspace":
            self._line = self._line[:-1]
        elif event.is_printable:
            event.stop()
            if not self._line:          # a number typed as this comes up was meant for the prompt: nobody can have read the question
                self._early = time.monotonic() - self._since < _A_MOMENT_S
            self._line += event.character
        elif event.key == "enter" and self._line:
            number = int(self._line) if len(self._line) == 1 and self._line.isdecimal() and not self._early else 0         # some keyboards have digits of their own
            for n, (letter, *_, value) in enumerate(self._answers, 1):
                if self._line.lower() == letter or number == n:
                    self.dismiss(value)
                    return
            self._hand_on("\n")
            # In the row of the hint: another one would push the question out of a small window.
            self.query_one("#question_keys", Static).update(f"답이 아닙니다. 번호나 글자({self._letters}) 하나만 누르고 Enter")

    def _hand_on(self, end: str = "") -> None:
        """More than a letter was meant for the prompt behind this dialog. A dialog in between can have been asking for a key."""
        if len(self._line) > 1 and len(self.app.screen_stack) == 2:
            self.app.query_one("#prompt", PromptArea).insert(self._line + end)
        self._line = ""

    def dismiss(self, result=None):
        self._hand_on()
        return super().dismiss(result)


class ApprovalModal(Question):
    """Whether a tool may run: True for this once, an approvals.Scope for the session, False for no."""

    def __init__(self, request: ApprovalRequest) -> None:
        self.request = request
        scopes = list(zip("as", request.offers))
        for_all = [
            (letter, "세션 허용", "warning" if letter == "s" else "primary", f"approve_session_{letter}", scope)
            for letter, scope in scopes
        ]
        note = "\n".join(f"{letter}: 이번 세션 동안 {scope.label} 허용" for letter, scope in scopes)
        super().__init__(
            f"[승인 필요] 도구: {request.tool}", _args_preview(request.tool, request.args, request.why),
            [("y", "승인", "success", "approve", True), *for_all, ("n", "거부", "error", "deny", False)],
            note=note or "세션 동안 허용할 수 없는 호출입니다. 매번 묻습니다.",
        )


class ConfirmScreen(Question):
    """A yes or no before something that cannot be taken back, such as deleting a session."""

    def __init__(self, title: str, body: str, yes: str = "확인") -> None:
        super().__init__(title, body, [("y", yes, "error", "confirm_yes", True), ("n", "취소", "default", "confirm_no", False)])


_STATUS = {
    "connecting": ("⋯", "dim", "연결 중"),
    "ok": ("✔", "green", "연결됨"),
    "fail": ("✘", "red", "실패"),
    "off": ("⊘", "dim", "꺼짐"),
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
        ("escape", "close", "닫기"),
        ("a", "add", "추가"),
        ("x", "delete", "삭제"),
        ("r", "reconnect", "재연결"),
        ("d", "toggle", "이 세션 켜기/끄기"),
        ("A", "persist", "영구 켜기/끄기"),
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
        t.append(f" {label:<4} ", style=style)
        t.append(f" {SCOPES[s.scope]} · {s.transport} ", style="dim")
        t.append(f" 도구 {len(s.tools)}" if not s.error else f" {s.error[:50]}", style="dim" if not s.error else "red")
        return t

    def _detail(self, s) -> str:
        lines = [f"{s.target}"]
        if s.error:
            lines.append(f"오류: {s.error}")
        if s.error and s.transport == "stdio":
            lines.append(f"로그: {child_log_path(s.conn.get('cwd'))}")
        for t in s.tools:
            desc = next(iter((getattr(t, "description", "") or "").strip().splitlines()), "")[:70]
            lines.append(f"  · {t.name}" + (f"  {desc}" if desc else ""))
        return "\n".join(lines) or "(도구 없음)"

    def compose(self) -> ComposeResult:
        with Vertical(id="mcp_dialog"):
            yield Static("MCP 서버  (a 추가 · x 삭제 · r 재연결 · d 이 세션 · A 영구 · ESC 닫기)", id="mcp_title", markup=False)
            yield OptionList(id="mcp_list")
            yield Static("", id="mcp_detail", markup=False)
            yield Static("설정: " + " · ".join(str(d) for d in self._dirs), id="mcp_dirs", markup=False)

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
            none = "설정된 서버가 없습니다. a 로 추가하거나, 아래 폴더에 *.json 으로 mcpServers 를 두면 다음 실행 때 연결합니다."
            self.query_one("#mcp_detail", Static).update("서버에 연결하는 중입니다." if connecting else none)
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
        if (s := self._current()) is not None:
            self._on_delete(s)

    def action_persist(self) -> None:
        if (s := self._current()) is not None:
            self._on_persist(s)


class _AnyLines(Input):
    """Takes all lines that are pasted, and not the first alone."""

    def _on_paste(self, event: Paste) -> None:
        event.text = " ".join(event.text.splitlines())


class McpAddScreen(ModalScreen[tuple | None]):
    """(what the documentation of a server gives, the name it shall have)"""

    BINDINGS = [("escape", "cancel", "취소")]

    def compose(self) -> ComposeResult:
        with Vertical(id="mcp_add_dialog"):
            yield Static("MCP 서버 추가  (Enter 추가 · ESC 취소)", id="mcp_add_title", markup=False)
            yield Static('문서의 {"mcpServers": {…}} 스니펫, 원격 URL, 또는 실행 명령을 붙여 넣으세요.', id="mcp_add_hint", markup=False)
            yield _AnyLines(placeholder='https://mcp.exa.ai/mcp  ·  npx @playwright/mcp@latest  ·  {"mcpServers":{…}}', id="mcp_add_input")
            yield Input(placeholder="서버 이름 (스니펫에는 이미 들어 있습니다)", id="mcp_add_name")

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

    BINDINGS = [("escape", "back", "뒤로")]

    def __init__(self, settings) -> None:
        super().__init__()
        self._st = settings
        self._provider = ""

    def compose(self) -> ComposeResult:
        with Vertical(id="model_dialog"):
            yield Static("모델 전환  (Enter 선택 · ESC 닫기)", id="model_title", markup=False)
            yield OptionList(*(Option(self._row(name), id=name) for name in ("local", *PROVIDER_PROFILES)), id="model_providers")
            with Vertical(id="model_form"):
                yield Static("", id="model_form_title", markup=False)
                yield Input(placeholder="모델명", id="m_name")
                yield Input(placeholder="base_url", id="m_url")
                yield Input(placeholder="API 키 (비우면 기존 값 유지)", id="m_key", password=True)
                yield Static("Enter 다음 칸 · 마지막 칸에서 Enter 적용 · ESC 뒤로", id="model_hint", markup=False)

    def _row(self, provider: str) -> Text:
        model, url = self._defaults(provider)
        t = Text(f"{provider:<11}", style="bold")
        t.append(url, style="dim")
        if model:
            t.append(f"   현재: {model}", style="dim")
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
        self.query_one("#model_form_title", Static).update(f"{self._provider} 설정")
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

    BINDINGS = [("escape", "close", "닫기")]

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
        return "방금"
    if d < 3600:
        return f"{d // 60}분 전"
    if d < 86400:
        return f"{d // 3600}시간 전"
    if d < 2 * 86400:
        return "어제"
    return datetime.datetime.fromtimestamp(ts).strftime("%m-%d")


class SessionPanel(Vertical):
    """The sessions of the workspace, with the state of each that is open."""

    BINDINGS = [("n", "new_session", "새 세션"), ("d", "delete_session", "삭제")]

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
        yield Static("n 새로 · Enter 전환 · d 삭제 · ^B 접기", id="sp_hint", markup=False)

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
        t.append(s.get("title") or " ".join((s.get("first_task") or "").split()) or "새 세션", style="bold" if current else "")
        if state == "running":
            t.append("\n  답변 중", style="yellow")
            return t
        if state == "approval":
            t.append("\n  승인 대기", style="bold yellow")
            return t
        t.append("\n  ")
        if state == "failed":
            t.append("실패 · ", style="bold red")
        t.append(_ago(s["answered"]) if s.get("answered") else "대화 없음", style="dim")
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

    BINDINGS = [("escape", "cancel", "닫기")]

    def __init__(self, sessions: list[dict]) -> None:
        super().__init__()
        self._sessions = sessions

    @staticmethod
    def _label(s: dict) -> Text:
        first = s.get("title") or " ".join(s["first_task"].split())[:60] or "(질의 없음)"
        t = Text()
        t.append(first, style="bold")
        t.append(f"  {_ago(s['updated'])}", style="dim")
        t.append(f"  {s['id']} · {s['turns']}턴", style="dim")
        return t

    def compose(self) -> ComposeResult:
        with Vertical(id="session_dialog"):
            yield Static("재개할 세션을 고르세요 (Enter 선택 · ESC 닫기)", id="session_title", markup=False)
            yield OptionList(*(Option(self._label(s), id=s["id"]) for s in self._sessions), id="session_list")

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        self.dismiss(event.option.id)

    def action_cancel(self) -> None:
        self.dismiss(None)
