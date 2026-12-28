from __future__ import annotations

import datetime
import re
import time
from collections import Counter

from rich.console import Group
from rich.syntax import Syntax
from rich.cells import cell_len
from rich.text import Text
from textual.app import ComposeResult
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.content import Content
from textual.events import Key
from textual.message import Message
from textual.screen import ModalScreen
from textual.widgets import Button, Collapsible, Input, OptionList, Static, TextArea
from textual.widgets.option_list import Option

from ..agent.toollog import is_error
from ..approvals import preview as _args_preview
from ..mcp import child_log_path
from .model import DIFF_TOOLS


class PromptArea(TextArea):
    """질의 입력창(다중행). Enter=제출, 줄바꿈=Alt+Enter·Shift+Enter·Ctrl+J, 내용에 따라 자동 성장하며 높이는 CSS max-height 로 상한(초과분은 내부 스크롤).

    Ctrl+J(LF)는 Enter(CR)와 항상 구분돼 전달되므로, Alt+Enter 가 평범한 Enter 로 합쳐져 버리는 터미널(향상된 키보드 프로토콜 미지원)에서도 동작하는 줄바꿈 폴백이다.
    """

    _NEWLINE_KEYS = ("alt+enter", "shift+enter", "ctrl+j")

    _PICKER_KEYS = ("up", "down", "tab", "enter", "escape")

    class Submitted(Message):
        """Enter 제출. value 는 개행 포함 원문."""

        def __init__(self, value: str) -> None:
            self.value = value
            super().__init__()

    class PickerNav(Message):
        """후보 목록(@경로·/명령)이 열려 있을 때의 이동·선택·닫기 키."""

        def __init__(self, key: str) -> None:
            self.key = key
            super().__init__()

    picker_open = False   # 앱이 후보 목록을 띄우는 동안 True. 이때 방향키·Tab·Enter·Esc 는 목록으로 간다

    def slash_token(self) -> tuple[str, tuple[int, int]] | None:
        """첫 줄이 `/` 로 시작하고 커서가 그 첫 단어 안에 있으면 (입력 중인 명령, 시작 위치)."""
        row, col = self.cursor_location
        head = self.document.get_line(0)[:col]
        if row != 0 or not head.startswith("/") or any(c.isspace() for c in head):
            return None
        return head, (0, 0)

    def at_token(self) -> tuple[str, tuple[int, int]] | None:
        """커서 앞의 `@질의`. (질의, @ 위치) 를 돌려주고 없으면 None. `@` 는 줄 처음이나 공백 뒤에만 인정한다."""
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
        """start 부터 커서까지를 text 로 바꾼다(후보 선택)."""
        self.replace(text, start, self.cursor_location)

    async def _on_key(self, event) -> None:
        if self.picker_open and event.key in self._PICKER_KEYS:
            event.stop()
            event.prevent_default()
            self.post_message(self.PickerNav(event.key))
            return
        # Enter 는 TextArea 기본 동작(개행 삽입) 대신 제출로 가로챈다. 줄바꿈은 _NEWLINE_KEYS.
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


_TITLE_LIMIT = 110      # 스텝 제목 한 줄 상한. 넘치면 … 으로 끊고 전체는 본문에 둔다
_SUMMARY_LIMIT = 60
_SENTENCE_LIMIT = 80
_WIDE = 100             # columns of a conversation in which every line has room for its label
_TASK_LIMIT, _NOW_LIMIT = 60, 48        # of a sub-agent: what it was given, and what it does at the moment
MAX_EXPLORE = 32        # 한 탐색 줄에 병합하는 최대 건수
_EXIT = re.compile(r"^exit_code=(-?\d+)\n")


def elapsed_text(secs: int) -> str:
    """47s / 4m 07s / 1h 02m 09s"""
    if secs < 60:
        return f"{secs}s"
    return f"{secs // 60}m {secs % 60:02d}s" if secs < 3600 else f"{secs // 3600}h {secs % 3600 // 60:02d}m {secs % 60:02d}s"


def _cut(text: str, limit: int) -> str:
    return text[:limit] + "…" if len(text) > limit else text


