from __future__ import annotations

import asyncio
import json
import threading
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from functools import partial
from itertools import chain
from pathlib import Path

from pydantic import ValidationError
from rich.cells import cell_len
from rich.table import Table
from rich.text import Text
from textual import on
from textual.app import App, ComposeResult
from textual.command import CommandPalette
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.content import Content
from textual.css.query import NoMatches
from textual.events import Click, DeliveryComplete, DeliveryFailed, Key, MouseDown, MouseUp, Paste, Resize
from textual.screen import Screen
from textual.theme import Theme
from textual.widget import MountError, Widget
from textual.widgets import Collapsible, Footer, OptionList, Static, TextArea
from textual.widgets.option_list import Option
from textual.widgets.text_area import Selection
from textual.worker import WorkerFailed

from ..broke import told
from ..cli import _err, farewell, open_session
from .. import claude
from ..commands import unusable
from ..config import DEFAULT_CONTEXT_BUDGET, gone_settings, keep_setting, reasons, switch_model
from ..facts import fact, stored
from ..gitinfo import git_ref
from ..proc import before_a_signal, still_up
from ..llm import match_local_server, settings_key, window_of
from ..mcp import (child_log_path, config_path, connect_mcp, connect_server, disconnect_server, find_config,
                   log_size, mcp_dirs, remove_config, set_enabled, write_config)
from ..memory import SCOPES, Memory, parse_remember
from ..says import says
from ..session import Session, SessionBusy
from ..textfile import tame
from ..toolnames import EDIT_TOOLS
from ..tools.ask import reply
from ..tools.sandbox import guard
from ..tools.undo import Undo, few, listed, places
from ..words import LANGUAGES, SETTING, asked_for, language, one_of_ours, phrase, said, unforeseen
from ..workspace import Workspace
from .keys import driver
from .past import cut_step, finish_step, question, traces_behind, way_of
from .paths import index_paths, match_paths
from .pictures import Picture, Pictures, Previews, drawn_by, is_new
from .question import LOW, Question, approval, confirmation, enquiry
from .model import (
    ApprovalRequest,
    CompactDone,
    Delivered,
    McpLoaded,
    MemorySaved,
    PhaseEvent,
    ReasoningEnd,
    SessionMessage,
    ReplyStart,
    TokenChunk,
    TurnCancelled,
    TodoList,
    ToolEnd,
    ToolOutput,
    ToolStart,
    TurnDone,
    TurnFailed,
    UndoDone,
    UserQuestion,
    tamed,
)
from .colors import QUIET, for_texts
from .crew import AgentRow, CrewGroup
from .palette import Commands, Themes
from .runner import TuiTurnRunner
from .tool_handler import from_home, label_of, title_of
from .viewer import Viewer
from .widgets import (
    DiffBlock,
    Fitted,
    InfoScreen,
    Markdown,
    McpAddScreen,
    McpScreen,
    Older,
    ModelScreen,
    NotRun,
    ProcessGroup,
    PromptArea,
    ReasoningStep,
    SessionPanel,
    SessionPicker,
    StepLine,
    Steps,
    TurnEnd,
    Welcome,
    WorkLine,
    ago,
    elapsed_text,
    in_short,
    line_for,
    named,
    doubted_line,
    passed_over,
    shrunk_line,
    todo_text,
    undone_line,
)

_HINT = phrase("prompt.hint")
_WORKING = phrase("activity.working")
_IDLE_ONLY = ("/compact", "/undo")      # they touch the history and the files that a running turn is at work on
_WANT_WORDS = ("/rename", "/remember")
_TYPING_PAUSE_S = 1.0       # without a key before a question comes up, or letters meant for the prompt would answer it
_REVIEW_AFTER_S = 20.0      # of quiet before a session is looked through for things to remember. The next request would share a local server with that
_BETWEEN_CARDS_S = 1.5      # after an answer until a notice comes that has waited for it. The next card is often right behind
_AGAIN_S = 2.0              # in which a second Ctrl+C or Esc belongs to the first
_WARNING_S = 8.0            # how long a warning or an error stays. Textual's own time is for a word in passing
_ON_SCREEN = 50             # requests a conversation shows at most
_DRAWN = 1_500              # widgets of theirs. Textual arranges every one anew for every piece of an answer, also those above the screen
_AT_ONCE = 10               # of the older ones, that somebody asks to see
_WHOLE = 3                  # requests that stay as they are, with their steps, however much that is
_OPEN = 2                   # answered ones whose way to the answer is not folded into its line
_NARROW = 100               # columns of a window that has no room for the list of sessions
_ROOMY = 160                # columns for the sessions, the conversation and a picture
_SPINNER = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"
_GAUGE_CELLS = 10
_GRID_COLS = 10
_GRID_ROWS = 5
_GRID_CELLS = _GRID_COLS * _GRID_ROWS
# Of the parts of /context, in their order.
_CTX_COLORS = ("text-primary", "text-secondary", "text-accent", "text-success", "primary", "text-error", "warning")

# Colors are named by what they are for and never by their value, see _theme_color(), so that any other theme will do as well.
KODA_DARK = Theme(
    name="koda-dark",
    primary="#7c74f4",
    secondary="#bb9af7",
    accent="#bb9af7",
    success="#7ee787",
    warning="#e0af68",
    error="#f7768e",
    foreground="#c0caf5",
    background="#191a24",
    surface="#22242f",
    panel="#2a2d3e",
    dark=True,
)


def _pad(s: str, width: int) -> str:
    """By the columns it takes on the screen, of which a Korean letter has two."""
    return s + " " * max(0, width - cell_len(s))


def _in_columns(name: str, width: int, about: str, quiet: str) -> Table:
    """The second line of an explanation stands below its first."""
    row = Table.grid(padding=(0, 2, 0, 0))
    row.add_column(style="bold", width=width)
    row.add_column(style=quiet, overflow="fold")
    row.add_row(name, Text(about))
    return row


class KodaScreen(Screen):
    """What Textual 8.2 makes of the mouse, but for two things: it breaks when somebody clicks on a paragraph that has just gone, as those of an answer do while it is being
    written, and takes a click for the choice of a letter when the hand was not quite steady."""

    AUTO_FOCUS = "#prompt"          # from the first moment, because who has started koda types already. In the list of sessions letters are shortcuts

    def _forward_event(self, event) -> None:
        if isinstance(event, MouseDown) and not self.app.mouse_captured:
            widget, _ = self.get_widget_and_offset_at(event.x, event.y)
            if widget is not None and not widget.is_attached:
                self._select_state = None
                return
        elif isinstance(event, MouseUp) and (began := self._mouse_down_offset) is not None and event.screen_offset.y == began.y and abs(event.screen_offset.x - began.x) < 2:
            self._mouse_down_offset = event.screen_offset
        super()._forward_event(event)

    def on_screen_resume(self) -> None:
        self.app.sees_question()


@dataclass
class TurnView:
    """What the screen keeps of one turn. The next one begins with a new one."""

    # for the activity bar
    began: float = field(default_factory=time.monotonic)
    label: str = _WORKING
    detail: str = ""            # the call that is written or runs
    thinking: int = 0           # pieces of the thought that goes on
    away: bool = False          # the model server is gone, and koda waits for it
    stopping: bool = False      # the user has stopped it
    failed: bool = False
    noted: list[str] = field(default_factory=list)          # by the agent, for later sessions. The person is told at the end, or the notice would cover the card that comes next

    # what stands in the conversation, without the question
    widgets: list = field(default_factory=list)
    answer_from: int = 0                        # where in it the answer begins
    called: bool = False                        # the running reply has asked for a tool, so its words are no answer
    prose_md: Markdown | None = None            # the paragraph that is being written
    prose_text: str = ""
    prose_stream: object = None
    reply_md: Markdown | None = None            # the paragraph the running reply has begun in, and where. A retry takes back what came since
    reply_at: int = 0

    # steps
    group: ProcessGroup | None = None           # takes the next one
    prose_group: ProcessGroup | None = None     # in front of the paragraph. It takes a thought that arrives while that is written
    pictures: Pictures | None = None            # of the group
    pictured: dict[str, str] = field(default_factory=dict)      # the last one of each name, see is_new()
    steps: dict[str, StepLine] = field(default_factory=dict)            # of the calls that run, by their id
    crew: CrewGroup | None = None               # takes the next sub-agent
    agents: dict[str, AgentRow] = field(default_factory=dict)           # sub-agents by their key, see notes
    todos: list[dict] = field(default_factory=list)

    def goes_on(self) -> None:
        """The model writes or a tool begins, so what the bar said of the time before is over."""
        self.thinking, self.away = 0, False
        if not self.stopping:
            self.label = _WORKING

    def answer_starts(self) -> None:
        """Whatever is said from here on belongs to the next answer: a call or words of the user stand in front of it."""
        self.answer_from = len(self.widgets)

    @property
    def answered(self) -> bool:
        """Whether an answer stands at the end. After the last step a model can have said nothing more, and koda takes what it had said before."""
        return any(isinstance(w, Markdown) and w.source.strip() for w in self.widgets[self.answer_from:])


class SessionRun:
    """An open session: who plays its turns, and its part of the screen. Several can be at work side by side."""

    def __init__(self, app, ws, session, memory, auto_yes: bool, run_task_fn):
        self.runner = TuiTurnRunner(app, ws, session, memory, auto_yes, run_task_fn=run_task_fn)
        self.conv = VerticalScroll(classes="conversation", can_focus=False)         # the prompt turns its pages, and a click into it takes no keys away
        self.conv.display = False        # until the session is the active one. In the background it is written on all the same
        session.branch = session.branch or git_ref(ws.root)
        self.busy = False
        self.turn = TurnView()
        self.asked: list[ApprovalRequest | UserQuestion] = []       # by the agent. They wait until the session is on the screen, and for each other
        self.question: Question | None = None           # what stands above the prompt while it is
        self.unsent = ""                                # the text of the prompt while another session is on the screen, and requests that come back
        self.draft = ""                                 # a half-written request that has made room for a question of koda's own
        self.review_timer = None
        self.unread = False                             # it has an answer that nobody has seen
        self.away = self.news = False                   # whether the view stands further up, and whether something has come since it went there
        for moves in ("scroll_y", "virtual_size"):
            app.watch(self.conv, moves, lambda: app._on_scrolled(self), init=False)

    @property
    def session(self):
        return self.runner.session

    @property
    def queue(self) -> list[str]:
        """What was sent during the work. The agent takes it at its next step, and what comes after the answer is the next turn."""
        return self.runner.queue

    @property
    def state(self) -> str:
        """See widgets.STATES."""
        if self.asked:
            return "approval"
        if self.busy:
            return "running"
        return "failed" if self.turn.failed else "new" if self.unread else "left" if self.session.left else "idle"