def first_line(output: str, limit: int = _SUMMARY_LIMIT) -> str:
    """출력 요약 한 줄. 셸 출력은 exit_code 줄 대신 stdout 첫 줄을 쓰고, 실패면 exit_code 를 앞세운다."""
    m = _EXIT.match(output)
    body = output[m.end():] if m else output
    lines = [" ".join(ln.split()) for ln in body.splitlines() if ln.strip() and ln not in ("stdout:", "stderr:")]
    head = lines[0] if lines else ""
    if m and m.group(1) != "0":
        head = f"exit_code={m.group(1)}" + (f" · {head}" if head else "")
    return _cut(head, limit)


def went_wrong(output: str, ok: bool) -> bool:
    """Whether a call ended badly: with an error, or as a command with another exit code than 0. That is a normal step of the work, so it is counted and not painted red."""
    m = _EXIT.match(output)
    return not ok or is_error(output) or bool(m and m.group(1) != "0")


def first_sentence(text: str, limit: int = _SENTENCE_LIMIT) -> str:
    """사고 원문의 첫 문장(마침표·줄바꿈 기준). 모델 언어를 바꾸지 않는다."""
    head = re.split(r"(?<=[.。!?])\s|\n", text.strip(), maxsplit=1)[0].strip()
    return _cut(head, limit)


class StepLine(Collapsible):
    """과정 한 줄. `⏺ 제목 ⎿ 요약` 이고 클릭하면 출력 전체. 상태(진행·성공·실패)는 CSS 클래스로 색만 바꾼다."""

    def __init__(self, title: str, name: str = "", glyph: str = "⏺", command: str = "") -> None:
        self._label, self._command = title, command
        self._tool_name = name   # DOMNode 가 _name 을 위젯 name 으로 예약하므로 충돌 회피
        self._glyph = glyph
        self._summary = ""
        self.failed = False
        self._body = Static(f"$ {command}" if command else "실행 중…", markup=False)
        super().__init__(self._body, title="", collapsed=True, collapsed_symbol="", expanded_symbol="", classes="-run")
        self._refresh_title()

    def _refresh_title(self) -> None:
        text = f"{self._glyph} {_cut(self._label, _TITLE_LIMIT)}"
        if self._summary:
            text += f"  ⎿ {self._summary}"
        self.title = Content(text)   # 경로의 대괄호가 마크업으로 먹히지 않게 평문으로

    def set_state(self, ok: bool | None) -> None:
        self.remove_class("-run", "-ok", "-fail")   # set_classes 는 Collapsible 의 -collapsed 까지 지운다
        self.add_class("-run" if ok is None else ("-ok" if ok else "-fail"))

    def finish(self, output: str, ok: bool) -> None:
        self.set_state(ok)
        self.failed = went_wrong(output, ok)
        self._summary = first_line(output)
        self._refresh_title()
        summary, _, body = output.partition("\n")
        if self._tool_name in DIFF_TOOLS and body.startswith("@@"):
            # 편집 성공: 요약줄은 평문(Text), diff 본문만 Syntax("diff")로 토큰 채색(전체 줄 배경 X — solid-블록 회피).
            self._body.update(Group(Text(summary), Syntax(body, "diff", theme="ansi_dark", word_wrap=False)))
        else:
            self._body.update((f"$ {self._command}\n" if self._command else "") + (output or "(출력 없음)"))


class ExploreStep(StepLine):
    """연속 탐색(읽기·목록·검색·조사·문서·웹)을 한 줄에 누적한다. 제목은 ToolStart 순, 출력은 run_id 로 제자리에 넣는다."""

    def __init__(self) -> None:
        self._entries: list[tuple[str, str, str]] = []   # (run_id, 종류, 대상)
        self._commands: dict[str, str] = {}
        self._outputs: dict[str, tuple[str, bool]] = {}
        super().__init__("탐색")

    @property
    def count(self) -> int:
        return len(self._entries)

    @property
    def entries(self) -> list[tuple[str, str, str]]:
        return self._entries

    def lost(self, kind: str = "") -> int:
        """How many of them ended badly, of one kind or of all."""
        return sum(went_wrong(*self._outputs[run_id]) for run_id, what, _ in self._entries if run_id in self._outputs and kind in ("", what))

    @property
    def full(self) -> bool:
        return self.count >= MAX_EXPLORE

    def add(self, run_id: str, kind: str, target: str, command: str = "") -> None:
        self._entries.append((run_id, kind, target))
        self._commands[run_id] = command
        self.set_state(None)
        self._label = "탐색 · " + " · ".join(self._segments())
        self._refresh_title()

    def _segments(self) -> list[str]:
        """같은 종류가 이어지면 대상을 모아 `a, b 읽음` 꼴로 합친다."""
        out: list[str] = []
        for _, kind, target in self._entries:
            if kind in ("읽음", "목록", "검색") and out and out[-1].endswith(f" {kind}"):
                out[-1] = out[-1][: -len(kind) - 1] + f", {target} {kind}"
            elif kind in ("읽음", "목록", "검색"):
                out.append(f"{target} {kind}")
            elif kind == "조사":
                out.append(target)
            else:
                out.append(f"{kind} {target}")
        return out

    def finish_one(self, run_id: str, output: str, ok: bool) -> None:
        self._outputs[run_id] = (output, ok)
        if len(self._outputs) >= self.count:
            self.set_state(all(v[1] for v in self._outputs.values()))
        if not ok:
            self.set_state(False)
        parts = []
        for rid, kind, target in self._entries:
            body, _ = self._outputs.get(rid, ("실행 중…", True))
            parts.append(f"--- {kind} {target}\n" + (f"$ {self._commands[rid]}\n" if self._commands[rid] else "") + (body or "(출력 없음)"))
        self._body.update("\n".join(parts))


class ReasoningStep(StepLine):
    """LLM 호출 하나의 사고. 제목은 첫 문장(흐린 이탤릭), 클릭하면 원문."""

    def __init__(self, text: str) -> None:
        super().__init__(first_sentence(text) or "사고", glyph="∙")
        self.set_state(True)
        self._body.update(text)


class DiffBlock(Static):
    """편집 도구가 낸 unified diff. 과정이 아니라 결과이므로 대화에 그대로 보여 주고, 과정 그룹이 접혀도 남는다."""

    def __init__(self, title: str, diff: str) -> None:
        super().__init__(Group(Text(title, style="bold"), Syntax(diff, "diff", theme="ansi_dark", word_wrap=False)),
                         classes="diff-block", markup=False)


def _fit(text: str, cells: int) -> str:
    """As much of the text as goes into so many columns, of which a Korean letter takes two."""
    if cell_len(text) <= cells:
        return text
    while text and cell_len(text) > cells - 1:
        text = text[:-1]
    return f"{text.rstrip()}…"


class AgentStep(StepLine):
    """A sub-agent: one line with what it was given to do, what it does at the moment and how long it has been at it. Behind the line stand its steps and its report."""

    def __init__(self, kind: str, task: str, waits: bool = False) -> None:
        """waits: only so many work at a time, and its turn is yet to come. See start()."""
        self._what, self._given = kind, " ".join(task.split())
        self._t0, self._secs, self._used, self._doing, self.waits = time.monotonic(), 0, 0, "", waits
        self._ended = ""
        self._explore: ExploreStep | None = None
        super().__init__(task, glyph="◆")
        self._body.update("일하는 중…")

    @property
    def given(self) -> str:
        return self._given

    def start(self) -> None:
        self.waits, self._t0 = False, time.monotonic()
        self._refresh_title()

    def _refresh_title(self) -> None:
        self._secs = self._secs if self._ended else int(time.monotonic() - self._t0)
        state = self._ended or ("차례를 기다리는 중" if self.waits else "일하는 중")
        line = lambda *parts: " · ".join(filter(None, parts))
        given, used, took = _cut(self._given, _TASK_LIMIT), f"도구 {self._used}번" if self._used else "", "" if self.waits else elapsed_text(self._secs)
        doing, room = "" if self._ended else _cut(" ".join(self._doing.split()), _NOW_LIMIT), self.content_size.width - 3
        name = f"{self._glyph} {given}" if 0 < room < _WIDE else line(f"{self._glyph} {self._what}", given)         # in a narrow window the sign alone says who it is
        said = line(name, state, used, took, doing)
        if 0 < room < cell_len(said):       # what it does now is worth more than its whole name
            rest = line(state, took, doing)
            said = line(_fit(name, max(12, room - cell_len(rest) - 3)), rest)
        self.title = Content(said)

    def on_resize(self) -> None:
        self._refresh_title()

    def tick(self) -> None:
        """Once a second while it works."""
        if not self._ended and int(time.monotonic() - self._t0) != self._secs:
            self._refresh_title()

    async def begin(self, run_id: str, name: str, title: str, target: tuple[str, str] | None, command: str = "") -> StepLine:
        """The line for a call of the sub-agent."""
        if self.waits:
            self.start()
        self._used, self._doing = self._used + 1, title
        self._refresh_title()
        fresh = target is None or self._explore is None or self._explore.full
        if target is None:
            self._explore, step = None, StepLine(title, name, command=command)
        else:
            step = self._explore = ExploreStep() if fresh else self._explore
            step.add(run_id, *target, command)
        if fresh:
            await self.query_one(Collapsible.Contents).mount(step, before=self._body)
        return step

    def finish(self, output: str, ok: bool) -> None:
        self._refresh_title()
        self.set_state(ok)
        self.failed = not ok or is_error(output)
        self._ended = "실패" if self.failed else "끝남"
        self._refresh_title()
        self._body.update(f"보고\n{output or '(보고 없음)'}")