class KodaTui(App):
    TITLE = "koda"
    COMMANDS = {Commands}
    BINDINGS = [
        Binding("ctrl+q", "graceful_quit", phrase("keys.quit"), priority=True),      # also while a dialog is open
        ("ctrl+b", "toggle_panel", phrase("keys.sessions")),
        ("ctrl+o", "view", phrase("keys.picture")),
        Binding("ctrl+c", "ctrl_c", phrase("keys.stop_or_quit"), priority=True, show=False),        # the prompt would take it for a copy
        Binding("escape", "esc", phrase("keys.stop"), show=False),
        Binding("ctrl+p", "command_palette", phrase("palette.name"), show=False, priority=True, tooltip=phrase("palette.search")),
    ]
    CSS = """
    #body { height: 1fr; }
    #main, #talk { width: 1fr; height: 1fr; }
    #viewer { width: 1fr; height: 1fr; align-horizontal: center; scrollbar-gutter: stable; scrollbar-size-vertical: 1; border: round $foreground 30%;
              border-title-color: $text-quiet; border-subtitle-color: $text-quiet; link-color: $text-quiet; link-style: none; }
    #viewer:focus { border: round $accent; }
    #conv_stack { width: 1fr; height: 1fr; }
    #session_panel { width: 30; height: 1fr; background: $panel; padding: 0 1; }
    #session_panel.-hidden { display: none; }
    #sp_title, #sp_list, #activity, #todo, CollapsibleTitle, .work-line, .crew-line, .not-run, .left-open, .diff-block { text-wrap: nowrap; text-overflow: ellipsis; }
    #sp_title { height: 1; text-style: bold; color: $text-accent; margin-bottom: 1; }
    #sp_list { height: 1fr; border: none; background: transparent; padding: 0; }
    OptionList > .option-list--option-highlighted, OptionList:focus > .option-list--option-highlighted { background: $row; color: $foreground; text-style: none; }
    MarkdownTableContent > .header { color: $text-primary; }
    #sp_list > .option-list--option-highlighted { background: $foreground 10%; color: $foreground; text-style: none; }
    #sp_list:focus > .option-list--option-highlighted { background: $row; }
    OptionList:ansi > .option-list--option-highlighted, #sp_list:ansi > .option-list--option-highlighted { background: ansi_blue; color: ansi_bright_white; }
    #sp_list > .option-list--option { padding: 0 0 1 0; }
    #sp_hint { height: auto; color: $text-quiet; }
    .question { height: auto; background: $surface; border: round $foreground 30%; border-title-color: $text-warning; border-title-style: bold; padding: 0 1; }
    .question:focus { border: round $warning; }
    #talk > .question { dock: bottom; max-height: 100%; overflow-y: auto; padding: 0 0 0 1; }           /* on the right stands the free column of its scroll bar */
    .question, .question VerticalScroll { scrollbar-size-vertical: 1; scrollbar-background: $surface; }
    #talk > .question, .question VerticalScroll { scrollbar-gutter: stable; scrollbar-size-horizontal: 0; }         /* or a line that is folded for the bar is what needs the bar */
    .question VerticalScroll { height: auto; margin: 0 0 1 0; }
    .question-body, .choice, .choice Static, .question-keys { height: auto; }
    .choice-number { width: 7; }
    .choice-title { max-width: 50%; padding: 0 1 0 0; }
    .choice-about { width: 1fr; }
    .choice.-chosen .choice-title { text-style: bold; }
    .choice:hover { background: $foreground 8%; }
    .question-keys { color: $text-quiet; margin: 1 0 0 0; }
    .question .command { height: auto; max-height: 8; margin: 0 0 1 0; padding: 0 1; background: $foreground 8%; }
    .question .command:focus { background: $foreground 8%; }
    .question.-tight .command { max-height: 3; margin: 0; }
    .question .pictures { margin: 0 0 1 0; padding: 0; }
    .question.-tight { border: none; border-top: solid $foreground 30%; }
    .question.-tight VerticalScroll { margin: 0; }
    .question.-tight .question-keys { margin: 0; }
    .conversation { width: 1fr; height: 1fr; padding: 0 1; }
    .welcome, .welcome-more { height: auto; }
    .welcome { padding: 1 0 0 2; }
    .welcome-more { margin: 1 0 0 0; }
    .left-open { height: 1; width: auto; max-width: 100%; }
    .trace { color: $text-quiet; padding: 0 0 0 2; margin: 0 0 1 0; }
    #prompt .text-area--placeholder { color: $text-quiet; }
    #prompt { height: auto; max-height: 10; min-width: 12; }          /* Textual cannot wrap a text into no cells at all */
    #path_picker { height: auto; max-height: 12; border: none; background: $panel; padding: 0 1; }
    #activity { height: 1; padding: 0 1; }
    ToastRack { dock: top; align: right top; margin: 1 1 0 0; }
    #statusline { height: 1; background: $panel; color: $text-quiet; padding: 0 1; }
    .user-turn { height: auto; padding: 1 2; margin: 1 0; border-left: thick $accent; background: $primary 28%; color: $text; text-style: bold; }
    .user-turn:ansi { background: ansi_white; color: ansi_black; }
    .diff-block { margin: 0 0 1 0; padding: 0 0 0 2; }
    .not-run { height: 1; padding: 0 0 0 2; margin: 0 0 1 0; color: $text-quiet; }
    .pictures { height: auto; margin: 0 0 1 0; padding: 0 0 0 2; color: $text-quiet; }
    .pictures:focus { color: $text; }
    .turn-footer { color: $text-quiet; margin: 0 0 1 0; }
    SessionPicker { align: center middle; }
    #session_dialog { width: 90%; max-width: 110; height: auto; max-height: 80%; border: thick $primary;
                      background: $surface; padding: 1 2; }
    #session_title { margin-bottom: 1; }
    #session_list { text-wrap: nowrap; text-overflow: ellipsis; }
    McpScreen { align: center middle; }
    #mcp_dialog { width: 90%; max-width: 110; height: auto; max-height: 80%; border: thick $primary;
                  background: $surface; padding: 1 2; }
    #mcp_title { margin-bottom: 1; }
    #mcp_dialog.-asks > OptionList, #mcp_dialog.-asks > Static, #mcp_dialog.-asks > #mcp_more { display: none; }
    #mcp_list { height: auto; max-height: 10; text-wrap: nowrap; text-overflow: ellipsis; }
    #mcp_more { margin-top: 1; scrollbar-size-vertical: 1; }
    #mcp_detail { color: $text-quiet; height: auto; }
    #mcp_dirs { color: $text-quiet; margin-top: 1; }
    McpAddScreen { align: center middle; }
    #mcp_add_dialog { width: 90%; max-width: 110; height: auto; border: thick $primary; background: $surface; padding: 1 2; }
    #mcp_add_title { text-style: bold; margin-bottom: 1; }
    #mcp_add_hint { color: $text-quiet; margin-bottom: 1; }
    InfoScreen { align: center middle; }
    ModelScreen { align: center middle; }
    #model_dialog { width: 90%; max-width: 100; height: auto; border: thick $primary; background: $surface; padding: 1 2; }
    #model_title, #model_form_title { margin-bottom: 1; text-style: bold; }
    #model_providers { height: auto; }
    #model_form { height: auto; }
    #model_form Input { margin-bottom: 1; }
    #model_hint { color: $text-quiet; }
    #info_dialog { width: 90%; max-width: 100; height: auto; max-height: 80%; border: thick $primary;
                   background: $surface; padding: 1 2; }
    #info_title { margin-bottom: 1; text-style: bold; }
    #info_scroll { height: auto; max-height: 100%; }
    #info_body { color: $text-quiet; height: auto; }
    ProcessGroup, StepLine { border: none; background: transparent; padding: 0; margin: 0; }
    ProcessGroup CollapsibleTitle, StepLine CollapsibleTitle { width: 1fr; color: $text-quiet; padding: 0; }
    ProcessGroup > Contents { padding: 0 0 0 2; }
    StepLine > Contents { padding: 0 0 0 2; }
    .work-line { color: $text-quiet; height: 2; border-top: solid $foreground 20%; }
    CollapsibleTitle:hover, .work-line:hover, .crew-line:hover, .left-open:hover { color: $text; background: transparent; }
    CollapsibleTitle:focus, .work-line:focus, .crew-line:focus, .agent-head:focus, .turn-footer:focus, .left-open:focus, .diff-block:focus { color: $text; background: $accent 30%; }
    .crew, .crew-rows, .agent-row, .agent-body { height: auto; }
    .crew-line, .agent-head { height: 1; }
    .crew-line { color: $text-quiet; }
    .crew.-several .crew-rows { border-left: solid $foreground 20%; padding: 0 0 0 1; }
    .agent-head:hover { background: $foreground 8%; }
    .agent-body { margin: 0 0 0 2; }
    .agent-task { color: $text-quiet; }
    .agent-head > .agent--works { color: $text-accent; }
    .agent-head > .agent--done { color: $text-success; }
    .agent-head > .agent--failed { color: $text-error; }
    .agent-head > .agent--asks, .agent-head > .agent--stopped { color: $text-warning; }
    .agent-head > .agent--waits, .agent-head > .agent--quiet { color: $text-quiet; }
    #todo { height: auto; max-height: 8; padding: 0 1; border-left: thick $accent; margin: 1 1 0 1; }
    StepLine Static { color: $text-quiet; }
    StepLine.-run CollapsibleTitle { color: $text-quiet; }
    StepLine.-fail CollapsibleTitle { color: $text-error; }
    ReasoningStep CollapsibleTitle { text-style: italic; }
    """

    def __init__(self, ws, session, memory, mcp_dirs: list | None, auto_yes: bool, run_task_fn=None,
                 model_name: str = "", settings=None, notice: str = "", window: int = 0, images: bool = True):
        """mcp_dirs: None for no servers. notice: what the user hears first."""
        super().__init__()
        self._ws = ws
        self._memory = memory
        self._notice = notice
        self._auto_yes = auto_yes
        self._run_task_fn = run_task_fn

        # Settings, model and servers hold for all sessions. /model and /mcp change them.
        self._settings = settings
        self._model_name = model_name         # the one that answers, which can be another than the settings name
        self._window = window                 # ... and its window, as the server says
        self._images = images
        self._mcp_dirs = mcp_dirs
        self._mcp: list = []
        self._mcp_tools: list = []
        self._mcp_left: list = []             # servers that a change in /mcp has replaced while a turn was at work
        self._mcp_connecting = bool(mcp_dirs)
        self._mcp_lock = asyncio.Lock()       # changes in a row come one after the other, or each would start servers the other knows nothing of

        self._runs: dict[str, SessionRun] = {}
        self._untold: list[tuple[str, str, str]] = []           # notices that wait, see _tell_beside(), and those of them that were told last
        self._told: list[tuple[str, str, str]] = []
        self._active_id = session.id
        self._new_run(session)

        self._pressed: dict[str, float] = {}  # when a key that wants a second press was last pressed, see _again()
        self._word = "", 0.0                  # what such a second press does, and until when that is said
        self._has_room = True                 # for the line that says what goes on
        self._last_key_at = 0.0               # wherever it went
        self._gauged = -1                     # what the server had counted when the gauge was drawn
        self._baseline: list | None = None    # tokens of what stands in front of every conversation, see _static_rows()
        self._path_index: list[str] = []
        self._path_index_at = 0.0
        self._picker_dismissed: str | None = None       # what stood there when the user closed the list
        self._picker_start = (0, 0)
        self._close_requested = False         # not _closing, which is Textual's
        self._thinking_visible = True
        self._gave_way = False                # the panel, to a picture
        self._narrow = False                  # the window has no room for the panel beside the conversation
        self._spin_i = 0
        self._commands: dict[str, tuple[str, object]] = {
            "/help": (phrase("command.does.help"), self._cmd_help),
            "/compact": (phrase("command.does.compact"), self._cmd_compact),
            "/undo": (phrase("command.does.undo"), self._cmd_undo),
            "/clear": (phrase("command.does.clear"), self._cmd_clear),
            "/resume": (phrase("command.does.resume"), self._cmd_resume),
            "/rename": (phrase("command.does.rename"), self._cmd_rename),
            "/mcp": (phrase("command.does.mcp"), self._cmd_mcp),
            "/status": (phrase("command.does.status"), self._cmd_status),
            "/context": (phrase("command.does.context"), self._cmd_context),
            "/model": (phrase("command.does.model"), self._cmd_model),
            "/memory": (phrase("command.does.memory"), self._cmd_memory),
            "/remember": (phrase("command.does.remember"), self._cmd_remember),
            "/theme": (phrase("command.does.theme"), self._cmd_theme),
            "/lang": (phrase("command.does.lang"), self._cmd_lang),
            "/thinking": (phrase("command.does.thinking"), self._cmd_thinking),
            "/exit": (phrase("command.does.exit"), self._cmd_exit),
            "/quit": (phrase("command.does.exit"), self._cmd_exit),
        }

    # --- sessions ---

    @property
    def _active(self) -> SessionRun:
        return self._runs[self._active_id]

    @property
    def runner(self) -> TuiTurnRunner:
        return self._active.runner

    @property
    def _at_work(self) -> bool:
        """Whether a turn runs in any session."""
        return any(r.busy for r in self._runs.values())

    def _new_run(self, session) -> SessionRun:
        run = SessionRun(self, self._ws, session, self._memory, self._auto_yes, self._run_task_fn)
        self._runs[session.id] = run
        return run

    def _run_of(self, msg: SessionMessage) -> SessionRun | None:
        """Only legacy messages without an address belong to the foreground session."""
        session_id, owner = getattr(msg, "session_id", ""), getattr(msg, "owner", None)
        run = self._runs.get(session_id) if session_id else self._active
        if run is None or owner is not None and owner is not run.runner.owner:
            return None
        return run

    async def on_event(self, event) -> None:
        if isinstance(event, Key):
            self._last_key_at = event.time
            if not event.is_forwarded and self._for_the_prompt(event):
                if not self.query_one("#main").display:
                    self._close_viewer()
                card, prompt = self._active.question, self.query_one("#prompt", PromptArea)
                number = event.character.isdecimal() and card is not None and card.field is None         # it answers from everywhere, whatever stands in the prompt
                before = card.typed() if self.focused is card and card is not None else ""
                goes = card if number else self._pen            # at once, because the next letters are on their way: who types while koda starts, or a keyboard that writes whole words
                self._leaves_panel(goes) if self.query_one(SessionPanel).in_use else self.screen.set_focus(goes)
                if before:
                    prompt.insert(before)
        await super().on_event(event)

    # --- the window ---

    def compose(self) -> ComposeResult:
        with Horizontal(id="body"):
            yield SessionPanel(self._ws.root.name, id="session_panel")
            with Vertical(id="main"):
                with Vertical(id="talk"):
                    with Vertical(id="conv_stack"):
                        yield self._active.conv
                    yield Static("", id="todo", markup=False)
                yield Fitted(self._show_activity, id="activity")
                yield Fitted(self._refresh_statusline, id="statusline")
                yield OptionList(id="path_picker")
                yield PromptArea(id="prompt", tab_behavior="focus", placeholder=_HINT)
            yield Viewer()
        yield Footer()

    def get_default_screen(self) -> Screen:
        return KodaScreen(id="_default")

    def get_driver_class(self):
        return driver(super().get_driver_class())

    def notify(self, message: str, *, title: str = "", severity="information", timeout=None, markup: bool = False) -> None:
        """Without markup: a message can hold brackets of its own, such as [provider=…], and Rich would end koda over them."""
        if severity != "information":
            timeout = timeout or _WARNING_S
        super().notify(message, title=title, severity=severity, timeout=timeout, markup=markup)

    def _tell_beside(self, message: str, title: str = "") -> None:
        """A notice that has nothing to do with what somebody is just asked. It would cover the card, so it waits for the answer."""
        self._untold.append((message, title, "information"))
        self._tell_untold()

    def _tell_untold(self) -> None:
        if self._untold and self._active.question is None:
            self._told, self._untold = self._untold, []
            for message, title, severity in self._told:
                self.notify(message, title=title, severity=severity)

    def _notices_give_way(self) -> None:
        """To a card that comes up. Behind it come back those that somebody has to know, and has hardly had the time to read."""
        for notice in list(self._notifications):
            its = notice.message, notice.title, notice.severity
            if notice.time_left > 1 and (its in self._told or notice.severity != "information"):
                self._untold.append(its)
        self.clear_notifications()

    def on_mount(self) -> None:
        self.register_theme(KODA_DARK)
        chosen = self._settings.koda_theme if self._settings is not None else ""
        self.theme = chosen if chosen in self.available_themes else KODA_DARK.name
        self.theme_changed_signal.subscribe(self, lambda _: self._sync_activity() or self._refresh_statusline())         # their colors are those of the moment they were written
        self._active.conv.display = True
        for part in ("#activity", "#todo", "#path_picker"):
            self.query_one(part).display = False
        self._activity_timer = self.set_interval(0.125, self._tick_activity, pause=True)
        self._makes_way(self.size.width)
        self.refresh_panel()
        prompt = self.query_one("#prompt", PromptArea)
        prompt.commands = self._commands
        prompt.focus()
        if self._active.session.turns:        # koda --resume or --continue
            self.call_later(self._replay_history, self._active)
        else:
            self._active.conv.mount(self._welcome(self._active))
            self._active.conv.anchor()          # near the prompt, where one looks
        if self._notice:
            self.notify(self._notice, severity="warning")
        if self._active.session.transcript.damaged:
            self.notify(phrase("session.damaged", session=self._active_id), severity="warning")
        if chosen and chosen not in self.available_themes:
            self.notify(phrase("theme.unknown", theme=chosen), severity="warning")
        if self._mcp_dirs:
            self._mcp_work(self._connect_all_mcp)

    def _makes_way(self, width: int) -> None:
        """The list of sessions, where a window is too narrow for it and the conversation. Ctrl+B opens it there, and it stands as somebody has put it until the window is wide again."""
        if (narrow := width < _NARROW) != self._narrow:
            self._narrow, panel = narrow, self.query_one(SessionPanel)
            if narrow and panel.has_focus_within:
                self._pen.focus()
            self._gave_way = self._gave_way and not narrow
            panel.set_class(narrow, "-hidden")

    def on_resize(self, event: Resize) -> None:
        self._makes_way(event.size.width)           # self.size is still that of before
        self.call_after_refresh(self._sync_activity)
        self.call_after_refresh(self._refresh_statusline)
        self.call_after_refresh(self._make_room, True)

    @property
    def finds(self) -> list[tuple[str, str, Callable]]:
        """What Ctrl+P knows: (name, what it does, function that does it)."""
        screenshot = phrase("palette.screenshot"), phrase("palette.screenshot_about"), lambda: self.set_timer(0.1, self.deliver_screenshot)
        return [*((name, about, partial(self.takes, name)) for name, about in self.commands.items()), screenshot]

    @property
    def commands(self) -> dict[str, str]:
        """koda's own, and what they do. Two names of the same thing count as one."""
        first = {}
        for name, (about, does) in self._commands.items():
            first.setdefault(does, (name, about))
        return dict(first.values())

    def takes(self, command: str) -> None:
        """One was picked from a list. It goes the way of what is written, and stops at the prompt where it needs words."""
        if command in _WANT_WORDS:          # what stands there makes room, or it would be part of the name
            run, prompt = self._active, self.query_one("#prompt", PromptArea)
            run.draft = "\n".join(filter(None, [run.draft, prompt.text]))
            prompt.text = f"{command} "
            prompt.move_cursor(prompt.document.end)
            prompt.focus()
        else:
            self.post_message(PromptArea.Submitted(command))

    def action_command_palette(self) -> None:
        if not CommandPalette.is_open(self):
            self.push_screen(CommandPalette(id="--command-palette", placeholder=phrase("palette.search")))

    # --- the status line and what takes up the window of the model ---

    @property
    def _meter(self) -> str:
        return settings_key(self._settings, self._model_name) if self._settings else ""

    @property
    def _ctx_budget(self) -> int:
        """The window the agent works with, which finds it out by itself at every turn."""
        if self._settings is None:
            return DEFAULT_CONTEXT_BUDGET
        known = window_of(self._settings, self._model_name) or DEFAULT_CONTEXT_BUDGET
        return min(known, self._window or known)

    @staticmethod
    def _k(n: int) -> str:
        return f"{n / 1000:.1f}k" if n < 10_000 else f"{n // 1000}k"

    def _static_rows(self) -> list[tuple[str, int, str, str]]:
        """What stands in front of every conversation: (name, tokens as koda estimates them, note, command for it)."""
        if self._baseline is not None:
            return self._baseline
        try:
            from langchain_core.messages import SystemMessage

            from ..agent.context import count_tokens, schema_tokens
            from ..agent.run import system_prompt, tools_of
            from ..skills import load_skills

            def size(*parts) -> int:
                return count_tokens([SystemMessage(system_prompt("koda", *parts))])

            skills, builtin = load_skills(self._ws.root), tools_of(self.runner.session, self._ws, images=self._images, settings=self._settings)
            base, with_skills = size(), size(skills)            # the differences are what the skills and the memory take
            with_memory = size(skills, None, self._memory.read())
            items = sum(len(self._memory.items(k)) for k in SCOPES)
            self._baseline = [
                (phrase("context.part.system_prompt"), base, "", ""),
                (phrase("context.part.own_tools"), schema_tokens(builtin), phrase("context.count", n=len(builtin)), ""),
                (phrase("context.part.mcp_tools"), schema_tokens(self._mcp_tools), phrase("context.count", n=len(self._mcp_tools)), "/mcp"),
                (phrase("context.part.skills"), with_skills - base, phrase("context.count", n=len(skills)) if skills else phrase("context.no_skills"), ""),
                (phrase("context.part.memory"), with_memory - with_skills, phrase("memory.items", n=items), "/memory"),
            ]
        except Exception:
            self._baseline = []         # the gauge does without
        return self._baseline

    def _context_rows(self, run: SessionRun) -> list[tuple[str, int, str, str]]:
        """The parts of /context. Together they are _ctx_tokens(), as the gauge has it."""
        rows = self._static_rows()
        talk = max(0, self._ctx_tokens(run) - sum(tok for _, tok, _, _ in rows))
        from ..agent.context import full_from
        left = max(0, full_from(self._ctx_budget, local=self._settings is not None and self._settings.primary == "local") - self._ctx_tokens(run))
        return [*rows, (phrase("context.part.conversation"), talk, phrase("context.until_compact", tokens=self._k(left)), "/compact")]

    def _grid_cells(self, rows: list) -> list[int]:
        """Cells of the picture for each part, one at least. What that is too many the largest gives up."""
        per = (self._ctx_budget / _GRID_CELLS) or 1
        cells = [max(1, round(tok / per)) if tok > 0 else 0 for _, tok, _, _ in rows]
        while sum(cells) > _GRID_CELLS:
            cells[cells.index(max(cells))] -= 1
        return cells

    def _ctx_tokens(self, run: SessionRun) -> int:
        """Of the next prompt: what the server counted last, or an estimate before the first answer and behind a cut."""
        from ..agent.context import count_tokens
        transcript = run.session.transcript
        meter = self._meter
        return transcript.counted_by(meter) or int((sum(tok for _, tok, _, _ in self._static_rows()) + count_tokens(transcript.view())) * transcript.ratio_for(meter))

    def _statusline_text(self) -> Text:
        """In a narrow window the branch goes first, then the servers, then the drawing of the gauge."""
        run = self._active
        waiting = sum(bool(r.asked) for r in self._runs.values() if r is not run)
        self._gauged = run.session.transcript.counted_by(self._meter)
        used, budget = self._ctx_tokens(run), self._ctx_budget
        ratio = min(1.0, used / budget) if budget else 0.0
        color = self._theme_color("text-success" if ratio < 0.5 else "text-warning" if ratio < 0.8 else "text-error")
        filled = round(ratio * _GAUGE_CELLS)
        parts: dict[str, tuple[str, str]] = {}
        if waiting:     # a narrow window has no panel to say so. The branch and the servers make room for it
            parts["waiting"] = phrase("statusline.others_wait", n=waiting) if waiting > 1 else phrase("statusline.another_waits"), f"bold {self._theme_color('text-warning')}"
        parts |= {"model": (self._model_name or phrase("model.none"), "bold"), "mode": self._asks()}
        if (branch := run.session.branch) and not waiting:
            parts["branch"] = f"⎇ {branch}", self._quiet
        if self._mcp_dirs and not waiting:
            parts["mcp"] = self._mcp_text(), self._quiet
        parts |= {"context": (f"  {phrase('statusline.context')} ", self._quiet), "gauge": ("█" * filled + "░" * (_GAUGE_CELLS - filled) + " ", color), "used": (f"{ratio:.0%}", f"bold {color}")}
        width = next((line.content_size.width for line in self.query("#statusline")), 0) or 1_000         # it is drawn once before it has a place
        for leaves in ("", "branch", "mcp", "gauge", "context", "mode", "waiting"):
            parts.pop(leaves, None)
            t = Text()
            for name, (text, style) in parts.items():
                t.append("  " if name == "used" and "context" not in parts else " · " if t and name not in ("context", "gauge", "used") else "", style=self._quiet)
                t.append(text, style=style)
            if t.cell_len <= width:
                break
        return t

    def _asks(self) -> tuple[str, str]:
        """(how much koda asks before it changes or runs something, how that looks): after a wide yes nobody should believe hours later that it still asks."""
        loud = self._theme_color("text-warning")
        if self._auto_yes:
            return phrase("statusline.asks_nothing"), loud
        kinds = [scope.kind for scope in self._granted]
        wide = [phrase(f"statusline.free.{kind}") for kind in ("edits", "shell") if kind in kinds]
        some = [phrase("statusline.free.commands")] * bool({"same", "commands"} & {*kinds} and "shell" not in kinds) + [phrase("statusline.free.tools")] * ("tool" in kinds)
        if not kinds:
            return phrase("statusline.asks"), self._quiet
        return phrase("statusline.not_asked", what=", ".join([*wide, *some])), loud if wide else self._quiet

    @property
    def _granted(self) -> list:
        """What the person has allowed for this session."""
        grants = getattr(self.runner.approver, "grants", None)
        return grants.scopes if grants else []

    def _mcp_text(self) -> str:
        if self._mcp_connecting:
            return phrase("statusline.mcp_connecting")
        failed = sum(1 for s in self._mcp if s.error and s.enabled)
        return phrase("statusline.mcp_failed", n=len(self._mcp_tools), failed=failed) if failed else phrase("statusline.mcp", n=len(self._mcp_tools))

    def _refresh_statusline(self) -> None:
        for line in self.query("#statusline"):          # none while koda closes
            line.update(self._statusline_text())

    # --- /status, /context and /model ---

    def _active_model(self) -> tuple[str, str, str]:
        """(provider, name, address)"""
        st = self._settings
        if st is None:
            return "", self._model_name, ""
        name, base_url, _ = st.in_use
        return st.provider, self._model_name or name, base_url

    def _section_text(self, sections: list, footer: str = "") -> Text:
        muted, accent = self._quiet, self._theme_color("text-accent")
        t = Text()
        for i, (head, rows) in enumerate(sections):
            t.append("\n" if i else "")
            t.append(f"{head}\n", style=f"bold {accent}")
            for label, value in rows:
                t.append("  " + _pad(label, 16), style=muted)
                t.append(f"{value}\n")
        if footer:
            t.append(f"\n{footer}", style=muted)
        return t

    async def _cmd_status(self, arg: str) -> None:
        st, s = self._settings, self.runner.session
        provider, model, base_url = self._active_model()
        mcp = "  ".join(phrase("status.server", server=x.name, n=len(x.tools)) if x.enabled and not x.error
                        else phrase("status.server_failed" if x.enabled else "status.server_off", server=x.name) for x in self._mcp) \
            or phrase("status.servers_connecting" if self._mcp_connecting else "status.no_servers")
        open_ids = ", ".join(phrase("status.session_at_work", session=r.session.id) if r.busy else r.session.id for r in self._runs.values())
        items = sum(len(self._memory.items(k)) for k in SCOPES)
        sections = [
            (phrase("status.part.session"), [
                ("ID", f"{s.id} · {phrase('session.turns', n=len(s.turns))}"),
                (phrase("status.row.title"), s.title or phrase("status.no_title")),
                (phrase("status.row.branch"), s.branch or phrase("status.no_branch")),
                (phrase("status.row.open_sessions"), phrase("status.open_sessions", n=len(self._runs), sessions=open_ids)),
            ]),
            (phrase("status.part.model"), [
                (phrase("status.row.model"), f"{model} ({provider or '?'})"),
                (phrase("status.row.address"), base_url or phrase("status.no_address")),
                (phrase("status.row.thinking"), f"{self._thinking()} · {phrase('status.structured', method=getattr(st, 'structured_method', '?'))}"
                                                + (" · Responses API" if provider == "openai" and getattr(st, "use_responses_api", False) else "")),
            ]),
            (phrase("status.part.environment"), [
                (phrase("status.row.approval"), self._granted_text()),
                (phrase("status.row.sandbox"), guard()),
                ("MCP", mcp),
                (phrase("status.row.workspace"), str(self._ws.root)),
                (phrase("status.row.running"), " · ".join(still_up()) or phrase("status.nothing_running")),
                (phrase("status.row.memory"), phrase("memory.items", n=items)),
            ]),
        ]
        self.push_screen(InfoScreen(phrase("status.title"), self._section_text(sections, phrase("status.see_context"))))

    def _granted_text(self) -> str:
        return phrase("status.allowed", what=", ".join(scope.label for scope in self._granted)) if self._granted else self._asks()[0]

    async def _cmd_context(self, arg: str) -> None:
        run, budget = self._active, self._ctx_budget
        rows = self._context_rows(run)
        cells = self._grid_cells(rows)
        used = sum(tok for _, tok, _, _ in rows)
        colors = [self._theme_color(c) for c in _CTX_COLORS]
        dim = muted = self._quiet

        t = Text()
        t.append(f"  {self._model_name or phrase('model.none')}  ", style="bold")
        t.append(f"{phrase('context.used', used=self._k(used), all=self._k(budget))}  ", style="bold")
        t.append(f"({used / budget:.0%})\n\n", style=f"bold {muted}")

        painted = [colors[i % len(colors)] for i, n in enumerate(cells) for _ in range(n)]
        for r in range(_GRID_ROWS):
            t.append("  ")
            for c in range(_GRID_COLS):
                i = r * _GRID_COLS + c
                if i < len(painted):
                    t.append("█", style=painted[i])
                else:
                    t.append("░", style=dim)
            t.append("\n")
        t.append(f"  {phrase('context.one_cell', tokens=self._k(round(budget / _GRID_CELLS)))}\n\n", style=muted)

        for i, (name, tok, note, cmd) in enumerate(rows):
            t.append("  █ ", style=colors[i % len(colors)])
            t.append(_pad(name, 16))
            t.append(_pad(self._k(tok), 8), style="bold")
            t.append(_pad(f"{tok / budget:.1%}", 9), style=muted)
            t.append(_pad(note, 18) if cmd else note, style=muted)
            t.append(cmd, style=self._theme_color("text-accent"))
            t.append("\n")
        free = max(0, budget - used)
        t.append("  ░ ", style=dim)
        t.append(_pad(phrase("context.part.free"), 16))
        t.append(_pad(self._k(free), 8), style="bold")
        t.append(f"{free / budget:.1%}", style=muted)
        t.append("\n\n  " + phrase("context.counted" if run.session.transcript.counted_by(self._meter) else "context.estimated"), style=muted)
        self.push_screen(InfoScreen(phrase("context.title"), t))

    def _thinking(self) -> str:
        """How hard the agent is asked to think."""
        effort = self._settings.effort if self._settings else ""
        return {"": phrase("thinking.by_model"), "none": phrase("thinking.off")}.get(effort, f"effort={effort}")

    def _set_effort(self, effort: str) -> None:
        self._settings = self._settings.model_copy(update={"reasoning_effort": "none" if effort == "off" else effort})
        self.notify(phrase("thinking.turned_off") if effort == "off" else phrase("thinking.effort", effort=effort))

    async def _cmd_model(self, arg: str) -> None:
        """Without an argument it asks for provider, name, address and key one after the other."""
        if self._settings is None:
            self.notify(phrase("model.no_settings"), severity="warning")
            return
        if not arg:
            self.push_screen(ModelScreen(self._settings), self._apply_model_form)
            return
        words = arg.split()
        opts = dict(w.split("=", 1) for w in words if "=" in w)
        names = [w for w in words if "=" not in w]
        if (effort := opts.pop("effort", "")) and not names and not opts:
            self._set_effort(effort)
            return
        if len(names) != 1 or effort:
            self.notify(phrase("model.usage"), severity="warning")
            return
        self._switch_model(names[0], opts.get("provider", ""), opts.get("base_url", ""), opts.get("key", ""))

    def _apply_model_form(self, result) -> None:
        if result:
            self._switch_model(result["model"], result["provider"], result["base_url"], result["api_key"])

    def _switch_model(self, model: str, provider: str, base_url: str, api_key: str) -> None:
        try:
            new = switch_model(self._settings, model, provider=provider, base_url=base_url, api_key=api_key)
        except Exception as e:
            self.notify(phrase("model.not_switched", error=reasons(e) if isinstance(e, ValidationError) else e), severity="error")
            return
        if new.provider not in ("local", "custom") and not new.cloud_key:
            self.notify(phrase("model.no_key", address=new.base_url), severity="warning")
            return
        if new.provider == "anthropic" and (text := claude.missing()):
            self.notify(text, severity="warning")
            return
        self._settings = new
        self._model_is(new, new.in_use[0], 0, True)
        self._look_at_model(switched=True)

    def _ask_local_server(self) -> None:
        """It may have been started, stopped or given another model since the last look, and the status line names the model that answers."""
        if self._settings is not None and self._settings.primary == "local":
            self._look_at_model()

    def _look_at_model(self, switched: bool = False) -> None:
        """switched: the user waits for a word about it. No worker, because koda would have to wait for a busy server when it closes."""
        def look(settings) -> None:
            try:
                self._check_model(settings, switched)
            except Exception:       # koda is being closed, and there is no screen left to tell
                pass

        threading.Thread(target=look, args=(self._settings,), daemon=True, name="koda-model").start()

    def _check_model(self, settings, switched: bool) -> None:
        tell = partial(self.call_from_thread, self.notify)
        try:
            fitted, served, text = match_local_server(settings)
        except Exception as e:      # an address that is none, for one
            if switched:
                tell(phrase("model.not_checked", why=unforeseen(e)), severity="error")
            return
        if settings.primary == "local" and not served.id and not switched:         # it is away, and what is known of it stays
            return
        name, url, _ = fitted.in_use
        self.call_from_thread(self._model_is, settings, name, fitted.context_budget_tokens, served.can_read_images(fitted))
        if switched:
            tell(phrase("model.switched", model=name, address=url) + (f"\n{text}" if text else ""), severity="warning" if text else "information")

    def _model_is(self, settings, name: str, window: int, images: bool) -> None:
        if settings is self._settings:      # not after yet another /model
            if images != self._images:
                self._images, self._baseline = images, None
            self._model_name, self._window = name, window
            self._refresh_statusline()

    # --- MCP servers. Workers on the app's own loop, because koda would have to wait for a thread when it closes ---

    def _mcp_work(self, work, *args) -> None:
        """Goes on in the background. Whatever is wrong with the settings, it must not end koda and with it the turns of all sessions."""
        async def go() -> None:
            try:
                await work(*args)
            except Exception as e:
                self.notify(phrase("mcp.failed", why=unforeseen(e)), severity="error")

        self.run_worker(go(), group="mcp")

    async def _connect_all_mcp(self) -> None:
        async with self._mcp_lock:
            before = self._mcp
            try:
                self._mcp = await connect_mcp(self._mcp_dirs, cwd=self._ws.root, before=before, in_use=self._at_work)
            except Exception as e:  # the adapter is not installed, for one. koda goes on with its own tools
                self.notify(phrase("mcp.unavailable", error=e), severity="warning")
            self._mcp_left += [s for s in before if s not in self._mcp or not s.enabled]
            self.post_message(McpLoaded(self._mcp))
        await self._close_left()

    async def _close_left(self) -> None:
        """A turn keeps the tools it began with, so what /mcp has replaced or switched off for good ends when none is at work."""
        if self._at_work:
            return
        left, self._mcp_left = self._mcp_left, []
        for server in left:
            if server not in self._mcp:         # one that is still in the list may have been switched on again
                server.enabled = False
        await asyncio.gather(*(disconnect_server(s) for s in left))

    async def _reconnect_mcp(self, server) -> None:
        await connect_server(server)
        self.post_message(McpLoaded(self._mcp))

    async def _disconnect_mcp(self, server) -> None:
        await disconnect_server(server)
        self.post_message(McpLoaded(self._mcp))

    @on(McpLoaded)
    def _on_mcp_loaded(self, msg: McpLoaded) -> None:
        self._mcp = msg.servers
        self._mcp_connecting = False
        self._apply_mcp()
        failed = [s.name for s in self._mcp if s.error and s.enabled]
        windows = [screen for screen in self.screen_stack if isinstance(screen, McpScreen)]         # also below the dialog that adds a server
        if failed and not windows:          # there it is seen
            self.notify(phrase("mcp.not_connected", servers=", ".join(failed)), severity="warning")
        for server in self._mcp:
            if server.left_out and server.enabled:
                self.notify(phrase("mcp.left_out", server=server.name, tools=", ".join(server.left_out)), severity="warning")
        for screen in windows:
            screen.refresh_servers(connecting=False, servers=self._mcp)

    def _apply_mcp(self) -> None:
        """The tools hold from the next turn on."""
        self._mcp_tools = [t for s in self._mcp for t in s.active_tools]
        self._baseline = None
        self._refresh_statusline()

    async def _cmd_mcp(self, arg: str) -> None:
        def reconnect(server) -> None:
            if server.broken:           # its settings may have been put right meanwhile
                self._mcp_work(self._reload_mcp, phrase("mcp.reconnecting", server=server.name))
                return
            server.enabled = True
            self.notify(phrase("mcp.reconnecting", server=server.name))
            self._mcp_work(self._reconnect_mcp, server)

        def toggle(server) -> None:
            # Off closes the session too, with the process of a stdio server. The list of tools changes at once.
            if server.enabled:
                server.enabled = False
                self._apply_mcp()
                self._mcp_work(self._disconnect_mcp, server)
            else:
                reconnect(server)

        def add() -> None:
            def added(given) -> None:
                if given:
                    self._mcp_work(self._add_mcp, *given)

            self.push_screen(McpAddScreen(), added)

        def delete(server) -> None:
            self._mcp_work(self._delete_mcp, server)

        def persist(server) -> None:
            self._mcp_work(self._persist_mcp, server)

        self.push_screen(McpScreen(self._mcp, list(self._mcp_dirs or []), self._mcp_connecting,
                                   toggle, reconnect, add, delete, persist))

    # --- what /mcp adds, deletes and switches for good: the settings file is written, then what has changed is connected or closed ---

    async def _reload_mcp(self, note: str) -> None:
        self.notify(note)
        if self._mcp_dirs:
            await self._connect_all_mcp()

    async def _add_mcp(self, text: str, name: str) -> None:
        from ..mcpcli import spec_from_text

        try:
            name, spec = spec_from_text(text, name)
            path = write_config(config_path(name, "user", self._ws.root), name, spec)
        except (OSError, ValueError) as e:
            self.notify(phrase("mcp.not_added", error=e), severity="error", timeout=6)
            return
        await self._reload_mcp(phrase("mcp.added", server=name, path=path))

    def _no_file(self, server) -> None:
        """One that cannot be read stands in the list by its own name, with the reason."""
        self.notify(phrase("mcp.not_saved", error=server.error) if server.broken else phrase("mcp.no_file", server=server.name), severity="warning")

    async def _delete_mcp(self, server) -> None:
        try:
            path = remove_config(server.name, self._ws.root)
        except (OSError, ValueError) as e:
            self.notify(phrase("mcp.not_deleted", error=e), severity="error")
            return
        if path is None:
            self._no_file(server)
            return
        await self._reload_mcp(phrase("mcp.deleted", server=server.name))

    async def _persist_mcp(self, server) -> None:
        """On or off in the settings file, for later runs too. d only switches this session."""
        path = find_config(server.name, self._ws.root)
        if path is None:
            self._no_file(server)
            return
        on = not server.enabled
        try:
            set_enabled(path, server.name, on)
        except (OSError, ValueError) as e:
            self.notify(phrase("mcp.not_saved", error=e), severity="error")
            return
        server.enabled = on
        await self._reload_mcp(phrase("mcp.turned_on" if on else "mcp.turned_off", server=server.name))

    def get_css_variables(self) -> dict[str, str]:
        """Of the theme, with texts that can be read: in some themes koda's own words were as pale as 1.1 to 1."""
        variables = super().get_css_variables()
        self.theme_variables = variables | for_texts(variables)
        return self.theme_variables

    @property
    def _quiet(self) -> str:
        return self._theme_color(QUIET)

    def _theme_color(self, name: str) -> str:
        """The color a theme has for something. The ANSI themes name colors of the terminal, which Rich knows without the prefix."""
        return self.theme_variables.get(name, name).removeprefix("ansi_")

    # --- the panel of the sessions ---

    def _open_rows(self) -> list[dict]:
        """As Session.summaries() has them, but without a look at the disk, and with the state of each."""
        return [tamed({**run.session.summary(), "state": run.state}) for run in self._runs.values()]

    def _panel_rows(self) -> list[dict]:
        """The stored sessions and the open ones, which may not be stored yet, the newest first."""
        rows = {r["id"]: tamed({**r, "state": "left" if r["left"] else "idle"}) for r in Session.summaries(self._ws.root)}
        rows |= {row["id"]: row for row in self._open_rows()}
        return sorted(rows.values(), key=lambda r: r["updated"], reverse=True)

    def refresh_panel(self) -> None:
        self.query_one(SessionPanel).refresh_sessions(self._panel_rows(), self._active_id, self._spin())

    def action_toggle_panel(self) -> None:
        """Into the list, to the session that needs the person if there is one. From there it closes the list."""
        panel = self.query_one(SessionPanel)
        if panel.has_class("-hidden") or not panel.in_use:
            waits = next((id for state in ("approval", "new") for id, run in self._runs.items() if run.state == state and run is not self._active), self._active_id)
            panel.remove_class("-hidden")
            panel.take_keys(waits)
        else:
            panel.add_class("-hidden")
            self._pen.focus()
        self._gave_way = False          # from now on it stands as the user wants it
        self.call_after_refresh(self._refresh_statusline)

    def _leaves_panel(self, to: Widget | None = None) -> None:
        """In a narrow window the list has come up for this one look. to: where the keys go, None for where one writes."""
        if self._narrow:
            self.query_one(SessionPanel).add_class("-hidden")
            self.call_after_refresh(self._refresh_statusline)
        self.screen.set_focus(to or self._pen)

    @on(SessionPanel.Resume)
    async def _on_panel_resume(self, msg: SessionPanel.Resume) -> None:
        await self._switch_to(msg.session_id)
        self._leaves_panel()

    @on(SessionPanel.New)
    async def _on_panel_new(self, msg: SessionPanel.New) -> None:
        await self._cmd_clear("")
        self._leaves_panel()

    @on(SessionPanel.Delete)
    def _on_panel_delete(self, msg: SessionPanel.Delete) -> None:
        run = self._runs.get(msg.session_id)
        if msg.session_id == self._active_id:
            self.notify(phrase("session.delete_not_this"), severity="warning")
            return
        if run is not None and run.busy:
            self.notify(phrase("session.delete_not_at_work"), severity="warning")
            return
        try:
            expected = (run.session if run else Session(self._ws.root, msg.session_id)).revision()
        except OSError as e:
            self.notify(phrase("session.not_deleted", error=e), severity="error")
            return

        def done(ok) -> None:
            run = self._runs.get(msg.session_id)        # the user can have had a look into it meanwhile
            if not ok or run is not None and (run.busy or run is self._active):
                return
            try:
                removed = Session.delete(self._ws.root, msg.session_id, expected=expected)
            except SessionBusy as e:
                self.notify(said(e), severity="warning")
            except OSError as e:
                self.notify(phrase("session.not_deleted", error=e), severity="error")
            else:
                # An unsuccessful delete must leave this window's conversation and jobs alone.
                if run is not None:
                    self._runs.pop(msg.session_id, None)
                    run.runner.leave()
                    run.runner.cancel_review()
                    self.run_worker(run.session.jobs.end())
                    run.conv.remove()
                if removed:
                    self.notify(phrase("session.deleted", name=named(about)))
            self.refresh_panel()

        # Another window might already have advanced the saved session beyond this window's open view.
        rows = Session.summaries(self._ws.root) if any(expected) else self._open_rows()
        about = next((tamed(row) for row in rows if row["id"] == msg.session_id), None)
        if about is None:
            return
        body = phrase("session.delete_asked", name=named(about), requests=phrase("session.turns", n=about["turns"]), when=ago(about["updated"]))
        self._ask(self._active, partial(confirmation, phrase("session.delete_title"), body, phrase("session.delete")), done)

    async def _switch_to(self, session_id: str) -> None:
        """An open session goes on as it is, any other is loaded and written on the screen."""
        if session_id == self._active_id:
            self._pen.focus()
            return
        run = self._runs.get(session_id)
        if run is None:
            try:
                session = Session.load(self._ws.root, session_id)
            except FileNotFoundError:
                ids = ", ".join(Session.list_ids(self._ws.root))
                text = phrase("session.not_found", session=session_id, sessions=ids) if ids else phrase("session.no_sessions", session=session_id)
                self.notify(text, severity="warning")
                return
            except Exception as e:      # a file that is broken or not koda's
                self.notify(phrase("session.unreadable", session=session_id, why=unforeseen(e)), severity="error")
                return
            run = await self._mount_run(session)
            if session.transcript.damaged:
                self.notify(phrase("session.damaged", session=session.id), severity="warning")
        await self._activate(run)

    async def _mount_run(self, session) -> SessionRun:
        run = self._new_run(session)
        await self.query_one("#conv_stack", Vertical).mount(run.conv)
        if session.turns:
            await self._replay_history(run)
        else:
            await run.conv.mount(self._welcome(run))
        return run

    def _welcome(self, run: SessionRun) -> Welcome:
        rows = [row for row in self._panel_rows() if row["turns"]]
        return Welcome(from_home(str(self._ws.root)), run.session.branch, not self._auto_yes, [row for row in rows if row["state"] == "left"], not rows)

    async def _activate(self, run: SessionRun) -> None:
        prompt = self.query_one("#prompt", PromptArea)
        if run is not self._active:         # every session keeps its own half-written request
            self._active.unsent = prompt.text
            prompt.clear()
            self._close_viewer()
        self._active.conv.display = False
        self._active_id, run.unread = run.session.id, False
        run.conv.display = True
        run.conv.anchor()
        self._put_back(run)
        self._show_question()
        self._refresh_statusline()
        self._sync_activity()
        self._pen.focus()
        self.refresh_panel()
        self.refresh_bindings()
        self._show_asked(run)

    # --- the activity bar: what goes on, and for how long ---

    def _begin(self, run: SessionRun, label: str = _WORKING) -> None:
        """The session has something to do. What is sent to it from now on waits."""
        for w in run.turn.widgets:          # of an answer that has been read. What was said on the way to it stays, and would be lost between hundreds of lines
            if isinstance(w, DiffBlock):
                w.show_whole(False)
        run.busy, run.turn = True, TurnView(label=label)
        self._sync_activity()
        self._tick_activity()

    def _sync_activity(self) -> None:
        """The bar belongs to the session on the screen. Its clock runs while any session is at work, for the panel."""
        if not self.is_running:
            return
        busy, asked = self._active.busy, self._active.question is not None
        room = self.size.height >= LOW or not asked        # a low window has only room for the question and the prompt
        self._show_activity(room)
        self.query_one("#statusline", Static).display = self.query_one(Footer).display = room
        self.query_one("#prompt", PromptArea).placeholder = phrase("prompt.asked") if asked else phrase("prompt.at_work") if busy else _HINT
        if asked:
            self._active.question.fit(self.size.height)
            if self._active.question.request is None:
                self.query_one("#prompt", PromptArea).placeholder = phrase("prompt.confirm")
        self._show_todos()
        if self._at_work:
            self._activity_timer.resume()
        else:
            self._activity_timer.pause()

    def _tick_activity(self) -> None:
        if not self.is_running:     # closing takes the widgets away one after the other
            return
        self._spin_i = (self._spin_i + 1) % len(_SPINNER)
        run = self._active
        if run.busy:
            self._show_activity()
            for row in run.turn.agents.values():
                row.tick(self._spin())
            for step in run.turn.steps.values():
                step.tick()
        if run.session.transcript.counted_by(self._meter) != self._gauged:      # the agent has added a reply, or the conversation has been cut
            self._refresh_statusline()
        self.query_one(SessionPanel).set_states(self._open_rows(), self._active_id, self._spin())

    def _show_activity(self, room: bool | None = None) -> None:
        """room: whether there is any for the line, None when that is as before."""
        line, run = self.query_one("#activity", Static), self._active
        self._has_room = self._has_room if room is None else room
        doing, beside = self._activity_text(run) if run.busy else Text(), self._beside(run)
        line.display = self._has_room and bool(run.busy or beside)
        if line.display:
            width = self.query_one("#statusline", Static).content_size.width or self.size.width           # as wide as this one, and has no width of its own before it is seen
            doing.truncate(max(0, width - beside.cell_len - 2) if beside else width, overflow="ellipsis", pad=bool(beside))
            line.update(Text.assemble(doing, "  " * bool(beside), beside))

    def _beside(self, run: SessionRun) -> Text:
        """At the right end of that line: what a second press of a key does, the way back to the end of the conversation, or how to stop."""
        word, until = self._word
        if time.monotonic() < until:
            return Text(word, "bold")
        if self._is_below(run):
            key = "Ctrl+End" if self.query_one("#prompt", PromptArea).text else "End"          # that alone moves the cursor in a text
            return Text(phrase("activity.new_below" if run.news else "activity.below", key=key), f"bold {self._theme_color('text-accent')}")
        return Text(phrase("activity.how_to_stop"), self._quiet) if run.busy and not run.asked and not run.turn.stopping else Text()

    def _is_below(self, run: SessionRun) -> bool:
        """Whether there is more of the conversation below what is seen, and nobody follows it."""
        return run.conv.max_scroll_y - run.conv.scroll_offset.y > 1 and not self._follows(run.conv)

    def _on_scrolled(self, run: SessionRun) -> None:
        if self.is_running and run is self._active and (below := self._is_below(run)) != run.away:
            run.away, run.news = below, False
            self._show_activity()

    @on(Click, "#activity")
    def _on_activity_clicked(self) -> None:
        if self._is_below(self._active):
            self._active.conv.anchor()

    def _whisper(self, word: str) -> None:
        """What a second press of a key would do, for as long as it would. In the line above the prompt, or as a notice where that has no room."""
        if not self._has_room:
            self.notify(word, timeout=_AGAIN_S)
            return
        self._word = word, time.monotonic() + _AGAIN_S
        self._show_activity()
        self.set_timer(_AGAIN_S + 0.05, self._show_activity)

    def _activity_text(self, run: SessionRun) -> Text:
        """What goes on. The call comes last, because it is what a narrow window can do without."""
        turn, t = run.turn, Text()
        if run.asked:           # nothing turns while it is the person's turn. A card can still wait for a pause in what they write
            t.append(f"◐ {phrase('activity.waits_for_answer' if run.question is not None else 'activity.wants_to_ask')}", style=f"bold {self._theme_color('text-warning')}")
        else:
            t.append(f"{self._spin()} ", style=f"bold {self._theme_color('text-accent')}")
            t.append(turn.label, style="bold")
        t.append(f" · {elapsed_text(int(time.monotonic() - turn.began))}", style=self._quiet)
        if turn.thinking and not run.asked:
            t.append(f" · {phrase('activity.thinking', tokens=turn.thinking)}", style=f"{self._quiet} italic")
        if run.queue:
            t.append(f" · {phrase('activity.queued', n=len(run.queue))}", style="bold")
        if at_work := sum(row.state == "works" for row in turn.agents.values()):
            t.append(f" · {phrase('activity.sub_agents', n=at_work)}", style=self._quiet)
        elif turn.detail and not run.asked:
            step = phrase("activity.and_others", step=turn.detail, n=len(turn.steps) - 1) if len(turn.steps) > 1 else turn.detail
            t.append(f" · {step}", style=self._quiet)
        return t

    def on_unmount(self) -> None:
        self._activity_timer.stop()
        for run in self._runs.values():     # an app that ends for any reason leaves nothing working without a screen
            if not run.runner.leaving:      # a second time would break off what the first one has set going
                run.runner.leave()
            run.runner.cancel_review()

    def _spin(self) -> str:
        return _SPINNER[self._spin_i] if self.animation_level != "none" else "●"

    # --- the list above the prompt: paths behind an @, commands behind a / ---

    def _paths(self) -> list[str]:
        if time.monotonic() - self._path_index_at > 3:
            self._path_index = index_paths(self._ws)
            self._path_index_at = time.monotonic()
        return self._path_index

    def _candidates(self, prompt: PromptArea) -> tuple[str, list[Option], tuple[int, int]]:
        """(what is typed, what it can become, where it begins). The id of an option is the text that goes into the prompt."""
        if token := prompt.at_token():
            typed, start = token
            paths = match_paths(typed, self._paths())
            return typed, [Option(Content(p), id=f"@{p}" if p.endswith("/") else f"@{p} ") for p in paths], start
        if token := prompt.slash_token():
            typed, start = token
            width = max(map(len, self._commands))
            return typed, [Option(_in_columns(name, width, about, self._quiet), id=f"{name} ") for name, (about, _) in self._commands.items() if name.startswith(typed) and name != typed], start
        return "", [], (0, 0)

    @on(TextArea.Changed, "#prompt")
    @on(TextArea.SelectionChanged, "#prompt")
    def _refresh_picker(self, event=None) -> None:
        prompt = self.query_one("#prompt", PromptArea)
        if prompt.question is not None:
            prompt.question.prompt_has(prompt.text)
        if not prompt.text and self._active.draft:
            self.call_later(self._draft_back, self._active)
        if self._active.away:
            self._show_activity()
        picker = self.query_one("#path_picker", OptionList)
        token, options, start = self._candidates(prompt)
        if not options or token == self._picker_dismissed:
            picker.display = prompt.picker_open = False
            return
        self._picker_dismissed = None
        self._picker_start = start
        picker.clear_options()
        picker.add_options(options)
        picker.highlighted = 0
        picker.display = prompt.picker_open = True

    @on(PromptArea.Page)
    async def _on_page(self, msg: PromptArea.Page) -> None:
        run = self._active
        if msg.step < 0 and run.conv.query(Older) and run.conv.scroll_target_y <= 0:
            await self._bring_back(msg.step)
        else:
            self._turn_page(run, msg.step, run.conv.scroll_target_y)

    def _turn_page(self, run: SessionRun, pages: float, start: float) -> None:
        """start: the line that was on top. The last two lines stay in sight. At its end the conversation is followed again."""
        conv = run.conv
        conv.release_anchor()
        conv.scroll_to(y=min(max(0, start + pages * max(1, conv.size.height - 2)), conv.max_scroll_y), animate=False)
        if conv.scroll_target_y >= conv.max_scroll_y:
            conv.anchor()

    @on(PromptArea.PickerNav)
    def _on_picker_nav(self, msg: PromptArea.PickerNav) -> None:
        prompt = self.query_one("#prompt", PromptArea)
        picker = self.query_one("#path_picker", OptionList)
        if msg.key == "up":
            picker.action_cursor_up()
        elif msg.key == "down":
            picker.action_cursor_down()
        elif msg.key == "escape":
            self._picker_dismissed = self._candidates(prompt)[0]
            picker.display = prompt.picker_open = False
        elif picker.highlighted is not None:
            prompt.complete(self._picker_start, str(picker.get_option_at_index(picker.highlighted).id))

    # --- what is sent ---

    @on(PromptArea.Submitted)
    async def _on_submit(self, event: PromptArea.Submitted) -> None:
        line, run = event.value.strip(), self._active
        if not line or self._close_requested:
            return
        if run.asked and run.question is None and line.isdecimal():         # for a card that is about to come up. The agent makes nothing of it
            return
        name, *arg = line.split(maxsplit=1)
        place = "/" in name[1:] or event.reply and name not in self._commands
        if line.startswith("/") and not place:        # a request can begin with a path: a file dropped on the terminal arrives as one
            if run.question is not None:
                run.question.stays()
            entry = self._commands.get(name)
            if entry is None:
                self.notify(phrase("command.unknown", command=name), severity="warning")
                self._put_back(run, event.value)
            elif why := unusable(name, "".join(arg)):
                self.notify(why, severity="warning")
                self._put_back(run, event.value)
            elif run.busy and name in _IDLE_ONLY:
                self.notify(phrase("command.not_now", command=name), severity="warning")
                self._put_back(run, event.value)
            else:
                if run.question is not None and run.question.request is None:
                    self._give_way(run)
                    self._show_question()
                    self._show_asked(run)           # one of the agent can have waited behind it
                    self.call_later(self._draft_back, run)
                try:
                    await entry[1]("".join(arg))
                except Exception as e:      # a full disk or an odd file must not end koda, and with it the turns of all sessions
                    self.notify(phrase("command.failed", command=name, why=unforeseen(e)), severity="error")
                    self._put_back(run, event.value)
            return
        question = run.question if event.reply else None
        if question is not None and isinstance(question.request, UserQuestion):
            line = reply(question.request.question, line)
        if run.busy:
            run.queue.append(line)
            self._tick_activity()
            if question is not None:
                question.give(None)
            return
        await self._start_turn(run, line)

    async def _start_queued(self, run: SessionRun) -> None:
        if run.queue and not run.busy and not self._close_requested:
            await self._start_turn(run, run.queue.pop(0))

    def _give_back(self, run: SessionRun, left) -> None:
        """After a turn that did not end well: what has no answer yet and what still waits, instead of being sent into a changed situation."""
        self._put_back(run, *left, *run.runner.take())

    def _put_back(self, run: SessionRun, *texts: str) -> None:
        """Text that was not sent returns to the prompt, in front of what has been typed since. A session that is not on the screen keeps it until it is."""
        run.unsent = "\n".join(filter(None, [*texts, run.unsent]))
        if run.unsent and run is self._active:
            prompt = self.query_one("#prompt", PromptArea)
            prompt.text = "\n".join(filter(None, [run.unsent, prompt.text]))
            prompt.move_cursor(prompt.document.end)
            run.unsent = ""

    # --- the commands ---

    async def _cmd_help(self, arg: str) -> None:
        rows = Table.grid(padding=(0, 2, 0, 0))
        rows.add_column(style=f"bold {self._theme_color('text-accent')}", no_wrap=True)
        rows.add_column(overflow="fold")          # else a word that fits to the last cell is cut
        for name, about in self.commands.items():
            rows.add_row(name, Text(about))
        rows.add_row("", "")
        for key in ("send", "new_line", "complete", "page", "steps", "sessions", "picture", "stop", "copy_or_stop", "quit"):
            rows.add_row(phrase(f"key.{key}"), Text(phrase(f"key.{key}_about")))
        self.push_screen(InfoScreen(phrase("command.title"), rows))

    async def _cmd_clear(self, arg: str) -> None:
        """The session before stays open, and the panel leads back to it. One in which nothing has been said yet is as good as a new one."""
        empty = next((run for run in self._runs.values() if not run.session.turns and not run.busy), None)
        await self._activate(empty or await self._mount_run(Session(self._ws.root)))

    async def _cmd_resume(self, arg: str) -> None:
        if arg:
            await self._switch_to(arg)
            return
        sessions = [s for s in self._panel_rows() if s["id"] != self._active_id]
        if not sessions:
            self.notify(phrase("session.no_other"))
            return

        def picked(session_id) -> None:
            if session_id:
                self.call_later(self._switch_to, session_id)

        self.push_screen(SessionPicker(sessions), picked)

    async def _leave_out(self, run: SessionRun) -> None:
        """The oldest requests go from the screen when it holds much. The session keeps them."""
        drawn = list(run.conv.children)
        begins = [i for i, w in enumerate(drawn) if w.has_class("user-turn") and not w.has_class("added")]
        for w in drawn[:begins[-_WHOLE]] if len(begins) > _WHOLE else ():
            if isinstance(w, Steps):
                await w.rest()
        kept, widgets, first = 0, 0, len(drawn)
        for begin in reversed(begins):
            widgets += sum(1 + len(w.walk_children()) for w in drawn[begin:first])
            if kept == _ON_SCREEN or kept >= _WHOLE and widgets > _DRAWN:
                break
            kept, first = kept + 1, begin
        if len(begins) > kept:
            await run.conv.remove_children(drawn[:first])
        await self._says_older(run)

    @staticmethod
    def _older(run: SessionRun) -> list[dict]:
        """The requests of the session in front of all that stand on the screen. Not a matter of numbers: the session does not keep every request that stands here,
        and another window can have gone on in it."""
        turns, seen = run.session.so_far(), {end.key for end in run.conv.query(TurnEnd)}
        if run.busy and run.session.begun:
            turns = turns[:-1]          # it has no last line yet
        return turns[:next((n for n, turn in enumerate(turns) if Session.key_of(turn) in seen), len(turns))]

    async def _says_older(self, run: SessionRun) -> int:
        """How many there are, for whoever reads."""
        await run.conv.remove_children(Older)
        if older := self._older(run):
            await run.conv.mount(Older(len(older)), before=0)
        return len(older)

    @on(Older.Asked)
    async def _on_older(self) -> None:
        await self._bring_back(-1)

    async def _bring_back(self, pages: float) -> None:
        """Some of the requests that are not on the screen any more, above the others, and turns pages from where the view was."""
        run = self._active
        if not (turns := self._older(run)):
            return
        more, conv = self._drawn_again(run, turns, _AT_ONCE), run.conv
        conv.release_anchor()
        height, at = conv.virtual_size.height, conv.scroll_offset.y
        with self.batch_update():
            await conv.remove_children(Older)
            await conv.mount_all([*chain.from_iterable(more)], before=0)
            await self._says_older(run)
        self._pen.focus()
        self.call_after_refresh(lambda: self._turn_page(run, pages, at + conv.virtual_size.height - height))

    def _drawn_again(self, run: SessionRun, turns: list[dict], most: int, whole: int = 1, opened: int = 0) -> list[list[Widget]]:
        """The newest of these requests, as many as fit on the screen, at least `whole` and at most `most`. Of the newest `opened` the way is not folded."""
        drawn, lines = [], 0
        for turn in reversed(turns):        # what would be taken off again is not drawn at all
            asked, way, more = way_of(run.session, turn)
            text = tame(turn["answer"])
            lines += text.count("\n") + 3 + more        # each is about two widgets
            if len(drawn) == most or len(drawn) >= whole and 2 * lines > _DRAWN:
                break
            if len(drawn) >= opened and way and isinstance(way[-1], WorkLine):
                way[-1].show_way(False)
            drawn.append([question(tame(asked)), *way, *[Markdown(text, classes="answer")] * bool(text), TurnEnd(turn), *traces_behind(run.session, turn)])
        return drawn[::-1]

    async def _replay_history(self, run: SessionRun) -> None:
        turns = run.session.so_far()
        drawn = self._drawn_again(run, turns, _ON_SCREEN, whole=_WHOLE, opened=_OPEN)
        for widgets in drawn:
            await run.conv.mount_all(widgets)
        await self._leave_out(run)
        run.conv.anchor()
        self.refresh_bindings()         # there may be pictures now

    async def _cmd_rename(self, arg: str) -> None:
        s = self.runner.session
        if not arg:
            self.notify(phrase("session.name_is", name=s.title) if s.title else phrase("session.no_name"))
            return
        try:
            with s.working():
                s.title, s.title_manual = " ".join(arg.split())[:60], True
                if s.turns:
                    s.save()
        except (OSError, SessionBusy) as e:
            self.notify(phrase("command.failed", command="/rename", why=said(e)), severity="warning")
            return
        self.refresh_panel()
        self.notify(phrase("session.renamed", name=s.title))

    async def _cmd_memory(self, arg: str) -> None:
        said = [Content.styled(line.removeprefix("### "), "bold $text" if line.startswith("### ") else "") for line in self._memory.told().split("\n")]          # the notes as they are stored: `__init__` is no Markdown
        self.push_screen(InfoScreen(phrase("memory.title"), Content("\n").join(said) if any(said) else phrase("memory.empty")))

    async def _cmd_remember(self, arg: str) -> None:
        scope, note = parse_remember(arg)
        try:
            saved = self._memory.remember(note, scope)
        except ValueError as e:
            self.notify(self._memory.refused(e), severity="warning")
            return
        self.notify(phrase("memory.saved_user" if scope == "user" else "memory.saved_project") if saved else phrase("memory.known"))

    @on(MemorySaved)
    def _on_memory_saved(self, msg: MemorySaved) -> None:
        self._tell_beside(msg.note, phrase("memory.noted"))

    def _review_when_quiet(self, run: SessionRun) -> None:
        """Looks once through the session for what later ones should know, when nothing has happened for a while after a turn."""
        if run.review_timer:
            run.review_timer.stop()

        def start() -> None:
            session = run.session
            something_new = self._runs.get(session.id) is run and len(session.turns) > session.reviewed
            if something_new and not self._at_work and not self._close_requested:
                self.run_worker(run.runner.review, thread=True, exclusive=True, group=f"review-{session.id}")

        run.review_timer = self.set_timer(_REVIEW_AFTER_S, start)

    async def _cmd_theme(self, arg: str) -> None:
        """Without a name they can be chosen from a list."""
        if not arg:
            self.search_themes()
        elif arg not in self.available_themes:
            self.notify(phrase("theme.unknown", theme=arg), severity="warning")
        else:
            self.wears(arg)

    def wears(self, theme: str) -> None:
        """From now on, and the next koda begins with it."""
        self.theme = theme
        self._keeps("KODA_THEME", theme)

    def search_themes(self) -> None:
        self.push_screen(CommandPalette(providers=[Themes], placeholder=phrase("theme.search")))

    def _keeps(self, name: str, value: str) -> bool:
        """For the next koda."""
        try:
            keep_setting(name, value)
        except (OSError, ValueError) as e:
            self.notify(phrase("setting.not_saved", error=e), severity="error")
            return False
        return True

    async def _cmd_lang(self, arg: str) -> None:
        """The next koda begins with the one that was chosen: this one has said much in its language already."""
        chosen = arg.lower()
        if not arg:
            self.notify(phrase("lang.now", language=phrase(f"lang.{language()}"), others="|".join(name for name in LANGUAGES if name != language())))
        elif chosen not in LANGUAGES:
            self.notify(phrase("lang.unknown", language=arg, all=", ".join(LANGUAGES)), severity="warning")
        else:
            if not self._keeps(SETTING, chosen):
                return
            value, where = asked_for()
            overruled = where == SETTING and one_of_ours(value) != chosen
            self.notify(phrase("lang.overruled", value=value) if overruled else phrase("lang.chosen", language=phrase(f"lang.{chosen}")), severity="warning" if overruled else "information")

    async def _cmd_thinking(self, arg: str) -> None:
        self._thinking_visible = (arg == "show") if arg else not self._thinking_visible
        for step in self.query(ReasoningStep):
            step.display = self._thinking_visible
        self.notify(phrase("thinking.shown" if self._thinking_visible else "thinking.hidden"))

    @on(Collapsible.Expanded)
    def _on_expanded(self, event: Collapsible.Expanded) -> None:
        for step in event.collapsible.query(ReasoningStep):         # it may have been drawn just now
            step.display = self._thinking_visible

    async def _cmd_exit(self, arg: str) -> None:
        self.action_graceful_quit()

    async def _cmd_undo(self, arg: str) -> None:
        def waits() -> bool:
            if self._at_work:
                self.notify(phrase("undo.not_now"), severity="warning")
            return self._at_work

        if waits():
            return
        run = self._active
        undo = Undo(run.session)
        if undo.turn is None:
            self.notify(phrase("undo.nothing_to_undo"))
            return
        if arg == "skip":
            try:
                undo.skip()
                self.notify(phrase("undo.skipped"))
            except (OSError, SessionBusy) as e:
                self.notify(said(e), severity="warning")
            return
        try:
            plan = await asyncio.to_thread(undo.plan)
        except OSError as e:
            self.notify(phrase("undo.no_way_back", error=e), severity="warning")
            return
        if not plan.own and not plan.others:
            text = phrase("undo.only_files_that_stay", files=few(places(plan.stays))) if plan.stays else phrase("undo.no_files")
            self.notify(text, severity="warning")
            return

        def go(others: bool) -> None:
            if waits():         # another session has got something to do since koda has asked
                return
            run.conv.anchor()           # they want to see what comes of it
            self._begin(run, phrase("activity.undoing"))        # a request sent meanwhile waits, or it would read files that are about to change
            self.run_worker(partial(run.runner.undo, undo, others), thread=True, group=f"turn-{run.session.id}")

        def ask_others(ok) -> None:
            if ok and plan.others:
                body = [phrase("undo.request", request=undo.words), "", phrase("undo.others"), "", *map(said, listed(plan.others, {} if plan.own else plan.stays))]
                self._ask(run, partial(confirmation, phrase("undo.title"), "\n".join(body), phrase("undo.yes_others")),
                          lambda ok: go(ok) if ok or ok is False and plan.own else None)
            elif ok:
                go(False)

        if plan.own:
            body = [phrase("undo.request", request=undo.words), "", *map(said, listed(plan.own, plan.stays))]
            self._ask(run, partial(confirmation, phrase("undo.title"), "\n".join(body), phrase("undo.yes")), ask_others)
        else:
            ask_others(True)

    @on(UndoDone)
    async def _on_undo_done(self, msg: UndoDone) -> None:
        run = msg.run
        back = self._place(run)
        if msg.files:
            await run.conv.mount(undone_line(msg.files, msg.aside))
            self._tell_undone(run)
        self._end_turn(run)
        self._then(run, back)
        if msg.note:
            self.notify(msg.note, severity="error" if msg.failed else "warning")
        await self._start_queued(run)

    async def _cmd_compact(self, arg: str) -> None:
        """The agent writes a memo first, so this can take as long as a reply."""
        run = self._active
        run.conv.anchor()           # they want to see what comes of it
        self._begin(run, phrase("activity.compacting"))
        self.run_worker(run.runner.compact_now, thread=True, exclusive=True, group=f"turn-{run.session.id}")

    async def _start_turn(self, run: SessionRun, task: str) -> None:
        for other in self._runs.values():
            other.runner.cancel_review()        # a local server is at its fastest with one request at a time
        self._begin(run)
        for line in [w for w in run.conv.children if isinstance(w, WorkLine)][-_OPEN - 1:-_OPEN]:
            if not line.by_hand:
                line.show_way(False)
        await self._leave_out(run)
        for welcome in run.conv.query(Welcome):
            welcome.over()
        await run.conv.mount(question(tame(task)))
        run.conv.anchor()
        self._ask_local_server()
        self.run_worker(partial(run.runner.run_turn, task), thread=True, exclusive=True, group=f"turn-{run.session.id}")
        self.refresh_panel()

    def _fold(self, run: SessionRun) -> None:
        """What is left open when a turn ends. A call whose end never came was stopped with it."""
        for run_id, step in run.turn.steps.items():
            cut_step(step, run_id)
        run.turn.steps = {}
        for row in run.turn.agents.values():
            row.stops()
        self._crew_ends(run.turn)
        for w in run.turn.widgets:
            if isinstance(w, ProcessGroup):
                w.summarize()

    def _end_turn(self, run: SessionRun) -> None:
        run.runner.end_turn()
        run.busy, run.asked = False, []
        self._fold(run)
        if not self.is_running:     # closing takes the widgets away one after the other
            return
        self._refresh_statusline()
        self._drop_question(run)        # nobody waits for the answer any more
        if run is self._active and self.focused is None:        # who looks at a picture meanwhile goes on: Enter would send what stands in the prompt
            self.query_one("#prompt", PromptArea).focus()
        self._sync_activity()
        self.refresh_panel()
        if self._mcp_left:
            self._mcp_work(self._close_left)

    # --- what the workers tell ---

    @on(TokenChunk)
    async def _on_token(self, msg: TokenChunk) -> None:
        run = msg.run
        turn = run.turn
        turn.goes_on()
        if turn.prose_stream is None:
            await self._open_prose(run)
        self._keep_up(run)
        turn.prose_text += msg.text
        await turn.prose_stream.write(msg.text)

    @on(ReplyStart)
    async def _on_reply_start(self, msg: ReplyStart) -> None:
        run = msg.run
        turn = run.turn
        if turn.called:             # a call that ran has closed the paragraph. One that was refused or cut has not
            await self._close_prose(run)
            turn.answer_starts()
            turn.called = False
        turn.detail = ""            # a call that was declined or refused never began, and nothing else says that it is over
        turn.reply_md, turn.reply_at = turn.prose_md, len(turn.prose_text)
        self._crew_ends(turn)
        if not turn.away:           # the next try at a server that is away begins like any reply. The first word from it ends the wait
            turn.goes_on()

    async def _put(self, run: SessionRun, widget, before=None):
        """Into the conversation, as a part of this turn."""
        self._keep_up(run)
        await run.conv.mount(widget, before=before)
        run.turn.widgets.append(widget)
        return widget

    async def _open_prose(self, run: SessionRun) -> None:
        """A new paragraph, once there is a word for it."""
        turn = run.turn
        md = await self._put(run, Markdown("", classes="answer"))
        turn.prose_md, turn.prose_stream = md, Markdown.get_stream(md)
        if turn.reply_md is None:
            turn.reply_md, turn.reply_at = md, 0
        turn.prose_group = turn.group
        self._group_ends(run)

    @staticmethod
    def _group_ends(run: SessionRun) -> None:
        """What was done so far folds into one line, and the next step begins a new group. One in which something still runs folds when the turn ends."""
        turn = run.turn
        if turn.group is not None and not turn.steps:
            turn.group.summarize()
        turn.group = turn.pictures = None

    @staticmethod
    def _crew_ends(turn: TurnView) -> None:
        """The sub-agents of one reply have reported, and those of the next one stand in a group of their own."""
        if turn.crew is not None:
            turn.crew.fold()
        turn.crew = None

    async def _close_prose(self, run: SessionRun) -> None:
        turn = run.turn
        if turn.prose_stream is None:
            return
        try:
            await turn.prose_stream.stop()
        except asyncio.CancelledError:      # its task never came to run
            pass
        turn.prose_stream = turn.prose_md = turn.prose_group = None
        turn.prose_text = ""

    @on(PhaseEvent)
    async def _on_phase(self, msg: PhaseEvent) -> None:
        run = msg.run
        turn = run.turn
        kind, _, which = msg.phase.partition(":")
        if kind == "think":
            turn.goes_on()
            turn.thinking = int(which)
        elif kind == "tool":
            turn.goes_on()
            turn.called = True
            turn.detail = title_of(which)       # it is still being written. What it is about stands at its end
        elif kind == "sent_back":
            await self._drop_answer(run)
            turn.label, turn.away = phrase("activity.goes_on"), False
            self.notify(says(msg.phase), severity="information" if which == "job" else "warning")
        elif kind == "lost":
            await self._drop_reply(run)
            waited, turn.away = turn.away, which != "endless"
            turn.label = says("wait:server") if turn.away else phrase("activity.goes_on")
            if not (waited and turn.away):       # the bar goes on saying it
                self.notify(says(msg.phase), severity="warning")
        elif kind == "edit":
            await self._close_prose(run)        # what comes now is another answer
            self._group_ends(run)
            await self._put(run, doubted_line(which))
            turn.answer_starts()
            turn.label, turn.away = phrase("event.edit"), False
        elif kind in ("verify", "wait"):
            turn.label, turn.detail, turn.away = says(msg.phase), "", which == "server"
        elif kind == "agent":
            event = tamed(json.loads(which))
            if row := turn.agents.get(event["key"]):
                row.hears(event)
        elif kind == "picture":
            await self._show_picture(run, which)
        elif kind == "model":
            self.notify(which, severity="warning")
        elif kind == "said":
            await self._says(run, [which])
        elif kind == "refused":
            self.notify(says(msg.phase), severity="warning")
            await self._close_prose(run)
            self._group_ends(run)
            await self._put(run, Static(f"⊘ {says(msg.phase)}", classes="not-run", markup=False))         # the notice goes
            run.turn.answer_starts()
        elif kind == "memory":
            turn.noted.append(which)
        elif msg.phase == "note:summary":
            await self._close_prose(run)
            self._group_ends(run)
            await self._put(run, shrunk_line())
            turn.answer_starts()
        elif kind in ("mcp", "note"):
            self.notify(says(msg.phase))

    async def _show_picture(self, run: SessionRun, path: str) -> None:
        """Below the steps that have made it, or looked at it."""
        turn = run.turn
        if not is_new(path, turn.pictured):
            return
        if turn.pictures is None or not turn.pictures.is_attached:
            turn.pictures = await self._put(run, Pictures())
            turn.answer_starts()
        self._keep_up(run)
        turn.pictures.add([Path(path)])
        if run is self._active:
            if (viewer := self.query_one(Viewer)).display:
                viewer.grows(self._pictures())
            self.refresh_bindings()

    # --- a picture beside the conversation ---

    def _pictures(self) -> list[Path]:
        """All of the conversation on the screen. One that comes again is as new as its last time."""
        paths = [picture.path for pictures in self._active.conv.query(Pictures) for picture in pictures.shown]
        return list(dict.fromkeys(reversed(paths)))[::-1]

    def check_action(self, action: str, parameters: tuple) -> bool | None:
        return action != "view" or drawn_by(self) and bool(self._pictures())

    def action_view(self) -> None:
        if self.query_one(Viewer).display:
            self._close_viewer()
        else:
            self._view()

    @on(Pictures.Chosen)
    def _on_picture_chosen(self, msg: Pictures.Chosen) -> None:
        if self.query_one(Viewer).path == msg.path:
            self._close_viewer()
        else:
            self._view(msg.path, msg.pictures)

    def _view(self, path: Path | None = None, small: Pictures | None = None) -> None:
        """This picture, or the newest. small: where it stands."""
        viewer, answers = self.query_one(Viewer), isinstance(small, Previews)
        if not viewer.display:
            self._stay(None if answers else small)
        viewer.show([picture.path for picture in small.shown] if answers else self._pictures(), path, [small.name_of(picture) for picture in small.shown] if answers else ())
        self._make_room()
        viewer.focus()

    def _stay(self, by: Widget | None = None) -> None:
        """Called before the conversation gets another width."""
        self._then(self._active, self._place(self._active, by))

    def _place(self, run: SessionRun, by: Widget | None = None) -> Callable[[], None]:
        """Where the view stands, as something that brings it back there: what stands above can get another height, and the reader would find themself somewhere else.
        by: what they look at."""
        conv = run.conv
        self._keep_up(run)
        by = by or next((w for w in conv.children if w.display and w.region.bottom > conv.region.y), None)
        if run is not self._active or self._follows(conv) or by is None:
            return conv.anchor
        above, height = by.region.y - conv.region.y, by.region.height

        def back() -> None:
            if by.is_attached:
                moved = above * by.region.height / max(1, height) if above < 0 else above        # in the middle of a long answer
                conv.scroll_to(y=by.virtual_region.y - moved, animate=False)
        return back

    def _make_room(self, resized: bool = False) -> None:
        """For a picture: first the sessions give way, and in a narrow window the conversation too. But a window that gets narrower hides no question."""
        viewer, panel = self.query_one(Viewer), self.query_one(SessionPanel)
        shown = viewer.display
        if resized and shown and self.size.width < _NARROW and self._active.question is not None:
            self._put_away()
            return
        if shown and self.size.width < _ROOMY and not panel.has_class("-hidden"):
            panel.add_class("-hidden")
            self._gave_way = True
        elif not shown and self._gave_way:
            panel.remove_class("-hidden")
            self._gave_way = False
        self.query_one("#main").display = beside = not shown or self.size.width >= _NARROW
        if not beside:
            viewer.focus()          # its frame says what the keys do

    @on(Viewer.Closed)
    def _close_viewer(self) -> None:
        self._put_away()
        self._pen.focus()

    def _put_away(self) -> None:
        viewer, conv = self.query_one(Viewer), self._active.conv
        if viewer.display and self.query_one("#main").display:
            self._stay()
        elif viewer.display and self._follows(conv):        # it had no height, so what came meanwhile has not moved it
            self.call_after_refresh(conv.anchor)
        viewer.hide()
        self._make_room()

    async def _drop_answer(self, run: SessionRun) -> None:
        """koda sends the answer back, so all of it goes. The steps stay, because the tools did run."""
        turn = run.turn
        await self._close_prose(run)
        turn.called, turn.reply_md = False, None
        for md in [w for w in turn.widgets[turn.answer_from:] if isinstance(w, Markdown)]:
            turn.widgets.remove(md)
            await md.remove()

    async def _drop_reply(self, run: SessionRun) -> None:
        """An attempt has failed, so what it has written goes and nothing else. The next one may go on in the middle of a sentence."""
        turn = run.turn
        md, group, kept = turn.reply_md, turn.prose_group, turn.prose_text[:turn.reply_at]
        await self._close_prose(run)
        turn.called, turn.reply_md = False, None
        if md is None or md not in turn.widgets:
            return
        if not kept:
            turn.widgets.remove(md)
            await md.remove()
            return
        await md.update("")
        turn.prose_md, turn.prose_group, turn.prose_text = md, group, kept
        turn.prose_stream = Markdown.get_stream(md)
        await turn.prose_stream.write(kept)         # the way it came: what update() has set, the next piece would take for a single line

    @on(TurnDone)
    async def _on_turn_done(self, msg: TurnDone) -> None:
        run, result = msg.run, msg.result
        final, back = (result.get("final") or "").strip(), self._place(run)
        await self._close_prose(run)
        self._fold(run)
        answered = run.turn.answered and not result.get("taken_back")
        await self._sum_up(run, final if answered else "")
        if final and not answered:
            await self._put(run, Markdown(final, classes="answer"))
        empty = self._why_empty(result) if result.get("empty_final") else ""
        kept = run.session.turns[-1] if run.session.turns and not (empty and not result.get("tool_calls")) else self._now(run, "did_no_answer")
        await self._ends(run, TurnEnd(kept, empty), back)
        if run is not self._active:
            run.unread = True
            self._tell_beside(phrase("session.answered", session=named(run.session.summary())))
            self.refresh_panel()
        await self._start_queued(run)
        if not run.busy:
            self._review_when_quiet(run)

    @staticmethod
    def _now(run: SessionRun, how: str, **fields) -> dict:
        """The end of a request of which the session keeps nothing, as it would keep it."""
        return {"ended": stored(fact(how, **fields)), "took": int(time.monotonic() - run.turn.began)}

    async def _ends(self, run: SessionRun, end: TurnEnd, back: Callable[[], None]) -> None:
        """back: brings the view to where it was. Whoever reads further up stays there, and whoever follows sees the end."""
        self._keep_up(run)
        await run.conv.mount(end)
        self._tell_undone(run)          # the agent can have taken back an earlier request
        if run.turn.noted:
            self._tell_beside("\n".join(run.turn.noted), phrase("memory.noted"))
        self._end_turn(run)
        self._then(run, back)

    def _then(self, run: SessionRun, back: Callable[[], None]) -> None:
        back() if back == run.conv.anchor else self.call_after_refresh(back)

    @staticmethod
    def _tell_undone(run: SessionRun) -> None:
        turns = {Session.key_of(turn): turn for turn in run.session.turns}
        for end in run.conv.query(TurnEnd):
            end.set_undone(turns.get(end.key, {}))

    @staticmethod
    def _why_empty(result: dict) -> str:
        reason = result.get("empty_reason") or "unknown"
        text = phrase("turn.empty_no_room" if reason == "length_truncation" else "turn.empty", reason=reason)
        return f"{text} · {phrase('turn.tools_kept' if result.get('tool_calls') else 'turn.nothing_kept')}"

    @on(TurnCancelled)
    async def _on_turn_cancelled(self, msg: TurnCancelled) -> None:
        run = msg.run
        back = self._place(run)
        await self._close_prose(run)
        await self._ends(run, TurnEnd(run.session.turns[-1] if msg.did else self._now(run, "end_stopped")), back)
        self._give_back(run, msg.unanswered)

    @on(TurnFailed)
    async def _on_turn_failed(self, msg: TurnFailed) -> None:
        run = msg.run
        run.turn.failed = True      # the panel says so until the next turn
        back = self._place(run)
        await self._close_prose(run)
        if run is not self._active or back != run.conv.anchor:          # else it stands in front of them
            self.notify(phrase("turn.failed_with", error=msg.error), severity="error")
        kept = run.session.turns[-1] if msg.did and run.session.turns and run.session.turns[-1].get("ended") else self._now(run, "end_failed", error="") | {"why": msg.error, "did": msg.did}
        await self._ends(run, TurnEnd(kept), back)
        self._give_back(run, msg.unanswered)

    @on(CompactDone)
    async def _on_compact_done(self, msg: CompactDone) -> None:
        run = msg.run
        if msg.note:
            self.notify(msg.note, title=phrase("compact.title"))
        else:
            await self._put(run, shrunk_line(msg.before, msg.after))
        self._end_turn(run)
        await self._start_queued(run)

    @on(Delivered)
    async def _on_delivered(self, msg: Delivered) -> None:
        """The words of the user stand where the agent has read them."""
        await self._says(msg.run, msg.texts)

    async def _says(self, run: SessionRun, texts: Sequence[str]) -> None:
        await self._close_prose(run)
        run.turn.group = run.turn.pictures = None
        self._keep_up(run)
        for text in texts:
            await run.conv.mount(question(text, added=True))
        run.turn.answer_starts()

    @staticmethod
    def _keep_up(run: SessionRun) -> None:
        """Whoever stands at the end goes on following. A key that asks for more than there is has let the view go."""
        conv = run.conv
        at_end = conv.is_vertical_scroll_end and conv.scroll_target_y >= conv.max_scroll_y          # and not on its way up
        if not at_end:
            run.news = True
        elif not KodaTui._follows(conv):          # each anchor() scrolls, and an answer comes in hundreds of pieces
            conv.anchor()

    @staticmethod
    def _follows(conv: VerticalScroll) -> bool:
        return conv.is_anchored and not getattr(conv, "_anchor_released", True)

    # --- steps ---

    async def _group(self, run: SessionRun) -> ProcessGroup:
        """Where the next step goes: the open group, or a new one at the end of the conversation."""
        turn = run.turn
        if turn.group is not None and turn.group.full and not turn.steps:       # the older steps of a long turn fold while it goes on
            self._group_ends(run)
        if turn.group is None or not turn.group.is_attached:
            await self._close_prose(run)
            for older in [w for w in turn.widgets if isinstance(w, ProcessGroup)][:-1]:
                await older.rest()
            turn.group, turn.pictures = await self._put(run, ProcessGroup()), None
        return turn.group

    @on(TodoList)
    def _on_todos(self, msg: TodoList) -> None:
        msg.run.turn.todos = msg.todos
        self._show_todos()

    def _show_todos(self) -> None:
        """While the agent works, unless a question needs the room. Afterwards the answer says what became of it."""
        run, box = self._active, self.query_one("#todo", Static)
        box.display = run.busy and bool(run.turn.todos) and run.question is None
        if box.display:
            box.update(todo_text(run.turn.todos))

    async def _sum_up(self, run: SessionRun, answer: str) -> None:
        """One line in front of an answer that took several steps, see WorkLine."""
        turn = run.turn
        done = [w for w in turn.widgets[:turn.answer_from] if w.is_attached]
        way = [w for w in done if not self._stays(w, answer)]
        steps = [s for w in done for s in (w.steps() if isinstance(w, ProcessGroup) else w.rows if isinstance(w, CrewGroup) else [w] if isinstance(w, DiffBlock) else [])]
        if len(way) < 2 or not steps:
            return
        line = WorkLine(phrase("turn.worked", steps=in_short(steps)), way)
        await run.conv.mount(line, before=next((w for w in turn.widgets[turn.answer_from:] if w.is_attached), None))

    @staticmethod
    def _stays(widget, answer: str) -> bool:
        """A change stays, and so do words that the answer has too, because they were said before the user added something."""
        if not isinstance(widget, Markdown):
            return isinstance(widget, DiffBlock)
        end = widget.source.strip().rsplit("\n\n", 1)[-1]         # a remark can stand in front of it in the same piece
        return " ".join(end.split()) in " ".join(answer.split())

    @on(ToolStart)
    async def _on_tool_start(self, msg: ToolStart) -> None:
        run = msg.run
        turn = run.turn
        turn.goes_on()
        self._keep_up(run)
        if msg.starts:
            await self._agent_starts(run, msg)
            return
        if msg.agent:
            if row := turn.agents.get(msg.agent):
                row.starts(msg)
            return
        turn.detail = title_of(msg.name, msg.about)
        if msg.name in EDIT_TOOLS:          # done in a moment, and then a DiffBlock tells all of it. Its line is drawn when it fails
            turn.steps[msg.run_id] = line_for(msg, None)
            return
        place = await self._group(run)
        turn.answer_starts()
        line = turn.steps[msg.run_id] = line_for(msg, place.last)
        if line is not place.last:
            await place.add(line)

    async def _agent_starts(self, run: SessionRun, msg: ToolStart) -> None:
        """A sub-agent has a line of its own in the conversation, beside the others of the same reply."""
        turn = run.turn
        await self._close_prose(run)
        self._group_ends(run)
        if turn.crew is None or not turn.crew.is_attached:
            turn.crew = await self._put(run, CrewGroup())
        row = turn.agents[msg.starts] = AgentRow(msg.name, msg.about, msg.task)
        turn.crew.add(row)
        turn.answer_starts()

    @on(ReasoningEnd)
    async def _on_reasoning_end(self, msg: ReasoningEnd) -> None:
        run = msg.run
        turn = run.turn
        if not self._thinking_visible:
            return
        if turn.prose_md is None or not turn.prose_md.is_attached:
            group = await self._group(run)
            self._keep_up(run)
            await group.add(ReasoningStep(msg.text))
            return
        # It was thought before the words that are being written, so it stands in front of them, and no step joins it any more.
        if turn.prose_group is None or not turn.prose_group.is_attached:
            turn.prose_group = await self._put(run, ProcessGroup(), before=turn.prose_md)
        self._keep_up(run)
        await turn.prose_group.add(ReasoningStep(msg.text))
        turn.prose_group.summarize()

    @on(ToolOutput)
    def _on_tool_output(self, msg: ToolOutput) -> None:
        run = msg.run
        if msg.agent:
            if row := run.turn.agents.get(msg.agent):
                row.prints(msg)
        elif step := run.turn.steps.get(msg.run_id):
            self._keep_up(run)
            step.prints(msg.text, 2 if self.size.height < LOW else 5, msg.run_id)

    @on(ToolEnd)
    async def _on_tool_end(self, msg: ToolEnd) -> None:
        run = msg.run
        turn = run.turn
        if msg.agent:           # its edits stand behind its line, and the answer says what came of them
            if row := turn.agents.get(msg.agent):
                row.finishes(msg)
            return
        if row := turn.agents.get(msg.run_id):
            row.finish(msg.output, msg.ok)
            return
        step = turn.steps.pop(msg.run_id, None)
        if not turn.steps:
            turn.detail = ""
        if step is None:
            return
        if msg.diff:
            await self._close_prose(run)
            self._group_ends(run)
            await self._put(run, DiffBlock(msg.name, step.path, msg.diff))
            turn.answer_starts()
            return
        if not step.is_attached:
            await (await self._group(run)).add(step)
            turn.answer_starts()
        if run.conv.is_anchored and not self._follows(run.conv):
            step.keeps_its_height()
        finish_step(step, msg.run_id, msg.output, msg.ok)
        if not msg.ok:
            self._refresh_statusline()       # the call may have found out that a server has ended

    @on(ApprovalRequest)
    @on(UserQuestion)
    def _on_asked(self, msg: ApprovalRequest | UserQuestion) -> None:
        """The agent waits for an answer."""
        run = msg.run
        run.asked.append(msg)
        self._refresh_statusline()
        self._show_asked(run)

    def _show_asked(self, run: SessionRun) -> None:
        """Of a session that is not on the screen only the status line and a word tell, until the user goes there."""
        if not run.asked or run.question is not None:
            return
        msg = run.asked[0]
        approves = isinstance(msg, ApprovalRequest)
        if run is not self._active:
            name = named(run.session.summary())
            text = phrase("session.waits_for_approval", session=name, tool=label_of(msg.tool)) if approves else phrase("session.waits_for_answer", session=name)
            self.notify(text, severity="warning")
            return
        wait = self._last_key_at + _TYPING_PAUSE_S - time.monotonic()
        if wait > 0:
            self.set_timer(wait, partial(self._show_asked, run))
            return

        def answered(value) -> None:
            if msg not in run.asked:
                return
            run.asked.remove(msg)
            if not approves and isinstance(value, str):
                run.queue.append(reply(msg.question, value))        # the way of all that the user says
                value = None
            elif not approves and value is False:
                self.call_later(self._keep_question, run, msg.question)
            elif approves and value in (False, None) and not msg.who:           # what a sub-agent may not do stands in its report
                self.call_later(self._keep_refusal, run, msg)
            msg.resolve(value)
            self.set_timer(0.3, self._refresh_statusline)       # what is allowed from now on. The approver notes it in its own thread

        self._ask(run, partial(approval if approves else enquiry, msg), answered)
        if approves and msg.changing is not None:
            run.question.call_after_refresh(run.question.changes_again, msg.changing)
        if len(self.screen_stack) > 1:
            self.notify(phrase("question.below_window"), severity="warning")

    async def _keep_question(self, run: SessionRun, question: str) -> None:
        """What the agent wanted to know and nobody has answered is something it has said. An answer stands in the conversation with its question."""
        await self._close_prose(run)
        self._group_ends(run)
        await self._put(run, Markdown(question, classes="answer"))
        await self._put(run, passed_over())
        run.turn.answer_starts()

    async def _keep_refusal(self, run: SessionRun, msg: ApprovalRequest) -> None:
        await self._close_prose(run)
        self._group_ends(run)
        await self._put(run, NotRun(msg.tool, msg.args))
        run.turn.answer_starts()

    def _ask(self, run: SessionRun, question: Callable[[Callable], Question], then: Callable[[object], None]) -> None:
        """Asks above the prompt of a session, one question at a time. What the person asks for goes first: it takes the place of a question of koda's own,
        and one of the agent comes back behind it."""
        self._give_way(run)
        prompt, back = self.query_one("#prompt", PromptArea), self.focused

        def answered(value) -> None:
            if run.question is not card:
                return
            if card.on_the_card:
                prompt.rests()          # a second Enter is not for what stands in the prompt
            run.question = None
            then(value)
            self.call_later(self._draft_back, run)          # the prompt is still being cleared of the answer
            self._show_question()
            self._show_asked(run)
            if run.question is not None or len(self.screen_stack) > 1:
                return
            if own and value is not None and back is not None and back.is_attached:
                back.focus()        # to go on in the list of sessions, for example
            elif not isinstance(self.focused, (Viewer, OptionList)):        # a click on an answer has taken it from the prompt
                prompt.focus()

        card = run.question = question(answered)
        if own := run.question.request is None:         # somebody has just asked for it, so the keys go there, and a half-written request makes room
            run.draft = "\n".join(filter(None, [run.draft, prompt.text]))
            prompt.clear()
        self.query_one("#talk").mount(run.question)
        self._show_question()
        if own:
            prompt.focus()

    def on_app_focus(self) -> None:
        if (run := self._runs.get(self._active_id)) is not None and run.question is not None:           # a terminal can tell it before the first session is there
            run.question.is_seen_anew()

    @on(Question.Back)
    def _on_back(self) -> None:
        self.query_one("#prompt", PromptArea).focus()

    def _show_question(self) -> None:
        """The one of the session on the screen, and the prompt that answers it."""
        prompt, asked = self.query_one("#prompt", PromptArea), self._active.question
        for run in self._runs.values():
            if run.question is not None:
                run.question.display = run.question is asked
        prompt.question = asked
        if asked is not None:
            focused = self.focused if self.app_focus else self._last_focused_on_app_blur         # Textual takes the focus away while another program is in front, and gives it back
            here = focused in (None, prompt, asked.field)           # from anywhere else it takes no keys away: Enter opens a picture there, or a session
            if not self.query_one("#main").display:
                self._put_away()            # what they were looking at has gone, and the next Enter can still have been for it
                self.set_focus(None)
                here = False
            elif here:
                self._pen.focus()
            self._notices_give_way()
            asked.comes_up(prompt.text, here)
        elif self._untold:
            self.set_timer(_BETWEEN_CARDS_S, self._tell_untold)
        self._sync_activity()

    def sees_question(self) -> None:
        """A window in front has gone. The card behind it can only be read from now on."""
        if (asked := self._active.question) is not None:
            prompt = self.query_one("#prompt", PromptArea)
            asked.comes_up(prompt.text, prompt.has_focus)

    def _give_way(self, run: SessionRun) -> None:
        if run.question is not None:
            if (field := run.question.field) is not None:
                run.question.request.changing = field.text          # it comes back with its card
                if self.focused is field:
                    self.query_one("#prompt", PromptArea).focus()
            run.question.gives_way()
            run.question = None

    def _draft_back(self, run: SessionRun) -> None:
        if run.draft and (run.question is None or run.question.request is not None):
            self._put_back(run, run.draft)
            run.draft = ""

    def _drop_question(self, run: SessionRun) -> None:
        """One of the agent, without an answer: a turn that is stopped has refused nothing, and frees the call itself."""
        run.asked = []
        if run.question is not None and run.question.request is not None:
            self._give_way(run)
            self._show_question()

    # --- copying ---

    def on_mouse_up(self, event) -> None:
        self.call_after_refresh(self._copy_selection)       # its last piece is there after the next drawing

    def _copy_selection(self) -> bool:
        """False when nothing is selected."""
        text = self.screen.get_selected_text() or isinstance(self.focused, TextArea) and self.focused.selected_text
        if not text:
            return False
        self.copy_to_clipboard(text)
        self.notify(phrase("clipboard.copied", n=len(text)))
        return True

    # --- stopping and leaving ---

    def _again(self, key: str) -> bool:
        """Whether this press belongs to one right before it."""
        now = time.monotonic()
        before, self._pressed[key] = self._pressed.get(key, 0.0), now
        return now - before < _AGAIN_S

    def action_graceful_quit(self) -> None:
        if self._at_work and not self._again("ctrl+q"):
            self.notify(phrase("leave.at_work"), severity="warning", timeout=_AGAIN_S)
            return
        self._leave()

    async def action_quit(self) -> None:
        """Of the command palette."""
        self.action_graceful_quit()

    def action_ctrl_c(self) -> None:
        """Copies a selection. Otherwise the first press stops the answer on the screen, and a second one leaves."""
        if self._copy_selection():
            self.screen.clear_selection()
            if isinstance(self.focused, TextArea):
                self.focused.selection = Selection.cursor(self.focused.cursor_location)
            return
        if self._again("ctrl+c"):
            self._leave()
            return
        self._stop(self._active)
        self._whisper(phrase("leave.ctrl_c_again"))

    def action_esc(self) -> None:
        """Says no to a question. Otherwise it stops an answer, as in other tools of this kind. That takes two, because the first can be meant for a window that has just closed."""
        run, prompt = self._active, self.query_one("#prompt", PromptArea)
        if self.query_one(Viewer).display:          # its frame says so, whoever has the keys
            self._close_viewer()
            return
        if self.query_one(SessionPanel).in_use:
            self._leaves_panel()
            return
        if self.focused not in (None, prompt, self._pen):           # from a step back to where one writes
            self._pen.focus()
            return
        if run.question is not None:
            if run.question.field is not None:
                run.question.asks_again()           # as the card says
            else:
                run.question.action_refuse()
            return
        if not run.busy or run.turn.stopping:
            return
        if not (self._again("escape") and self._stop(run)):
            self._whisper(phrase("leave.esc_again"))

    def action_focus_next(self) -> None:
        self._walk(-1)

    def action_focus_previous(self) -> None:
        self._walk(1)

    def _walk(self, step: int) -> None:
        """Tab leads from the prompt up through all that can be opened in the conversation, the newest first, and Shift+Tab back down. In a window they do what they do everywhere."""
        if len(self.screen_stack) > 1:
            self.screen.focus_next() if step < 0 else self.screen.focus_previous()
            return
        conv, pen, card = self._active.conv, self._pen, self._active.question
        stops = [*(w for w in self.screen.focus_chain if conv in w.ancestors), *filter(None, [card if card and card.field is None else None]), pen]
        if self.focused in stops[:-1]:
            goal = stops[max(0, stops.index(self.focused) + step)]
        else:
            goal = stops[-2] if self.focused is pen and len(stops) > 1 else pen
        if goal not in (pen, card):
            conv.release_anchor()
        goal.focus()

    @property
    def _pen(self) -> TextArea:
        """What takes the words of the person: the prompt, or the field in which they change a command."""
        asked = self._active.question
        return asked and asked.field or self.query_one("#prompt", PromptArea)

    def _shortcuts(self) -> bool:
        """Whether a letter alone is a shortcut where the focus is."""
        return any(len(key) == 1 for key in self.screen.active_bindings)

    def _for_the_prompt(self, event: Key) -> bool:
        """A letter that nothing takes where the focus is."""
        focused = self.focused
        if not event.is_printable or event.key.rpartition("+")[0] or len(self.screen_stack) != 1 or isinstance(focused, TextArea) or not self.query("#prompt"):
            return False
        if isinstance(focused, Question) and (event.character.isdecimal() or self.query_one("#prompt", PromptArea).text):         # what stands there has nothing to do with the card
            return False
        answers = (asked := self._active.question) is not None and asked.field is None and event.character.isdecimal()
        return answers or not self._shortcuts() or event.character.isascii() and event.key not in self.screen.active_bindings

    def on_key(self, event: Key) -> None:
        """A key that nobody has taken. In silence somebody whose keyboard writes other letters would take koda for dead."""
        held, _, letter = event.key.rpartition("+")
        if not letter.isascii() and (held or self._shortcuts()) and "super" not in held and not self._again("other letters"):       # Cmd belongs to the terminal
            self.notify(phrase("keys.other_letters", key=event.key.capitalize()), severity="warning")

    def on_paste(self, event: Paste) -> None:
        """What is pasted, or a file that is dropped on the terminal, while something without a text has the keys."""
        if len(self.screen_stack) == 1 and not isinstance(self.focused, TextArea):
            if not self.query_one("#main").display:
                self._close_viewer()
            self._pen.focus()
            self._pen.insert(event.text)

    def _stop(self, run: SessionRun) -> bool:
        """Stops the answer that is being written. False when there is none."""
        if not run.busy:
            return False
        self._put_back(run, *run.runner.take())     # now, because the turn may have its answer already and would start what waits
        if not run.runner.cancel_turn():
            return False
        self._drop_question(run)
        run.turn.label, run.turn.stopping = phrase("activity.stopping"), True
        return True

    async def run_action(self, action, *where, **more) -> bool:
        """Textual cannot turn a page in a list that it has not laid out yet, and koda would end of it."""
        try:
            return await super().run_action(action, *where, **more)
        except KeyError:
            if "page_" not in str(action):
                raise
            return False

    async def _on_message(self, message) -> None:
        """Once koda closes, its widgets go one after the other, and nothing of a turn that still runs is drawn any more."""
        if isinstance(message, SessionMessage):
            run = None if self._close_requested else self._run_of(message)
            asking = isinstance(message, (ApprovalRequest, UserQuestion))
            if run is None or asking and run.turn.stopping:
                if asking:
                    message.resolve(False)
                return
            message.run = run
        try:
            await super()._on_message(message)
        except (NoMatches, MountError):         # they went in the middle of it
            if self.is_running and not self._close_requested:
                raise

    # --- when koda itself breaks: Textual would print a traceback with the values of all variables, keys among them. run_tui() tells of it instead ---

    @property
    def broke(self) -> Exception | None:
        """What has ended the screen, if it has not been closed by the person."""
        return self._exception.error if isinstance(self._exception, WorkerFailed) else self._exception

    def panic(self, *renderables) -> None:
        """Also without an error of the app, when the thread that reads the keys breaks. There is only a picture of it then."""
        drawn = next((stack for r in renderables for stack in getattr(getattr(r, "trace", None), "stacks", ())), None)
        e = RuntimeError(f"{drawn.exc_type}: {drawn.exc_value}" if drawn else "panic")
        for frame in drawn.frames if drawn else ():
            e.add_note(f"{frame.filename}:{frame.lineno} {frame.name}")
        self._exception = self._exception or e
        self._close_messages_no_wait()

    def give_back_terminal(self) -> None:
        """When a signal ends koda. Else it would stay as the screen has set it: no echo, no cursor, and the mouse would write into the command line."""
        if not (driver := self._driver):
            return
        said: list[str] = []
        write, driver.write = driver.write, said.append

        def hand_over() -> None:        # behind what still waits to be drawn
            write("".join(said))
            driver.close()

        driver.stop_application_mode()
        (last := threading.Thread(target=hand_over, daemon=True)).start()
        last.join(1)            # no longer: one that has been cut off takes nothing any more

    def _on_delivery_complete(self, event: DeliveryComplete) -> None:
        """Textual would say it in English, with the marks of its markup."""
        event.prevent_default()
        self.notify(phrase("palette.screen_saved", path=event.path))

    def _on_delivery_failed(self, event: DeliveryFailed) -> None:
        event.prevent_default()
        self.notify(phrase("palette.screen_not_saved", why=unforeseen(event.exception)), severity="error")

    def _fatal_error(self) -> None:
        self._close_messages_no_wait()

    def _leave(self) -> None:
        """Closes koda. on_unmount stops what is still running, and a turn that is stopped writes itself down."""
        self._close_requested = True
        Picture.take_all_back()         # while the terminal still shows the window they belong to
        for run in self._runs.values():
            run.runner.leave()
            run.runner.save_again()
        self.exit(any(r.session.turns for r in self._runs.values()))