def tally(steps) -> Counter:
    """What was done in these steps. files: the names of those that were read."""
    done: Counter = Counter()
    files: set[str] = set()
    for step in steps:
        if isinstance(step, ReasoningStep):
            done["thoughts"] += 1
        elif isinstance(step, AgentStep):
            done["agents"] += 1
        elif isinstance(step, ExploreStep):
            for _, kind, target in step.entries:
                if kind == "읽음":
                    files.add(target)
                else:
                    done[{"목록": "looks", "검색": "looks", "조사": "commands"}.get(kind, "others")] += 1
            done["lost"] += step.lost("조사")
            done["wrong"] += step.lost() - step.lost("조사")
        elif step._tool_name == "run_command":
            done["commands"] += 1
            done["lost"] += step.failed
        else:
            changes = step._tool_name in DIFF_TOOLS or step._tool_name in ("write_file", "create_dir", "delete_path")
            done["edits" if changes else "others"] += 1
            done["wrong"] += step.failed
    done["files"] = len(files)
    return done


def in_short(done: Counter) -> str:
    said = [f"파일 {done['files']}개 읽음" if done["files"] else "", f"검색 {done['looks']}번" if done["looks"] else "",
            f"명령 {done['commands']}개 실행" + (f"({done['lost']}개 실패)" if done["lost"] else "") if done["commands"] else "",
            f"수정 {done['edits']}번" if done["edits"] else "", f"도구 {done['others']}번" if done["others"] else "", f"{done['wrong']}개 실패" if done["wrong"] else "",
            f"하위 에이전트 {done['agents']}개" if done["agents"] else ""]
    return " · ".join(filter(None, said)) or f"사고 {done['thoughts']}번"


class ProcessGroup(Collapsible):
    """The steps between two things the agent says. Open while they run, then one line that says what was done."""

    FULL = 40       # steps. Each one more has the whole open group laid out again: after 400 calls the screen stood still for 0.7 s at every call

    def __init__(self) -> None:
        self._t0 = time.monotonic()
        self._added = 0
        self._folding = self.told = False
        super().__init__(title="실행 중", collapsed=False, collapsed_symbol="▸", expanded_symbol="▾")

    @property
    def full(self) -> bool:
        return self._added >= self.FULL

    async def add(self, step: StepLine) -> None:
        self._added += 1
        await self.query_one(Collapsible.Contents).mount(step)

    def _what_was_done(self) -> str:
        acts = [s for s in self.steps() if not isinstance(s, ReasoningStep)]
        if len(acts) == 1 and not (isinstance(acts[0], ExploreStep) and acts[0].count > 1):       # a single one says more by itself
            return str(acts[0].title)
        return in_short(tally(self.steps()))

    def steps(self) -> list[StepLine]:
        return [s for s in self.query_one(Collapsible.Contents).children if isinstance(s, StepLine)]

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
        out.append(f"\n {mark} {_cut(' '.join(t['content'].split()), 90)}", style=style)
    if left := len(todos) - min(len(todos), rows):
        out.append(f"\n   외 {left}개", style="dim")
    return out


class Question(ModalScreen[object]):
    """A dialog that needs an answer. It can come up while the user types, for the prompt or in another dialog, so its buttons never take the focus (the Enter at the end of a request would press one), and what is typed on is no answer: that takes one letter alone, after a pause of QUIET_S, and then Enter. The mouse and Esc count at once."""

    AUTO_FOCUS = "VerticalScroll"       # for the arrow keys
    QUIET_S = 0.7
    BINDINGS = [("escape", "dismiss(False)", "거부")]

    def __init__(self, title: str, body: str, answers: list[tuple], note: str = "") -> None:
        """answers: (letter, label, variant, id, value) per button. The last one is the no, which Esc gives as well."""
        super().__init__()
        self._title, self._body, self._note = title, body, note
        self._answers = answers
        self._opened_at = time.monotonic()
        self._line, self._meant = "", False     # typed since the last Enter, and whether that began after a pause
        self._astray: list[str] = []            # lines that were meant for the prompt

    @property
    def armed(self) -> bool:
        """Whether a letter pressed now could begin an answer and not the next word of something else."""
        return time.monotonic() - max(self._opened_at, self.app.last_key_at) >= self.QUIET_S

    def compose(self) -> ComposeResult:
        with Vertical(id="question"):
            yield Static(f"{self._title}  (ESC {self._answers[-1][1]})", id="question_title", markup=False)
            with VerticalScroll():
                yield Static(self._body, id="question_body", markup=False)
            with Vertical(id="question_answers"):
                if self._note:
                    yield Static(self._note, id="question_note", markup=False)
                yield Static(f"{'·'.join(letter for letter, *_ in self._answers)} 중 하나를 누르고 Enter 로 답합니다.", id="question_keys", markup=False)
                with Horizontal():
                    for letter, label, variant, id, _ in self._answers:
                        button = Button(f"{label} ({letter})", variant=variant, id=id)
                        button.can_focus = False
                        yield button

    def on_button_pressed(self, event: Button.Pressed) -> None:
        self.dismiss(next(value for *_, id, value in self._answers if id == event.button.id))

    def on_key(self, event: Key) -> None:
        if event.key == "enter":
            line, self._line = self._line, ""
            for letter, *_, value in self._answers:
                if line.lower() == letter and self._meant:
                    self.dismiss(value)
                    return
            if len(line) > 1:
                self._astray.append(line)
            if line:        # one row in every window, or the question itself would lose its place
                self.query_one("#question_keys", Static).update(f"답이 아닙니다. {'·'.join(letter for letter, *_ in self._answers)} 중 하나만 누르고 Enter")
        elif event.key == "backspace":
            self._line = self._line[:-1]
        elif event.is_printable:
            self._meant = self._meant if self._line else event.time - max(self._opened_at, event.before) >= self.QUIET_S       # the pause before this very key. Those behind it may have reached the app already
            self._line += event.character

    def dismiss(self, result=None):
        text, self._astray = "\n".join([*self._astray, *([self._line] if len(self._line) > 1 else [])]), []
        if text and len(self.app.screen_stack) == 2:        # behind this dialog is the prompt. In another dialog the text can be a key
            self.app.query_one("#prompt", PromptArea).insert(text)
        return super().dismiss(result)


class ApprovalModal(Question):
    """Whether a tool may run: True for this once, an approvals.Scope for the session, False for no."""

    def __init__(self, tool: str, args: object, offers=(), request=None) -> None:
        self.tool, self.request = tool, request
        scopes = list(zip("as", offers))
        super().__init__(f"[승인 필요] 도구: {tool}", _args_preview(tool, args), [
            ("y", "승인", "success", "approve", True),
            *((letter, "세션 허용", "warning" if i else "primary", f"approve_session_{i}", scope) for i, (letter, scope) in enumerate(scopes)),
            ("n", "거부", "error", "deny", False),
        ], note="\n".join(f"{letter}: 이번 세션 동안 {scope.label} 허용" for letter, scope in scopes) or "세션 동안 허용할 수 없는 호출입니다. 매번 묻습니다.")


class ConfirmScreen(Question):
    """A yes or no before something that cannot be taken back, such as deleting a session."""

    def __init__(self, title: str, body: str, yes: str = "확인") -> None:
        super().__init__(title, body, [("y", yes, "error", "confirm_yes", True), ("n", "취소", "default", "confirm_no", False)])