def run_tui(args, before: Sequence[str] = ()) -> int:
    """before: what was said in the terminal, which the screen covers."""
    ws = Workspace(args.workspace)
    if (session := open_session(ws, args.resume, args.go_on)) is None:
        return 2

    settings, model_name, window, text, images = None, "", 0, "", True
    try:
        from ..config import load_model_settings
        settings = load_model_settings()
        fitted, served, text = match_local_server(settings)
        model_name, window = fitted.in_use[0], fitted.context_budget_tokens
        images = served.can_read_images(fitted)
    except Exception:       # the screen comes up all the same, and says so when it is asked for something
        pass

    app = KodaTui(
        ws, session, Memory(ws.root), None if args.no_mcp else mcp_dirs(ws.root, args.mcps_dir), auto_yes=args.yolo, settings=settings,
        model_name=model_name, window=window, images=images, notice="\n".join(filter(None, [*before, text, gone_settings()])),
    )
    log = child_log_path(ws.root)       # of the servers, whose stderr would end up in the middle of the screen
    size = log_size(log)
    before_a_signal(app.give_back_terminal)
    try:
        app.run()
        broke = app.broke
    except Exception as e:      # it could not even close, mostly because of what has broken it before
        broke = app.broke or e
    if broke:
        _err(told(broke))
    final = app.runner.session      # the one on the screen at the end, not the one koda started with
    if app.runner.unsaved:
        _err(phrase("session.not_saved", session=final.id))
    elif final.turns:
        _err(phrase("session.saved", session=final.id))
    farewell()
    if log_size(log) > size:
        _err(phrase("mcp.log", path=log))
    return 2 if broke else 0