_STATUS = {"connecting": ("⋯", "dim", "연결 중"), "ok": ("✔", "green", "연결됨"),
           "fail": ("✘", "red", "실패"), "off": ("⊘", "dim", "꺼짐")}


def _server_state(server, connecting: bool) -> str:
    if not server.enabled:
        return "off"
    if connecting:
        return "connecting"
    return "fail" if server.error else "ok"


class McpScreen(ModalScreen[None]):
    """/mcp 서버 관리 화면. a 추가 · x 삭제 · r 재연결 · d 이 세션만 켜기/끄기 · A 영구 켜기/끄기 · ESC 닫기. 강조된 서버의 도구가 아래에 보인다."""

    BINDINGS = [("escape", "close", "닫기"), ("r", "reconnect", "재연결"), ("d", "toggle", "이 세션 켜기/끄기"),
                ("A", "persist", "영구 켜기/끄기"), ("a", "add", "추가"), ("x", "delete", "삭제")]

    def __init__(self, servers: list, dirs: list, connecting: bool, on_toggle, on_reconnect,
                 on_add=None, on_delete=None, on_persist=None) -> None:
        super().__init__()
        self._servers = servers
        self._dirs = dirs
        self._connecting = connecting
        self._on_toggle = on_toggle
        self._on_reconnect = on_reconnect
        self._on_add = on_add
        self._on_delete = on_delete
        self._on_persist = on_persist
        self._selected = servers[0].name if servers else None   # 강조 서버. 목록을 다시 그려도 이름으로 유지한다

    def _row(self, s) -> Text:
        glyph, style, label = _STATUS[_server_state(s, self._connecting)]
        t = Text()
        t.append(f"{glyph} ", style=f"bold {style}")
        t.append(f"{s.name:<14}", style="bold")
        t.append(f" {label:<4} ", style=style)
        t.append(f" {s.source} · {s.transport} ", style="dim")
        t.append(f" 도구 {len(s.tools)}" if not s.error else f" {s.error[:50]}", style="dim" if not s.error else "red")
        if s.ended and not s.error:
            t.append(f" · {s.ended}번 끝나 다시 띄움", style="yellow")
        return t

    def _detail(self, s) -> str:
        lines = [f"{s.target}"]
        if s.error:
            lines.append(f"오류: {s.error}")
        if s.ended:
            lines.append(f"이번 실행에서 {s.ended}번 스스로 끝났습니다. 그때 서버가 들고 있던 상태는 없어졌습니다.")
        if (s.error or s.ended) and s.transport == "stdio":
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
        """연결 결과·토글이 바뀌었을 때 행과 상세를 다시 그린다. 추가·삭제로 목록 자체가 바뀌면 servers 로 교체한다."""
        self._connecting = connecting
        if servers is not None:
            self._servers = servers
            if self._selected not in [s.name for s in servers]:
                self._selected = servers[0].name if servers else None
        lst = self.query_one("#mcp_list", OptionList)
        lst.display = bool(self._servers)       # it can be empty at first: while koda still connects, or before the first server is added
        lst.clear_options()
        if not self._servers:
            self.query_one("#mcp_detail", Static).update("서버에 연결하는 중입니다." if connecting else "설정된 서버가 없습니다. a 로 추가하거나, 아래 폴더에 *.json 으로 mcpServers 를 두면 다음 실행 때 연결합니다.")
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
        if self._on_add:
            self._on_add()

    def action_delete(self) -> None:
        if self._on_delete and (s := self._current()) is not None:
            self._on_delete(s)

    def action_persist(self) -> None:
        """설정 파일에 켜짐/꺼짐을 기록한다. d 는 이 세션만, A 는 다음 실행에도 남는다."""
        if self._on_persist and (s := self._current()) is not None:
            self._on_persist(s)


class McpAddScreen(ModalScreen[str | None]):
    """/mcp 의 a — 문서에서 복사한 설정 스니펫이나 URL·명령을 그대로 붙여 넣는다. Enter 추가, ESC 취소."""

    BINDINGS = [("escape", "cancel", "취소")]

    def compose(self) -> ComposeResult:
        with Vertical(id="mcp_add_dialog"):
            yield Static("MCP 서버 추가  (Enter 추가 · ESC 취소)", id="mcp_add_title", markup=False)
            yield Static('문서의 {"mcpServers": {…}} 스니펫, 원격 URL, 또는 실행 명령을 붙여 넣으세요.',
                         id="mcp_add_hint", markup=False)
            yield Input(placeholder='https://mcp.exa.ai/mcp  ·  npx @playwright/mcp@latest  ·  {"mcpServers":{…}}',
                        id="mcp_add_input")

    def on_mount(self) -> None:
        self.query_one("#mcp_add_input", Input).focus()

    def on_input_submitted(self, event: Input.Submitted) -> None:
        self.dismiss(event.value.strip() or None)

    def action_cancel(self) -> None:
        self.dismiss(None)


_PROVIDER_ROWS = (("local", "사내 vLLM · llama.cpp 등 자체 호스팅 (LOCAL_*)"),
                  ("openai", "OpenAI API (OPENAI_*)"),
                  ("anthropic", "Claude API (ANTHROPIC_API_KEY)"),
                  ("deepseek", "DeepSeek API (DEEPSEEK_API_KEY)"))


class ModelScreen(ModalScreen[dict | None]):
    """/model 대화형 전환. provider 를 고른 뒤 모델명 → base_url → API 키를 차례로 채운다. Enter 다음 칸, 마지막 칸에서 Enter 적용, ESC 뒤로/닫기."""

    BINDINGS = [("escape", "back", "뒤로")]

    def __init__(self, settings) -> None:
        super().__init__()
        self._st = settings
        self._provider = ""

    def _current(self, provider: str) -> str:
        st = self._st
        if provider == "local":
            return f"{st.local_model} · {st.local_base_url}"
        if (st.primary != "local") and st.provider_name == provider:
            return f"{st.openai_model} · {st.openai_base_url}"
        return ""

    def compose(self) -> ComposeResult:
        from ..config import PROVIDER_PROFILES  # noqa: F401  (기본 URL 은 _defaults 에서 쓴다)
        with Vertical(id="model_dialog"):
            yield Static("모델 전환  (Enter 선택 · ESC 닫기)", id="model_title", markup=False)
            rows = []
            for name, desc in _PROVIDER_ROWS:
                t = Text(); t.append(f"{name:<11}", style="bold"); t.append(desc, style="dim")
                if cur := self._current(name):
                    t.append(f"   현재: {cur}", style="dim")
                rows.append(Option(t, id=name))
            yield OptionList(*rows, id="model_providers")
            with Vertical(id="model_form"):
                yield Static("", id="model_form_title", markup=False)
                yield Input(placeholder="모델명", id="m_name")
                yield Input(placeholder="base_url", id="m_url")
                yield Input(placeholder="API 키 (비우면 기존 값 유지)", id="m_key", password=True)
                yield Static("Enter 다음 칸 · 마지막 칸에서 Enter 적용 · ESC 뒤로", id="model_hint", markup=False)

    def on_mount(self) -> None:
        self.query_one("#model_form").display = False
        self.query_one("#model_providers", OptionList).highlighted = 0

    def _defaults(self, provider: str) -> tuple[str, str]:
        from ..config import PROVIDER_PROFILES
        st = self._st
        if provider == "local":
            return st.local_model, st.local_base_url
        same = st.primary != "local" and st.provider_name == provider
        return (st.openai_model if same else ""), (st.openai_base_url if same else PROVIDER_PROFILES[provider]["base_url"])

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
    """제목과 본문 한 덩어리를 보여 주는 읽기 전용 모달(/status·/context). body 는 평문이거나 서식 있는 Text 다. ESC 로 닫는다."""

    BINDINGS = [("escape", "close", "닫기")]

    def __init__(self, title: str, body: "str | Text") -> None:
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


def _ago(ts: float, now: float | None = None) -> str:
    """세션 목록용 상대 시간. 이틀 안은 상대 표기, 그 밖은 MM-DD."""
    d = int((now if now is not None else time.time()) - ts)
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
    """왼쪽 세션 목록. 항목은 `제목 + 마지막 답변 시각` 두 줄이고, 세션마다 상태(대기 ●·답변 중 스피너·승인 대기)를 따로 표시한다."""

    BINDINGS = [("n", "new_session", "새 세션"), ("d", "delete_session", "삭제")]

    class Resume(Message):
        """목록에서 Enter/클릭으로 고른 세션으로 전환 요청."""

        def __init__(self, session_id: str) -> None:
            self.session_id = session_id
            super().__init__()

    class New(Message):
        """n — 새 세션 요청 (/clear 동등)."""

    class Delete(Message):
        """d — 강조된 세션 삭제 요청."""

        def __init__(self, session_id: str) -> None:
            self.session_id = session_id
            super().__init__()

    _NAME_LIMIT = 24   # 패널 폭(30열)에 맞춘 워크스페이스 이름 상한

    def __init__(self, workspace: str = "", *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self._workspace = workspace   # 프로세스 하나에 워크스페이스 하나라 세션 행이 아니라 머리글에 둔다
        self._drawn: dict[str, tuple] = {}   # 행별 마지막 렌더 키 — 틱마다 안 바뀐 행을 다시 그리지 않는다

    def compose(self) -> ComposeResult:
        name = self._workspace or "세션"
        yield Static("📁 " + (name if len(name) <= self._NAME_LIMIT else "…" + name[-self._NAME_LIMIT:]),
                     id="sp_title", markup=False)
        yield OptionList(id="sp_list")
        yield Static("n 새로 · Enter 전환 · d 삭제 · ^B 접기", id="sp_hint", markup=False)

    # 상태 글리프 어휘는 병렬 에이전트 TUI 들의 관례를 따른다: 실행 중 스피너, 입력 대기 노랑, 실패 빨강, 유휴 회색.
    _BRANCH_LIMIT = 13   # 패널 폭(30열) 안에서 브랜치 + 시각이 한 줄에 들어가는 상한
    _GLYPH = {"running": ("", "bold cyan"), "approval": ("◐ ", "bold yellow"),
              "failed": ("✕ ", "bold red"), "current": ("● ", "bold green"), "idle": ("○ ", "dim")}

    @staticmethod
    def _key(s: dict, current: bool, state: str, spin: str) -> tuple:
        return (s.get("title"), s.get("first_task"), s.get("branch"), s.get("answered"), current, state,
                spin if state == "running" else "")

    @classmethod
    def _row(cls, s: dict, current: bool, state: str, spin: str) -> Text:
        name = s.get("title") or " ".join((s.get("first_task") or "").split())[:15] or "새 세션"
        glyph, style = cls._GLYPH[state if state != "idle" else ("current" if current else "idle")]
        t = Text()
        t.append(f"{spin} " if state == "running" else glyph, style=style)
        t.append(name, style="bold" if current else "")
        if state == "running":
            t.append("\n  답변 중", style="yellow")
            return t
        if state == "approval":
            t.append("\n  승인 대기", style="bold yellow")
            return t
        when = _ago(s["answered"]) if s.get("answered") else "대화 없음"
        t.append("\n  ")
        if state == "failed":   # 실패 줄에는 브랜치를 빼 두 줄 안에 들어가게 한다
            t.append("실패 · ", style="bold red")
        elif branch := s.get("branch"):
            t.append(f"⎇ {_cut(branch, cls._BRANCH_LIMIT)} · ", style="dim")
        t.append(when, style="dim")
        return t

    def refresh_sessions(self, rows: list[dict], current_id: str, states: dict | None = None, spin: str = "") -> None:
        """목록 전체를 다시 그린다. 패널을 조작 중이면 강조를 그대로 두고, 아니면 현재 세션에 맞춘다."""
        states = states or {}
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
        """열려 있는 세션 행의 상태 표시만 갱신한다 — 목록 전체를 다시 그리지 않아 강조·스크롤이 흔들리지 않는다."""
        lst = self.query_one("#sp_list", OptionList)
        for s in rows:
            state = states.get(s["id"], "idle")
            key = self._key(s, s["id"] == current_id, state, spin)
            if self._drawn.get(s["id"]) == key:
                continue
            try:
                lst.replace_option_prompt(s["id"], self._row(s, s["id"] == current_id, state, spin))
            except Exception:
                continue  # 아직 목록에 없는 세션이면 다음 refresh 가 그린다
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
    """/resume 세션 선택 — 최근 수정순 목록에서 Enter 로 고르고 ESC 로 닫는다(None)."""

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
