from __future__ import annotations

import asyncio
import threading
import time
from functools import partial

from rich.cells import cell_len
from rich.text import Text
from textual import on
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.events import Key, MouseDown
from textual.screen import Screen
from textual.theme import Theme
from textual.widgets import Footer, Markdown, OptionList, Static, TextArea
from textual.widgets.option_list import Option

from ..cli import _err, farewell, open_session, retry_text, server_lost, tests_text
from .. import claude
from ..tools import todo
from ..config import DEFAULT_CONTEXT_BUDGET, OUTPUT_ROOM, switch_model
from ..gitinfo import git_ref
from ..proc import still_up
from ..llm import EFFORTS, asks_local_server, coder_thinks, effort_of, match_local_server, select_provider, window_of
from ..mcp import (check_server, child_log_path, config_path, connect_mcp, connect_server, disconnect_server, find_config,
                   mcp_dirs, remove_config, set_enabled, write_config)
from ..agent import says_a_rule
from ..memory import SCOPES, Memory, parse_remember
from ..session import Session, SessionBusy
from ..session_turn import UNDO_MARKS, Undo
from ..textfile import tame
from ..tools.sandbox import guard
from ..workspace import Workspace
from .paths import index_paths, match_paths
from .model import (
    DIFF_TOOLS,
    ApprovalRequest,
    UsageUpdate,
    CompactDone,
    Delivered,
    McpLoaded,
    MemorySaved,
    PhaseEvent,
    ReasoningEnd,
    ReplyStart,
    TokenChunk,
    TurnCancelled,
    TodoList,
    ToolEnd,
    ToolStart,
    TurnDone,
    TurnFailed,
    UndoDone,
    tamed,
)
from .runner import TuiTurnRunner
from .tool_handler import tool_title
from .widgets import (
    AgentStep,
    ApprovalModal,
    ConfirmScreen,
    DiffBlock,
    ExploreStep,
    InfoScreen,
    McpAddScreen,
    McpScreen,
    ModelScreen,
    ProcessGroup,
    PromptArea,
    ReasoningStep,
    SessionPanel,
    SessionPicker,
    StepLine,
    WorkLine,
    elapsed_text,
    in_short,
    tally,
    todo_text,
)

_HINT = "요청 입력…  (Alt+Enter·Ctrl+J 줄바꿈 · /help 명령 · Ctrl+Q 종료)"
_BUSY_HINT = "작업 중에도 입력할 수 있습니다. 보낸 말은 다음 단계에서 바로 전달됩니다"
_IDLE_ONLY = ("/compact", "/undo")      # 진행 중인 턴과 같은 이력·파일을 건드리는 명령
_TYPING_PAUSE_S = 1.0   # 이만큼 손을 멈춘 뒤에 승인 창을 띄운다. 치던 글자가 승인 키로 들어가면 안 된다
_REVIEW_AFTER_S = 20.0  # 이만큼 조용하면 세션에서 기억할 것을 훑는다. 모델 서버를 다음 요청과 다투지 않게 쉬는 동안에만 한다
_CTRL_C_WINDOW_S = 2.0  # 이 안에 Ctrl+C 를 한 번 더 누르면 종료
_SPINNER = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"  # rich 'dots' 프레임 — toad/Claude Code 계열 표준 스피너
_GAUGE_CELLS = 10  # 상태줄 컨텍스트 게이지 칸 수
_GRID_COLS, _GRID_ROWS = 10, 5   # /context 격자. Claude Code 의 20x10 은 koda 예산 규모에 과하다
_GRID_CELLS = _GRID_COLS * _GRID_ROWS
_ON_SCREEN = 50     # requests a conversation shows. Textual arranges every widget anew for every piece of an answer


def _pad(s: str, width: int) -> str:
    """표시 폭 기준 좌측 정렬. 한글은 두 칸을 차지해 파이썬 문자열 폭 지정으로는 열이 어긋난다."""
    return s + " " * max(0, width - cell_len(s))
# /context 범주 색 — 테마 변수라 라이트·다크에 함께 적응한다. 범주 순서와 같은 순서로 쓴다.
_CTX_COLORS = ("text-primary", "text-secondary", "text-accent", "text-success", "primary", "text-error", "warning")

# TUI 전용 단계 라벨 (CLI 의 대괄호 라벨보다 자연스러운 동사형).
# 색상은 theme_variables 키 (self._theme_color 로 라이트/다크 적응 조회).
_PHASE_TUI = {
    "verify": ("결과 검증", "success"),
}
# What the activity bar says of a turn when no step has a name of its own.
_WORKING, _AWAY, _STOPPING = "작업 중", "모델 서버를 기다리는 중", "중단 중"

# koda 브랜드 다크 테마 (toad 참조: 다크 네이비 배경 · 보라 accent · 민트 그린 성공 · 골드 · 로즈).
# 색은 Textual 시맨틱 토큰으로만 참조한다(_theme_color) — /theme 로 내장 테마 교체 가능.
_VERDICTS = {"": ("✓", "success", ""), "pass": ("✓", "success", "검증 통과"), "unverified": ("?", "warning", "확인하지 못함"), "fail": ("✗", "error", "검증을 통과하지 못함")}         # mark, color and words below an answer
KODA_DARK = Theme(
    name="koda-dark",
    primary="#7c74f4",     # 보라 — 브랜딩·강조
    secondary="#bb9af7",   # 밝은 보라
    accent="#bb9af7",      # accent 는 아껴 쓴다 (toad 원칙)
    success="#7ee787",     # 민트 그린 — 성공·셸
    warning="#e0af68",     # 골드
    error="#f7768e",       # 로즈 — 경고/실패
    foreground="#c0caf5",
    background="#191a24",   # 다크 네이비
    surface="#22242f",
    panel="#2a2d3e",
    dark=True,
)


class KodaScreen(Screen):
    """기본 화면. 스트리밍 재렌더로 이미 떼어진 문단을 클릭하면 textual 8.2 의 선택 시작 코드가 parent=None 으로 죽으므로(컴포지터 맵이 한 프레임 늦다) 그 클릭만 버린다."""

    def _forward_event(self, event) -> None:
        if isinstance(event, MouseDown) and not self.app.mouse_captured:
            widget, _ = self.get_widget_and_offset_at(event.x, event.y)
            if widget is not None and not widget.is_attached:
                self._select_state = None
                return
        super()._forward_event(event)


class SessionRun:
    """세션 하나의 실행·표시 상태. 세션들이 동시에 돌아도 대화 영역·스트림·과정 그룹·토큰이 섞이지 않도록 한곳에 모은다."""

    def __init__(self, app, ws, session, memory, auto_yes: bool, run_task_fn):
        self.runner = TuiTurnRunner(app, ws, session, memory, auto_yes, run_task_fn=run_task_fn)
        self.conv = VerticalScroll(classes="conversation")
        self.conv.display = False        # 활성 세션만 보인다. 배경 세션은 자기 컨테이너에 계속 그린다
        if not session.branch:   # 브랜치·기준 커밋을 세션에 새긴다(저장소가 아니면 빈 값)
            session.branch, base = git_ref(ws.root)
            session.base_commit = session.base_commit or base
        self.busy = False
        self.failed = False       # 마지막 턴이 실패했는지 (패널의 ✕ 표시)
        self.approval: ApprovalRequest | None = None   # 대기 중인 승인 요청 — 이 세션으로 전환할 때 모달을 띄운다
        self.unsent = ""                 # 보고 있지 않은 세션의 입력창 글. 처리하지 못해 돌려줄 요청도 여기 쌓였다가 그 세션을 열 때 나온다
        self.draft = ""                  # 이번 턴 스트림 누적 — retry 리셋·finalize 폴백 판단용
        self.reply_md = None             # 지금 모델 응답 하나가 쓴 산문과 그 시작 위치. 재시도하면 여기부터 지운다
        self.reply_at = self.reply_draft_at = 0
        self.answer_from = self.answer_draft_at = 0     # and where the answer began that it may be a part of
        self.called = self.listed = False   # the running reply has asked for a tool, or for nothing but a new list of what there is to do
        self.prose_text = ""             # 열려 있는 산문 세그먼트의 원문
        self.prose_stream = None
        self.prose_md = None             # 현재 산문 세그먼트. 열려 있는 동안 도착한 사고는 그 앞 그룹으로 간다
        self.turn_widgets: list = []     # 이번 턴 mount 위젯(질의 Static 제외) — retry 폐기용
        self.cur_group: ProcessGroup | None = None
        self.prose_group: ProcessGroup | None = None
        self.cur_explore: ExploreStep | None = None
        self.tool_steps: dict = {}       # run_id → StepLine (ToolStart↔ToolEnd 매칭)
        self.agents: dict[str, AgentStep] = {}      # sub-agents of this turn, by their key, see notes
        self.todos: list[dict] = []
        self.work: WorkLine | None = None           # of the last turn that is over
        self.turn_t0 = 0.0
        self.review_timer = None         # 조용해지면 기억할 것을 훑는 타이머
        self.think_tok = 0               # reasoning 진행 (think:N) — 토큰 도착 시 해제
        self.label = ""                  # 활동바 단계 라벨
        self.detail = ""                 # 현재 실행 중인 도구명
        self.tokens = [0, 0]             # 세션 누적 입력/출력 토큰 (/status)
        self.left_out = 0                # requests that are not on the screen any more

    @property
    def session(self):
        return self.runner.session

    @property
    def queue(self) -> list[str]:
        """작업 중에 보낸 말. 에이전트가 다음 단계에서 가져가고, 답이 이미 나왔으면 다음 턴이 된다."""
        return self.runner.queue

    @property
    def state(self) -> str:
        if self.approval is not None:
            return "approval"
        if self.busy:
            return "running"
        return "failed" if self.failed else "idle"


class KodaTui(App):
    TITLE = "koda"
    # 텍스트 선택은 켜 둔다. 드래그로 고른 뒤 놓으면 클립보드(OSC 52)로 복사되고, Ctrl+C 도 선택이 있으면 복사다.
    # 과거 표 셀 클릭 크래시(textual 8.2.8) 회피용으로 꺼 두었으나 스트리밍 재렌더 중 클릭·드래그 반복으로도 재현되지 않아 되살렸다.
    BINDINGS = [
        ("ctrl+q", "graceful_quit", "종료"),
        ("ctrl+b", "toggle_panel", "세션 패널"),
        # Ctrl+C 는 단계형: 답변 중이면 중단, 2초 안에 한 번 더 누르면 종료. 입력창(TextArea) focus 시 기본은 copy 라 priority 로 이긴다.
        Binding("ctrl+c", "ctrl_c", "중단/종료", priority=True, show=False),
        Binding("escape", "esc", "중단", show=False),
    ]
    CSS = """
    #body { height: 1fr; }
    #main { width: 1fr; height: 1fr; }
    #conv_stack { width: 1fr; height: 1fr; }
    #session_panel { width: 30; height: 1fr; background: $panel; padding: 0 1; }
    #session_panel.-hidden { display: none; }
    #sp_title { height: 1; text-style: bold; color: $accent; margin-bottom: 1; }
    #sp_list { height: 1fr; border: none; background: transparent; padding: 0; }
    #sp_list > .option-list--option { padding: 0 0 1 0; }
    #sp_hint { height: auto; color: $text-muted; }
    Question { align: center middle; }
    #question { width: 100%; max-width: 90; height: auto; max-height: 100%; border: thick $error; background: $surface; padding: 1 2; }
    #question_title { dock: top; height: auto; padding-bottom: 1; }
    #question VerticalScroll { height: auto; max-height: 100%; }
    #question_body { color: $text; background: $boost; padding: 0 1; }
    #question_answers { dock: bottom; height: auto; padding-top: 1; }
    #question_keys { color: $text-muted; }
    #question_answers Horizontal { height: auto; align-horizontal: center; }
    #question_answers Button { min-width: 8; margin: 0 1 0 0; }
    .conversation { width: 1fr; height: 1fr; padding: 0 1; }
    #prompt { height: auto; max-height: 10; }
    #path_picker { height: auto; max-height: 12; border: none; background: $panel; padding: 0 1; }
    #activity { height: 1; padding: 0 1; }
    #statusline { height: 1; background: $panel; color: $text-muted; padding: 0 1; }
    .user-turn { height: auto; padding: 1 2; margin: 1 0; border-left: thick $accent; background: $primary 28%; color: $text; text-style: bold; }
    .user-turn:ansi { background: ansi_white; color: ansi_black; }
    .diff-block { margin: 0 0 1 0; padding: 0 0 0 2; }
    .turn-footer { color: $text-muted; margin: 0 0 1 0; }
    SessionPicker { align: center middle; }
    #session_dialog { width: 90%; max-width: 110; height: auto; max-height: 80%; border: thick $primary;
                      background: $surface; padding: 1 2; }
    #session_title { margin-bottom: 1; }
    McpScreen { align: center middle; }
    #mcp_dialog { width: 90%; max-width: 110; height: auto; max-height: 80%; border: thick $primary;
                  background: $surface; padding: 1 2; }
    #mcp_title { margin-bottom: 1; }
    #mcp_list { height: auto; max-height: 10; }
    #mcp_detail { color: $text-muted; margin-top: 1; height: auto; max-height: 14; }
    #mcp_dirs { color: $text-muted; margin-top: 1; }
    McpAddScreen { align: center middle; }
    #mcp_add_dialog { width: 90%; max-width: 110; height: auto; border: thick $primary; background: $surface; padding: 1 2; }
    #mcp_add_title { text-style: bold; margin-bottom: 1; }
    #mcp_add_hint { color: $text-muted; margin-bottom: 1; }
    InfoScreen { align: center middle; }
    ModelScreen { align: center middle; }
    #model_dialog { width: 80%; max-width: 100; height: auto; border: thick $primary; background: $surface; padding: 1 2; }
    #model_title, #model_form_title { margin-bottom: 1; text-style: bold; }
    #model_providers { height: auto; }
    #model_form { height: auto; }
    #model_form Input { margin-bottom: 1; }
    #model_hint { color: $text-muted; }
    #info_dialog { width: 80%; max-width: 100; height: auto; max-height: 80%; border: thick $primary;
                   background: $surface; padding: 1 2; }
    #info_title { margin-bottom: 1; text-style: bold; }
    #info_scroll { height: auto; max-height: 100%; }
    #info_body { color: $text-muted; height: auto; }
    ProcessGroup, StepLine { border: none; background: transparent; padding: 0; margin: 0; }
    ProcessGroup CollapsibleTitle, StepLine CollapsibleTitle { color: $text-muted; padding: 0; }
    ProcessGroup > Contents { padding: 0 0 0 2; }
    StepLine > Contents { padding: 0 0 0 2; }
    .work-line { color: $text-muted; height: 1; }
    .work-line:hover, .work-line:focus { color: $text; }
    #todo { height: auto; max-height: 8; text-wrap: nowrap; text-overflow: ellipsis; padding: 0 1; border-left: thick $accent; margin: 1 1 0 1; }
    StepLine Static { color: $text-muted; }
    StepLine.-run CollapsibleTitle { color: $text-disabled; }
    StepLine.-fail CollapsibleTitle { color: $error; }
    ReasoningStep CollapsibleTitle { text-style: italic; }
    """

    def __init__(self, ws, session, memory, mcp_dirs: list | None, auto_yes: bool,
                 run_task_fn=None, model_name: str = "", settings=None, notice: str = "", window: int = 0, effort: str = ""):
        super().__init__()
        self._notice = notice          # 화면이 뜨자마자 알릴 것 (꺼져 있는 로컬 서버 등)
        self._effort = effort           # of thinking, by the name the model in use has for it
        self._window = window          # of the model in use, as its server says. The settings keep what is configured, because the next model can have more
        self._ws = ws
        self._memory = memory
        self._settings = settings      # /model 이 교체한다. 모든 세션이 공유(runner.settings 로 접근)
        self._mcp_tools: list = []     # 연결된 MCP 도구 — 모든 세션이 공유(runner.mcp_tools 로 접근)
        self._auto_yes = auto_yes
        self._run_task_fn = run_task_fn
        # 세션 하나 = SessionRun 하나. 여러 세션이 동시에 턴을 돌 수 있고, 화면 전환은 활성 세션 교체다.
        self._runs: dict[str, SessionRun] = {}
        self._active_id = session.id
        self._new_run(session)
        self._model_name = model_name
        self._mode = "yolo" if auto_yes else "manual"   # 승인 모드 뱃지(statusline) — --yolo 자동 승인
        self._ctrl_c_at = self._esc_at = 0.0           # 마지막 Ctrl+C·Esc 시각(연타 판정)
        self._last_key: Key | None = None
        self.last_key_at = 0.0         # when the last key was pressed, wherever it went. Every key is told the time of the one before it: letters of a text are no answer to a question that comes up meanwhile
        # MCP 는 화면이 뜬 뒤 백그라운드로 붙는다(None 이면 --no-mcp). 결과는 /mcp 화면과 상태줄에 보인다.
        self._mcp_dirs = mcp_dirs
        self._mcp: list = []
        self._mcp_left: list = []             # servers that a change in /mcp has replaced while a turn was at work
        self._mcp_connecting = bool(mcp_dirs)
        self._mcp_lock = asyncio.Lock()       # changes in a row come one after the other, or each would start servers the other knows nothing of
        self._gauged = -1                     # what the server had counted when the gauge was drawn
        self._baseline: list | None = None    # 고정 몫(시스템·도구·스킬·메모리)의 범주별 토큰 추정 (MCP 변경 시 무효화)
        self._path_index: list[str] = []      # @경로 후보용 워크스페이스 색인 (3초마다 갱신)
        self._path_index_at = 0.0
        self._picker_dismissed: str | None = None  # Esc 로 닫은 토큰(@경로·/명령). 같은 토큰이면 다시 띄우지 않는다
        self._picker_start = (0, 0)               # 선택 시 바꿀 구간의 시작
        # 이름 주의: _closing 은 textual MessagePump 내부 플래그라 덮어쓰면 post_message 가
        # 조용히 드롭된다 — 쓰지 말 것.
        self._close_requested = False
        self._thinking_visible = True
        self._spin_i = 0
        # 슬래시 커맨드 레지스트리 — /help 목록·placeholder 의 단일 출처.
        self._commands: dict[str, tuple[str, object]] = {
            "/help": ("사용 가능한 명령 목록", self._cmd_help),
            "/compact": ("대화 앞부분을 기록으로 줄이기", self._cmd_compact),
            "/undo": ("마지막 턴이 바꾼 파일 되돌리기 (한 번 더 쓰면 그 앞 턴, /undo skip 은 그 턴을 건너뛰기)", self._cmd_undo),
            "/clear": ("새 스레드 시작(대화 맥락 초기화)", self._cmd_clear),
            "/resume": ("저장된 세션 열기: /resume [session-id] (인자 없으면 목록에서 선택)", self._cmd_resume),
            "/rename": ("세션 이름 바꾸기: /rename <이름> (인자 없으면 현재 이름 표시)", self._cmd_rename),
            "/mcp": ("MCP 서버 상태·도구 보기, 재연결·끄기", self._cmd_mcp),
            "/status": ("세션·모델·MCP 상태 보기", self._cmd_status),
            "/context": ("컨텍스트 예산이 어디에 쓰이는지 범주별로 보기", self._cmd_context),
            "/model": ("모델 전환 (대화형). 단축: /model <모델명> [provider=…] [base_url=…] [key=…], 사고 강도만: /model effort=low", self._cmd_model),
            "/memory": ("메모리 내용 보기", self._cmd_memory),
            "/remember": ("메모리에 저장: /remember [user|project] <내용>", self._cmd_remember),
            "/theme": ("테마 변경: /theme <이름> (인자 없으면 목록)", self._cmd_theme),
            "/thinking": ("사고 줄 표시 전환: /thinking [show|hide]", self._cmd_thinking),
            "/exit": ("저장 후 종료", self._cmd_exit),
            "/quit": ("저장 후 종료", self._cmd_exit),
        }

    # --- 세션 실행 단위 ---

    @property
    def _active(self) -> SessionRun:
        return self._runs[self._active_id]

    @property
    def runner(self) -> TuiTurnRunner:
        """활성 세션의 runner. 세션마다 하나씩 있고 설정·MCP 도구는 앱이 공유한다."""
        return self._active.runner

    @property
    def conv(self) -> VerticalScroll:
        """활성 세션의 대화 컨테이너."""
        return self._active.conv

    @property
    def _at_work(self) -> bool:
        """Whether a turn runs in any session."""
        return any(r.busy for r in self._runs.values())

    def _new_run(self, session) -> SessionRun:
        run = SessionRun(self, self._ws, session, self._memory, self._auto_yes, self._run_task_fn)
        self._runs[session.id] = run
        return run

    def _run_of(self, msg) -> SessionRun:
        """메시지를 낸 세션의 실행 단위. 표시가 없거나(직접 post) 이미 닫힌 세션이면 활성 세션으로 본다."""
        return self._runs.get(getattr(msg, "session_id", "") or "", self._active)

    async def on_event(self, event) -> None:
        if isinstance(event, Key) and event is not self._last_key:      # a key that nobody took bubbles up here a second time
            self._last_key = event
            event.before, self.last_key_at = self.last_key_at, event.time
        await super().on_event(event)

    # --- 레이아웃 ---

    def compose(self) -> ComposeResult:
        with Horizontal(id="body"):
            yield SessionPanel(self._ws.root.name, id="session_panel")
            with Vertical(id="main"):
                with Vertical(id="conv_stack"):
                    yield self._active.conv
                yield Static("", id="todo", markup=False)
                yield Static("", id="activity", markup=False)
                yield Static(self._statusline_text(), id="statusline", markup=False)
                yield OptionList(id="path_picker")
                yield PromptArea(id="prompt", tab_behavior="focus", placeholder=_HINT)
        yield Footer()

    def get_default_screen(self) -> Screen:
        return KodaScreen(id="_default")

    def notify(self, message: str, *, title: str = "", severity="information", timeout=None, markup: bool = False) -> None:
        # 알림 본문엔 명령 안내의 [provider=…] 나 메모리 내용처럼 대괄호가 흔하다. Rich 마크업으로 해석하면 MarkupError 로 앱이 죽는다.
        super().notify(message, title=title, severity=severity, timeout=timeout, markup=markup)

    def on_mount(self) -> None:
        self.register_theme(KODA_DARK)
        self.theme = "koda-dark"
        self._active.conv.display = True
        self.query_one("#activity", Static).display = self.query_one("#todo", Static).display = False
        self.query_one("#path_picker", OptionList).display = False
        self._activity_timer = self.set_interval(0.125, self._tick_activity, pause=True)
        if self.size.width < 100:
            self.query_one(SessionPanel).add_class("-hidden")   # 좁은 화면은 접힌 채 시작 (Ctrl+B 로 펼침)
        self.refresh_panel()
        self.query_one("#prompt", PromptArea).focus()
        if self._active.session.history:        # koda --resume or --continue
            self.call_later(self._replay_history, self._active, self._active.session.history)
        if self._notice:
            self.notify(self._notice, severity="warning", timeout=10)
        if self._mcp_dirs:
            self._mcp_work(self._connect_all_mcp)

    def get_system_commands(self, screen):
        # maximize 는 한 위젯으로 화면을 덮어 대화·입력·상태줄을 가린다. koda 는 이 넷이 한 화면에
        # 공존하는 단일 뷰라, 어떤 위젯(입력창·툴 블록 등)을 최대화해도 답변이 안 보이는 깨진 상태가
        # 된다. 그래서 커맨드 팔레트에서 maximize 명령을 통째로 뺀다(#21). maximize 의 유일한 트리거다.
        for command in super().get_system_commands(screen):
            if command.callback == screen.action_maximize:
                continue
            yield command

    # --- statusline: 모델 · 승인 모드 · MCP · 컨텍스트 잔량 · 상태 ---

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
        """요청마다 앞에 실리는 몫의 범주별 내역 (이름, 토큰, 부가, 연결 커맨드). 토큰은 추정이다.
        시스템 프롬프트를 세 번 조립해 차분으로 스킬·메모리 몫을 가른다(조립 로직을 복제하지 않으려는 것)."""
        if self._baseline is not None:
            return self._baseline
        try:
            from langchain_core.messages import SystemMessage

            from ..agent.context import count_tokens, schema_tokens
            from ..agent.run import system_prompt, tools_of
            from ..skills import load_skills

            def size(*parts) -> int:
                return count_tokens([SystemMessage(system_prompt("koda", *parts))])

            skills, builtin = load_skills(self._ws.root), tools_of(self.runner.session, self._ws)
            base, with_skills = size(), size(skills)
            with_memory = size(skills, None, self._memory.read())
            items = sum(len(self._memory.items(k)) for k in SCOPES)
            self._baseline = [
                ("시스템 프롬프트", base, "", ""),
                ("내장 도구", schema_tokens(builtin), f"{len(builtin)}개", ""),
                ("MCP 도구", schema_tokens(self._mcp_tools), f"{len(self._mcp_tools)}개", "/mcp"),
                ("스킬", with_skills - base, f"{len(skills)}개" if skills else "없음", ""),
                ("메모리", with_memory - with_skills, f"{items}개 항목", "/memory"),
            ]
        except Exception:
            self._baseline = []   # 추정 실패는 게이지를 막지 않는다. 관측된 토큰만으로 보인다
        return self._baseline

    def _context_rows(self, run: SessionRun) -> list[tuple[str, int, str, str]]:
        """/context 의 범주 목록. 합계가 _ctx_tokens 와 같아 상태줄 게이지와 어긋나지 않는다."""
        rows = self._static_rows()
        talk = max(0, self._ctx_tokens(run) - sum(tok for _, tok, _, _ in rows))
        left = max(0, self._ctx_budget - OUTPUT_ROOM - self._ctx_tokens(run))
        return [*rows, ("대화", talk, f"압축까지 {self._k(left)}", "/compact")]

    def _grid_cells(self, rows: list) -> list[int]:
        """범주별 격자 칸 수. 토큰이 있으면 최소 한 칸을 주고, 반올림 누적 초과분은 큰 범주부터 깎는다."""
        per = (self._ctx_budget / _GRID_CELLS) or 1
        cells = [max(1, round(tok / per)) if tok > 0 else 0 for _, tok, _, _ in rows]
        while sum(cells) > _GRID_CELLS:
            cells[cells.index(max(cells))] -= 1
        return cells

    def _ctx_tokens(self, run: SessionRun) -> int:
        """다음 요청에 실릴 토큰. 서버가 마지막 답에서 센 값이고, 아직 없으면 추정이다."""
        from ..agent.context import count_tokens
        transcript = run.session.transcript
        return transcript.counted or sum(tok for _, tok, _, _ in self._static_rows()) + count_tokens(transcript.view())

    def _statusline_text(self) -> Text:
        """모델 · 승인 모드 · 브랜치 · MCP · 컨텍스트 게이지. 진행 상태는 바로 위 활동바가 말하므로 문구로 중복하지 않는다."""
        run = self._active
        waiting = sum(r.approval is not None for r in self._runs.values() if r is not run)
        t = Text()
        if waiting:     # it waits for as long as it takes, and a narrow window has no panel. The branch and the servers make room for it
            t.append(f"◐ 다른 세션 승인 대기{f' {waiting}' if waiting > 1 else ''} ^B", style=f"bold {self._theme_color('warning')}")
            t.append(" · ", style="dim")
        t.append(self._model_name or "모델 미정", style="bold")
        t.append(f" · {self._mode}", style="dim")
        if (branch := run.session.branch) and not waiting:
            t.append(f" · ⎇ {branch}", style="dim")
        if self._mcp_dirs and not waiting:
            t.append(f" · {self._mcp_text()}", style="dim")
        # 게이지는 프롬프트에 실제로 실리는 전부(시스템·메모리·스킬·도구 스키마·히스토리·도구 출력)를 모델 예산과 견준다.
        self._gauged = run.session.transcript.counted
        used, budget = self._ctx_tokens(run), self._ctx_budget
        ratio = min(1.0, used / budget) if budget else 0.0
        color = self._theme_color("success") if ratio < 0.5 else self._theme_color("warning") if ratio < 0.8 else self._theme_color("error")
        filled = round(ratio * _GAUGE_CELLS)
        t.append("  컨텍스트 ", style="dim")
        t.append("█" * filled + "░" * (_GAUGE_CELLS - filled), style=color)
        t.append(f" {ratio:.0%}", style=f"bold {color}")
        return t

    def _mcp_text(self) -> str:
        if self._mcp_connecting:
            return "mcp 연결 중"
        failed = sum(1 for s in self._mcp if s.error and s.enabled)
        return f"mcp {len(self._mcp_tools)}" + (f" (실패 {failed})" if failed else "")

    def _refresh_statusline(self) -> None:
        self.query_one("#statusline", Static).update(self._statusline_text())

    @on(UsageUpdate)
    def _on_usage(self, msg: UsageUpdate) -> None:
        run = self._run_of(msg)
        run.tokens[0] += msg.input_tokens
        run.tokens[1] += msg.output_tokens

    # --- /status · /model ---

    def _active_model(self) -> tuple[str, str, str]:
        """(provider, 모델명, base_url). 설정이 없으면 표시용 이름만."""
        st = self._settings
        if st is None:
            return "", self._model_name, ""
        if st.primary == "local" and self._model_name != st.openai_model:       # the name of the cloud model means that koda has fallen back on it
            return "local", self._model_name or st.local_model, st.local_base_url
        return st.provider_name, st.openai_model, st.openai_base_url

    def _section_text(self, sections: list, footer: str = "") -> Text:
        """구획 제목·레이블·값으로 나눈 모달 본문. 제목은 강조, 레이블은 흐리게 준다."""
        muted, accent = "dim", self._theme_color("text-accent")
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
        mcp = "  ".join(f"{x.name}({'꺼짐' if not x.enabled else '실패' if x.error else len(x.tools)})" for x in self._mcp) \
            or ("연결 중" if self._mcp_connecting else "없음")
        open_ids = ", ".join(f"{r.session.id}{'(답변 중)' if r.busy else ''}" for r in self._runs.values())
        items = sum(len(self._memory.items(k)) for k in SCOPES)
        sections = [
            ("세션", [
                ("ID", f"{s.id} · {len(s.turns)}턴"),
                ("제목", s.title or "(아직 없음)"),
                ("브랜치", (s.branch or "(git 저장소 아님)") + (f" · 기준 {s.base_commit}" if s.base_commit else "")),
                ("열린 세션", f"{len(self._runs)}개 · {open_ids}"),
            ]),
            ("모델", [
                ("모델", f"{model} ({provider or '?'})"),
                ("엔드포인트", base_url or "(미설정)"),
                ("추론", f"{self._thinking()} · style={getattr(st, 'reasoning_style', '?')}"
                         f" · 구조화={getattr(st, 'structured_method', '?')}"
                         + (" · Responses API" if provider == "openai" and getattr(st, "use_responses_api", False) else "")),
            ]),
            ("환경", [
                ("승인", self._mode + self._granted_text()),
                ("OS 샌드박스", guard()),
                ("MCP", mcp),
                ("워크스페이스", str(self._ws.root)),
                ("뒤에서 도는 것", " · ".join(still_up()) or "없음"),
                ("메모리", f"{items}개 항목"),
            ]),
        ]
        self.push_screen(InfoScreen("상태  (ESC 닫기)",
                                    self._section_text(sections, "컨텍스트 사용량은 /context 로 본다.")))

    def _granted_text(self) -> str:
        grants = getattr(self.runner.approver, "grants", None)
        return " · 이번 세션 허용: " + ", ".join(s.label for s in grants.scopes) if grants and grants.scopes else ""

    async def _cmd_context(self, arg: str) -> None:
        """컨텍스트 예산이 어디에 쓰이는지 범주별로 보여준다. 도구를 가장 많이 쥔 coder 기준이다."""
        run, budget = self._active, self._ctx_budget
        rows = self._context_rows(run)
        cells = self._grid_cells(rows)
        used = sum(tok for _, tok, _, _ in rows)
        colors = [self._theme_color(c) for c in _CTX_COLORS]
        dim = muted = "dim"   # 테마의 text-muted 는 "auto 60%" 라 rich Text 스타일로 못 쓴다

        t = Text()
        t.append(f"  {self._model_name or '모델 미정'}  ", style="bold")
        t.append(f"{self._k(used)} / {self._k(budget)} 토큰  ", style="bold")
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
        t.append(f"  한 칸 = {self._k(round(budget / _GRID_CELLS))} 토큰\n\n", style=muted)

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
        t.append(_pad("남은 공간", 16))
        t.append(_pad(self._k(free), 8), style="bold")
        t.append(f"{free / budget:.1%}", style=muted)
        t.append("\n\n  " + ("서버가 마지막 답에서 센 값" if run.session.transcript.counted else "아직 답이 없어 추정한 값"), style=muted)
        self.push_screen(InfoScreen("컨텍스트  (ESC 닫기)", t))

    def _thinking(self) -> str:
        """Whether and how hard the agent thinks with the model in use."""
        if (st := self._settings) is None:
            return "effort=?"
        if st.reasoning_style == "off":
            return "모델이 정한 대로"
        if not coder_thinks(st, "openai" if self._model_name == st.openai_model else "local"):
            return "사고 끔(켜기: /model effort=medium)"
        return "사고 켬" if st.reasoning_style == "qwen" else f"effort={effort_of(self._model_name, self._effort or st.reasoning_effort)}"

    def _set_effort(self, effort: str) -> None:
        """Whoever names an effort wants the agent to think, which it does not by itself with a cloud model."""
        st = self._settings
        if st.reasoning_style == "off":
            self.notify("REASONING_STYLE=off 라 사고에 대한 설정을 모델에 보내지 않습니다. 바꾸려면 .env 에서 qwen 이나 effort 로 정하세요.", severity="warning", timeout=8)
            return
        self._settings, self._effort = st.model_copy(update={"reasoning_coder": "off"} if effort == "off" else {"reasoning_coder": "on", "reasoning_effort": effort}), ""
        if effort == "off":
            said = "사고를 끈다. 다음 요청부터 쓴다"
        elif st.reasoning_style == "qwen":
            said = "사고를 켠다. 다음 요청부터 쓴다. 이 서버에는 강도가 없어 켜고 끄기만 한다"
        else:
            said = f"사고 강도: {effort}. 다음 요청부터 쓴다. 모델에 없는 이름이면 가까운 것으로 바뀐다(/status)"
        self.notify(said, timeout=6)
        if asks_local_server(self._settings):
            self._look_at_model()

    async def _cmd_model(self, arg: str) -> None:
        # 인자 없음: provider 선택 → 모델명·base_url·키 입력 창. 인자 있음: 한 줄 단축 문법.
        usage = f"사용법: /model (대화형) 또는 /model <모델명> [provider=local|openai|anthropic|deepseek] [base_url=…] [key=…], 사고 강도만 바꾸려면 /model effort={'|'.join(EFFORTS)}|off"
        if self._settings is None:
            self.notify("설정을 읽지 못해 전환할 수 없습니다(.env 확인).", severity="warning", timeout=5)
            return
        if not arg:
            self.push_screen(ModelScreen(self._settings), self._apply_model_form)
            return
        words = arg.split()
        opts = dict(w.split("=", 1) for w in words if "=" in w)
        names = [w for w in words if "=" not in w]
        if (effort := opts.pop("effort", "")) in (*EFFORTS, "off") and not names and not opts:
            self._set_effort(effort)
            return
        if len(names) != 1 or effort:
            self.notify(usage, severity="warning", timeout=5)
            return
        self._switch_model(names[0], opts.get("provider", ""), opts.get("base_url", ""), opts.get("key", ""))

    def _apply_model_form(self, result) -> None:
        if result:
            self._switch_model(result["model"], result["provider"], result["base_url"], result["api_key"])

    def _switch_model(self, model: str, provider: str, base_url: str, api_key: str) -> None:
        try:
            new = switch_model(self._settings, model, provider=provider, base_url=base_url, api_key=api_key)
        except Exception as e:
            self.notify(f"전환 실패: {e}", severity="error", timeout=6)
            return
        if new.primary == "openai" and new.cloud != "custom" and not new.cloud_key:
            self.notify(f"{new.openai_base_url} 의 키가 없어 바꾸지 않았습니다. key=… 를 함께 주세요. 다른 회사의 키는 보내지 않습니다.", severity="warning", timeout=10)
            return
        if new.primary == "openai" and new.cloud == "anthropic" and (said := claude.missing()):
            self.notify(said, severity="warning", timeout=10)
            return
        self._settings = new
        self._model_name, self._window = new.local_model if new.primary == "local" else new.openai_model, 0
        self._refresh_statusline()
        self._look_at_model(switched=True)

    def _look_at_model(self, switched: bool = False) -> None:
        """Asks the server in use for its model and its window. switched: the user waits for a word about it. Otherwise a turn is over, and a local server may have been started or changed since the last look. No worker, because koda would have to wait for a server that is busy when it closes."""
        def look(settings) -> None:
            try:
                self._check_model(settings, switched)
            except Exception:       # koda is being closed, and there is no screen left to tell
                pass

        threading.Thread(target=look, args=(self._settings,), daemon=True, name="koda-model").start()

    def _check_model(self, settings, switched: bool) -> None:
        said = ""
        try:
            provider, reason = select_provider(settings)       # as the agent asks at every turn, so a fallback on the cloud model shows too
            if provider == "local":
                fitted, served, said = match_local_server(settings)
                name, base, window, effort = fitted.local_model, settings.local_base_url, fitted.context_budget_tokens, fitted.reasoning_effort
                if not switched and not served.id:
                    return          # it is away, so what is known of it stays
            else:
                name, base, window, effort = settings.openai_model, settings.openai_base_url, 0, ""
        except Exception as e:      # an address that is none, for one
            if switched:
                self.call_from_thread(self.notify, f"모델 서버를 확인하지 못했습니다: {type(e).__name__}: {e}", severity="error", timeout=8)
            return
        self.call_from_thread(self._model_is, settings, name, window, effort)
        if switched and provider != settings.primary:
            self.call_from_thread(self.notify, f"전환한 서버가 응답하지 않아 폴백 사용: {name} · {base} ({reason})", severity="warning", timeout=8)
        elif switched:
            self.call_from_thread(self.notify, f"모델 전환: {name} · {base}" + (f"\n{said}" if said else ""), severity="warning" if said else "information", timeout=8 if said else 5)

    def _model_is(self, settings, name: str, window: int, effort: str = "") -> None:
        if settings is self._settings:      # not after yet another /model
            self._model_name, self._window, self._effort = name, window, effort
            self._refresh_statusline()

    # --- MCP: connecting in the background and the /mcp screen. Workers on the app's own loop, because koda would have to wait for a thread when it closes ---

    def _mcp_work(self, work, *args) -> None:
        """What /mcp does goes on in the background. Whatever is wrong with the settings, it must not end koda and with it the turns of all sessions."""
        async def go() -> None:
            try:
                await work(*args)
            except Exception as e:
                self.notify(f"MCP 작업을 끝내지 못했습니다: {type(e).__name__}: {e}", severity="error", timeout=8)

        self.run_worker(go(), group="mcp")

    async def _connect_all_mcp(self) -> None:
        async with self._mcp_lock:
            before = self._mcp
            try:
                self._mcp = await connect_mcp(self._mcp_dirs, cwd=self._ws.root, before=before, in_use=self._at_work)
            except Exception as e:  # the adapter is not installed, for one. koda goes on with its own tools
                self.notify(f"MCP 사용 불가: {e}", severity="warning", timeout=6)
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

    async def _check_mcp(self) -> None:
        """A server can end while nobody calls it, so /mcp asks before it says that all is well."""
        servers = self._mcp
        seen = [(s.ended, s.error) for s in servers]
        await asyncio.gather(*(check_server(s) for s in servers if s.enabled))
        if seen != [(s.ended, s.error) for s in servers]:
            self.post_message(McpLoaded(self._mcp))

    @on(McpLoaded)
    def _on_mcp_loaded(self, msg: McpLoaded) -> None:
        self._mcp = msg.servers
        self._mcp_connecting = False
        self._apply_mcp()
        failed = [s.name for s in self._mcp if s.error and s.enabled]
        if failed:
            self.notify(f"MCP 연결 실패: {', '.join(failed)} (/mcp 로 확인)", severity="warning", timeout=6)
        for screen in self.screen_stack:        # also below the dialog that adds a server
            if isinstance(screen, McpScreen):
                screen.refresh_servers(connecting=False, servers=self._mcp)

    def _apply_mcp(self) -> None:
        """켜져 있고 연결된 서버의 도구만 다음 턴부터 쓴다(모든 세션 공통)."""
        self._mcp_tools = [t for s in self._mcp for t in s.active_tools]
        self._baseline = None   # 도구 목록이 바뀌면 고정 몫도 바뀐다
        self._refresh_statusline()

    async def _cmd_mcp(self, arg: str) -> None:
        def reconnect(server) -> None:
            server.enabled = True
            self.notify(f"MCP '{server.name}' 재연결 중…", timeout=3)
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
            def added(text) -> None:
                if text:
                    self._mcp_work(self._add_mcp, text)

            self.push_screen(McpAddScreen(), added)

        def delete(server) -> None:
            def done(ok) -> None:
                if ok:
                    self._mcp_work(self._delete_mcp, server)

            self.push_screen(ConfirmScreen("MCP 서버 삭제", f"'{server.name}' 설정 파일에서 이 서버를 지웁니다.", yes="삭제"), done)

        def persist(server) -> None:
            self._mcp_work(self._persist_mcp, server)

        self.push_screen(McpScreen(self._mcp, list(self._mcp_dirs or []), self._mcp_connecting,
                                   toggle, reconnect, add, delete, persist))
        self._mcp_work(self._check_mcp)

    # --- what /mcp adds, deletes and switches for good: the settings file is written, then what has changed is connected or closed ---

    async def _reload_mcp(self, note: str) -> None:
        self.notify(note, timeout=4)
        if self._mcp_dirs:
            await self._connect_all_mcp()

    async def _add_mcp(self, text: str) -> None:
        from ..mcpcli import spec_from_text

        parsed, why = None, ""
        try:
            parsed = spec_from_text(text)
        except ValueError as e:         # a quote that is not closed, or no address
            why = f" ({e})"
        if parsed is None:
            self.notify(f"설정을 읽지 못했습니다{why}. JSON 스니펫·URL·실행 명령 중 하나여야 합니다.", severity="warning", timeout=6)
            return
        name, spec = parsed
        try:
            path = write_config(config_path(name, "user", self._ws.root), name, spec)
        except OSError as e:
            self.notify(f"저장 실패: {e}", severity="error", timeout=6)
            return
        await self._reload_mcp(f"MCP '{name}' 추가됨 · {path}")

    async def _delete_mcp(self, server) -> None:
        try:
            path = remove_config(server.name, self._ws.root)
        except (OSError, ValueError) as e:
            self.notify(f"삭제 실패: {e}", severity="error", timeout=6)
            return
        if path is None:
            self.notify(f"설정 파일을 찾지 못했습니다: {server.name}", severity="warning", timeout=5)
            return
        await self._reload_mcp(f"MCP '{server.name}' 삭제됨")

    async def _persist_mcp(self, server) -> None:
        """On or off in the settings file, for later runs too. d only switches this session."""
        path = find_config(server.name, self._ws.root)
        if path is None:
            self.notify(f"설정 파일을 찾지 못했습니다: {server.name}", severity="warning", timeout=5)
            return
        on = not server.enabled
        try:
            set_enabled(path, server.name, on)
        except (OSError, ValueError) as e:
            self.notify(f"저장 실패: {e}", severity="error", timeout=6)
            return
        server.enabled = on
        await self._reload_mcp(f"MCP '{server.name}' {'켬' if on else '끔'} (설정에 기록)")

    def _theme_color(self, name: str) -> str:
        """테마 색상 hex 조회. 라이트/다크 자동 적응. The ANSI themes name colors of the terminal, which Rich knows without the prefix."""
        return self.theme_variables.get(name, name).removeprefix("ansi_")

    # --- 세션 패널: 목록 · 세션별 상태 표시 · 전환/새로/삭제 ---

    def _states(self) -> dict[str, str]:
        return {sid: run.state for sid, run in self._runs.items()}

    def _open_rows(self) -> list[dict]:
        """열려 있는 세션의 패널 행. 디스크를 읽지 않아 스피너 틱마다 써도 된다."""
        rows = []
        for sid, run in self._runs.items():
            s = run.session
            rows.append({"id": sid, "title": s.title, "turns": len(s.turns),
                         "first_task": s.turns[0]["task"] if s.turns else "", "branch": s.branch,
                         "answered": s.updated_at, "updated": s.updated_at or s.created_at})
        return rows

    def _panel_rows(self) -> list[dict]:
        """저장된 세션 목록에 열려 있는(아직 저장 전일 수 있는) 세션을 얹는다. 정렬은 마지막 답변 시각순이라 세션을 오가도 순서가 흔들리지 않는다."""
        rows = {r["id"]: tamed(r) for r in Session.summaries(self._ws.root)}
        for row in self._open_rows():
            rows[row["id"]] = tamed(row)
        return sorted(rows.values(), key=lambda r: r["updated"], reverse=True)

    def refresh_panel(self) -> None:
        self.query_one(SessionPanel).refresh_sessions(
            self._panel_rows(), self._active_id, self._states(), self._spin())

    def action_toggle_panel(self) -> None:
        panel = self.query_one(SessionPanel)
        panel.toggle_class("-hidden")
        if panel.has_class("-hidden"):
            self.query_one("#prompt", PromptArea).focus()

    @on(SessionPanel.Resume)
    async def _on_panel_resume(self, msg: SessionPanel.Resume) -> None:
        await self._switch_to(msg.session_id)

    @on(SessionPanel.New)
    async def _on_panel_new(self, msg: SessionPanel.New) -> None:
        await self._cmd_clear("")

    @on(SessionPanel.Delete)
    def _on_panel_delete(self, msg: SessionPanel.Delete) -> None:
        run = self._runs.get(msg.session_id)
        if msg.session_id == self._active_id:
            self.notify("현재 보고 있는 세션은 삭제할 수 없습니다 (다른 세션으로 옮긴 뒤 지우세요).", severity="warning", timeout=5)
            return
        if run is not None and run.busy:
            self.notify("답변 중인 세션은 삭제할 수 없습니다.", severity="warning", timeout=4)
            return

        def done(ok) -> None:
            if not ok:
                return
            if run is not None:     # it is open, so its screen goes as well, and a review, which would write the file anew, and what it has running
                self.run_worker(run.session.jobs.end())
                self._runs.pop(msg.session_id, None)
                run.runner.cancel_review()
                run.conv.remove()
            try:
                if Session.delete(self._ws.root, msg.session_id):
                    self.notify(f"세션 삭제됨: {msg.session_id}", timeout=3)
            except SessionBusy as e:
                self.notify(str(e), severity="warning", timeout=6)
            except OSError as e:
                self.notify(f"지우지 못했습니다: {e}", severity="error", timeout=6)
            self.refresh_panel()

        self.push_screen(ConfirmScreen("세션 삭제", f"세션 {msg.session_id} 의 저장 파일을 삭제합니다. 되돌릴 수 없습니다.", yes="삭제"), done)

    async def _switch_to(self, session_id: str) -> None:
        """세션 전환. 이미 열려 있으면 표시만 바꾸고(진행 중인 답변은 그대로 계속된다), 아니면 불러와 이력을 재생한다."""
        if session_id == self._active_id:
            self.query_one("#prompt", PromptArea).focus()
            return
        run = self._runs.get(session_id)
        if run is None:
            try:
                session = Session.load(self._ws.root, session_id)
            except FileNotFoundError:
                ids = ", ".join(Session.list_ids(self._ws.root)) or "없음"
                self.notify(f"세션 없음: {session_id} (목록: {ids})", severity="warning", timeout=6)
                return
            except Exception as e:      # a file that is broken or not koda's
                self.notify(f"세션 파일을 읽지 못했습니다: {session_id} ({type(e).__name__}: {e})", severity="error", timeout=8)
                return
            run = await self._mount_run(session)
        await self._activate(run)
        s = run.session
        self.notify(f"세션 전환 · {s.id} ({len(s.turns)}턴)" + (" · 답변 중" if run.busy else ""), timeout=3)
        if s.elsewhere:
            self.notify(f"예전 버전의 koda 로도 이 세션을 이어 썼습니다. 거기서 나눈 대화는 여기에 없고 {s.elsewhere} 에 있습니다.", severity="warning", timeout=15)

    async def _mount_run(self, session) -> SessionRun:
        run = self._new_run(session)
        await self.query_one("#conv_stack", Vertical).mount(run.conv)
        if session.history:
            await self._replay_history(run, session.history)
        return run

    async def _activate(self, run: SessionRun) -> None:
        prompt = self.query_one("#prompt", PromptArea)
        if run is not self._active:         # every session keeps its own half-written request
            self._active.unsent = prompt.text
            prompt.clear()
        self._active.conv.display = False
        self._active_id = run.session.id
        run.conv.display = True
        run.conv.anchor()
        self._put_back(run)
        self._refresh_statusline()
        self._sync_activity()
        self.refresh_panel()
        if run.approval is not None:
            self._show_approval(run)        # 배경에서 밀린 승인 요청은 그 세션을 열 때 묻는다
        else:
            prompt.focus()

    # --- 활동바: 스피너 + 단계 + 경과 초 (+ reasoning 토큰) ---

    @staticmethod
    def _goes_on(run: SessionRun) -> None:
        """The model writes or a tool begins, so what the bar said of the time before is over."""
        run.think_tok = 0
        if run.label != _STOPPING:
            run.label = _WORKING

    def _activity_on(self, run: SessionRun, label: str) -> None:
        run.turn_t0 = time.monotonic()
        run.think_tok = 0
        run.label = label
        run.detail = ""
        self._sync_activity()
        self._tick_activity()

    def _sync_activity(self) -> None:
        """활동바 표시와 타이머를 활성 세션·전체 실행 상태에 맞춘다. 배경 세션이 돌면 타이머는 계속 돈다(패널 스피너)."""
        self.query_one("#activity", Static).display = self._active.busy
        self._show_todos()
        self.query_one("#prompt", PromptArea).placeholder = _BUSY_HINT if self._active.busy else _HINT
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
            elapsed = int(time.monotonic() - run.turn_t0)
            # 경과시간 3단계 색상 — 로컬 LLM 추론이 원래 느릴 수 있으므로 실패 신호가 아니라 '오래 걸리고 있다'는 표시다.
            if elapsed < 10:
                time_color = self._theme_color("success")
            elif elapsed <= 30:
                time_color = self._theme_color("warning")
            else:
                time_color = self._theme_color("error")
            t = Text()
            accent = self._theme_color("accent")
            t.append(self._spin() + " ", style=f"bold {accent}")
            t.append("승인 대기" if run.approval is not None else run.label or _WORKING, style="bold")
            if run.detail:
                t.append(f" · {' '.join(run.detail.split())[:60]}" + (f" 외 {len(run.tool_steps) - 1}" if len(run.tool_steps) > 1 else ""), style="dim")
            t.append(f" · {elapsed_text(elapsed)}", style=f"bold {time_color}")
            if run.think_tok:
                t.append(f" · 생각 중 ~{run.think_tok} tok", style="dim italic")
            if run.queue:
                t.append(f" · 대기 중인 요청 {len(run.queue)}건", style="bold")
            self.query_one("#activity", Static).update(t)
            for agent in run.agents.values():
                agent.tick()
        if self._active.session.transcript.counted != self._gauged:      # the agent has added a reply, or the conversation has been cut
            self._refresh_statusline()
        # 패널의 세션별 상태(스피너·승인 대기)도 같은 주기로 갱신한다.
        self.query_one(SessionPanel).set_states(self._open_rows(), self._active_id, self._states(), self._spin())

    def on_unmount(self) -> None:
        self._activity_timer.stop()
        for run in self._runs.values():     # an app that ends for any reason leaves nothing working without a screen
            run.runner.cancel_turn()
            run.runner.cancel_review()

    def _spin(self) -> str:
        return _SPINNER[self._spin_i]

    # --- 자동완성: 커서 앞 @토큰(파일·폴더)이나 첫 단어 /명령에 맞는 후보를 입력창 위에 띄운다 ---

    def _paths(self) -> list[str]:
        if time.monotonic() - self._path_index_at > 3:
            self._path_index = index_paths(self._ws)
            self._path_index_at = time.monotonic()
        return self._path_index

    def _candidates(self, prompt: PromptArea) -> tuple[str, list[Option], tuple[int, int]]:
        """(토큰, 후보, 시작 위치). 후보의 id 는 선택 시 입력창에 들어갈 완성 텍스트다."""
        if token := prompt.at_token():
            opts = [Option(p, id="@" + p + ("" if p.endswith("/") else " ")) for p in match_paths(token[0], self._paths())]
            return token[0], opts, token[1]
        if token := prompt.slash_token():
            opts = [Option(Text.assemble((name, "bold"), "  ", (summary, "dim")), id=name + " ")
                    for name, (summary, _fn) in self._commands.items() if name.startswith(token[0]) and name != token[0]]
            return token[0], opts, token[1]
        return "", [], (0, 0)

    @on(TextArea.Changed, "#prompt")
    @on(TextArea.SelectionChanged, "#prompt")
    def _refresh_picker(self, event=None) -> None:
        prompt = self.query_one("#prompt", PromptArea)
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

    # --- 입력/명령 ---

    @on(PromptArea.Submitted)
    async def _on_submit(self, event: PromptArea.Submitted) -> None:
        line, run = event.value.strip(), self._active
        if not line or self._close_requested:
            return
        name, *arg = line.split(maxsplit=1)
        if line.startswith("/") and "/" not in name[1:]:        # a request can begin with a path: a file dropped on the terminal arrives as one
            entry = self._commands.get(name)
            if entry is None:
                self.notify(f"알 수 없는 명령: {name} (/help 로 목록 확인)", severity="warning", timeout=4)
                self._put_back(run, event.value)
            elif run.busy and name in _IDLE_ONLY:
                self.notify(f"{name} 는 답변이 끝난 뒤에 쓸 수 있습니다.", severity="warning", timeout=4)
                self._put_back(run, event.value)
            else:
                try:
                    await entry[1]("".join(arg))
                except Exception as e:      # a full disk or an odd file must not end koda, and with it the turns of all sessions
                    self.notify(f"{name} 을(를) 끝내지 못했습니다: {type(e).__name__}: {e}", severity="error", timeout=8)
                    self._put_back(run, event.value)
            return
        if run.busy:
            run.queue.append(line)
            self._tick_activity()
            return
        await self._start_turn(run, line)

    async def _start_queued(self, run: SessionRun) -> None:
        if run.queue and not run.busy and not self._close_requested:
            await self._start_turn(run, run.queue.pop(0))

    def _give_back(self, run: SessionRun, left) -> None:
        """A turn that was stopped or failed: what has no answer yet and what still waits go back to the prompt, instead of being sent into a changed situation."""
        self._put_back(run, *left, *run.runner.take())

    def _put_back(self, run: SessionRun, *texts: str) -> None:
        """Text that was not sent returns to the prompt of its session, in front of what has been typed there since. A session that is not on the screen keeps it until it is."""
        run.unsent = "\n".join(filter(None, [*texts, run.unsent]))
        if run.unsent and run is self._active:
            prompt = self.query_one("#prompt", PromptArea)
            prompt.text = "\n".join(filter(None, [run.unsent, prompt.text]))
            prompt.move_cursor(prompt.document.end)
            run.unsent = ""

    # --- 슬래시 커맨드 핸들러 (레지스트리 self._commands 에서 디스패치) ---

    async def _cmd_help(self, arg: str) -> None:
        seen, lines = set(), []
        for name, (summary, fn) in self._commands.items():
            if fn in seen:               # /exit·/quit 처럼 같은 핸들러는 한 번만
                continue
            seen.add(fn)
            lines.append(f"{name} — {summary}")
        self.push_screen(InfoScreen("사용 가능한 명령  (ESC 닫기)", "\n".join(lines)))

    async def _cmd_clear(self, arg: str) -> None:
        # The session before stays open, and the panel leads back to it.
        run = await self._mount_run(Session(self._ws.root))
        await self._activate(run)
        self.notify(f"새 스레드 시작 · 세션 {run.session.id}", timeout=4)

    async def _cmd_resume(self, arg: str) -> None:
        # 인자가 있으면 바로, 없으면 목록 modal 에서 고른다. 선택 결과는 콜백으로 받아 그 세션으로 전환한다.
        if arg:
            await self._switch_to(arg)
            return
        sessions = [s for s in self._panel_rows() if s["id"] != self._active_id]
        if not sessions:
            self.notify("열 수 있는 다른 세션이 없습니다.", timeout=4)
            return

        def picked(session_id) -> None:
            if session_id:
                self.call_later(self._switch_to, session_id)

        self.push_screen(SessionPicker(sessions), picked)

    @staticmethod
    def _question(text: str) -> Static:
        """What the user has said, in a box of its own color. In the color of the text alone it was lost between long answers."""
        return Static(text, classes="user-turn", markup=False)

    async def _leave_out(self, run: SessionRun, more: int = 0) -> None:
        """The oldest requests go from the screen once there are many. The session keeps them. more: requests that were not even drawn."""
        asked = [w for w in run.conv.children if w.has_class("user-turn")]
        if len(asked) > _ON_SCREEN * 3 // 2:
            more += len(asked) - _ON_SCREEN
            await run.conv.remove_children(list(run.conv.children)[:list(run.conv.children).index(asked[-_ON_SCREEN])])
        if more:
            run.left_out += more
            await run.conv.remove_children(".left-out")
            await run.conv.mount(Static(f"(앞의 요청 {run.left_out}개는 화면에서 뺐습니다. 세션에는 그대로 있습니다: {run.session.path})", classes="turn-footer left-out", markup=False), before=0)

    async def _replay_history(self, run: SessionRun, history: list) -> None:
        """저장된 user/assistant 이력을 그 세션의 대화 영역에 다시 그린다 — 이어서 대화할 맥락을 화면에도 보여준다."""
        more = max(0, len(history) // 2 - _ON_SCREEN)
        for m in history[2 * more:]:
            content = tame(m.get("content") or "")
            if m.get("role") == "user":
                await run.conv.mount(self._question(content))
            else:
                await run.conv.mount(Markdown(content, classes="answer"))
        await self._leave_out(run, more)
        run.conv.anchor()

    async def _cmd_rename(self, arg: str) -> None:
        s = self.runner.session
        if not arg:
            self.notify(f"현재 세션 이름: {s.title or '(없음)'} — /rename <이름> 으로 바꿉니다.", timeout=5)
            return
        s.title = " ".join(arg.split())[:60]
        s.title_manual = True   # 수동 제목은 압축 갱신이 덮지 않는다
        if s.history:
            s.save()
        self.refresh_panel()
        self.notify(f"세션 이름: {s.title}", timeout=3)

    async def _cmd_memory(self, arg: str) -> None:
        self.push_screen(InfoScreen("메모리  (ESC 닫기)", self._memory.read() or "(비어 있음)"))

    async def _cmd_remember(self, arg: str) -> None:
        scope, note = parse_remember(arg)
        try:
            saved = self._memory.remember(note, scope)
        except ValueError as e:
            self.notify(self._memory.refused(e), severity="warning", timeout=12)
            return
        self.notify(f"기억함({'사용자' if scope == 'user' else '이 프로젝트'})." if saved else "이미 기억하고 있습니다.", timeout=3)

    @on(MemorySaved)
    def _on_memory_saved(self, msg: MemorySaved) -> None:
        self.notify(msg.note, title="기억함 (/memory 로 보기)", timeout=5)

    def _review_when_quiet(self, run: SessionRun) -> None:
        """Looks once through the session for what later ones should know, when nothing has happened for a while after a turn."""
        if run.review_timer:
            run.review_timer.stop()

        def start() -> None:
            if self._close_requested or run.session.id not in self._runs or self._at_work or len(run.session.turns) <= run.session.reviewed:
                return
            self.run_worker(run.runner.review, thread=True, exclusive=True, group=f"review-{run.session.id}")

        run.review_timer = self.set_timer(2.0 if any(says_a_rule(t["task"]) for t in run.session.turns[run.session.reviewed:]) else _REVIEW_AFTER_S, start)

    async def _cmd_theme(self, arg: str) -> None:
        # 내장 테마 + koda-dark 중 선택 (opencode/codex /theme 관례).
        if not arg:
            self.notify(f"현재: {self.theme}\n사용 가능: {', '.join(sorted(self.available_themes))}",
                        title="테마", timeout=8)
            return
        if arg not in self.available_themes:
            self.notify(f"알 수 없는 테마: {arg} — /theme 로 목록 확인", severity="warning", timeout=4)
            return
        self.theme = arg
        self.notify(f"테마: {arg}", timeout=3)

    async def _cmd_thinking(self, arg: str) -> None:
        # 세션 내(프로세스) 설정. 이미 그려진 사고 줄도 같이 숨기거나 되살린다.
        if arg not in ("", "show", "hide"):
            self.notify("사용법: /thinking [show|hide]", severity="warning", timeout=4)
            return
        self._thinking_visible = (arg == "show") if arg else not self._thinking_visible
        for step in self.query(ReasoningStep):
            step.display = self._thinking_visible
        self.notify(f"사고 표시: {'켬' if self._thinking_visible else '끔'}", timeout=3)

    async def _cmd_exit(self, arg: str) -> None:
        self.action_graceful_quit()

    async def _cmd_undo(self, arg: str) -> None:
        if self._at_work:
            self.notify("답변 중인 세션이 있습니다. 끝난 뒤에 되돌리세요.", severity="warning", timeout=4)
            return
        undo = Undo(self._active.session)
        if undo.turn is None:
            self.notify("되돌릴 수정이 없습니다.", timeout=4)
            return
        if arg == "skip":
            try:
                undo.skip()
                self.notify("그 턴은 그대로 둡니다. 다시 /undo 하면 그 앞 턴을 되돌립니다.", timeout=5)
            except (OSError, SessionBusy) as e:
                self.notify(str(e), severity="warning", timeout=6)
            return
        try:
            todo, skipped = await asyncio.to_thread(undo.plan)
        except OSError as e:
            todo, skipped = [], [str(e)]
        if not todo:
            self.notify(f"되돌릴 수 없는 턴입니다: {', '.join(skipped[:10])}\n이 턴을 건너뛰려면 /undo skip", severity="warning", timeout=10)
            return
        lines = [f"요청: {' '.join(undo.turn['task'].split())[:80]}", "", *(f"{path} ({UNDO_MARKS[mark]})" for mark, path in todo[:20])]
        if len(todo) > 20:
            lines.append(f"외 {len(todo) - 20}개")
        if skipped:
            lines.append(f"그대로 두는 파일 (이 턴이 바꾼 것이 아니거나, 그 뒤에 또 바뀌었거나, 기록이 없음): {', '.join(skipped[:10])}" + (f" 외 {len(skipped) - 10}개" if len(skipped) > 10 else ""))

        run = self._active

        def done(ok) -> None:
            if not ok:
                return
            run.busy = True     # a request sent meanwhile waits, or it would read files that are about to change
            self._activity_on(run, "수정 되돌리는 중")
            self.run_worker(partial(run.runner.undo, undo), thread=True, group=f"turn-{run.session.id}")

        self.push_screen(ConfirmScreen("수정 되돌리기", "\n".join(lines), yes="되돌리기"), done)

    @on(UndoDone)
    async def _on_undo_done(self, msg: UndoDone) -> None:
        run = self._run_of(msg)
        self._end_turn(run)
        self.notify(msg.note, severity="information" if msg.ok else "error", timeout=5)
        await self._start_queued(run)

    async def _cmd_compact(self, arg: str) -> None:
        # The agent writes a memo first, so this can take as long as a reply. _on_submit has checked that nothing runs.
        run = self._active
        run.busy = True
        self._refresh_statusline()
        self._activity_on(run, "문맥 압축")
        self.run_worker(run.runner.compact_now, thread=True, exclusive=True, group=f"turn-{run.session.id}")

    async def _start_turn(self, run: SessionRun, task: str) -> None:
        for other in self._runs.values():
            other.runner.cancel_review()        # 로컬 서버는 한 번에 한 요청을 가장 빨리 처리한다
        run.busy = True
        run.failed = False
        run.draft = run.prose_text = ""
        run.reply_md, run.reply_at, run.reply_draft_at = None, 0, 0
        run.answer_from = run.answer_draft_at = 0
        run.called = run.listed = False
        run.prose_stream = None
        run.prose_md = None       # 이전 턴의 단락이 기준점으로 남으면 새 턴의 사고가 지난 턴에 끼어든다
        run.cur_group = run.prose_group = run.cur_explore = None
        run.agents, run.todos = {}, []
        if run.work is not None and run.work.is_attached and not run.work.touched:
            run.work.show_way(False)        # the way to an answer that has been read makes room for the next one
        run.work = None
        run.turn_widgets = []
        # 질의 Static 은 turn_widgets 에 안 넣는다 — retry 시 산문/툴만 폐기하고 질의는 보존.
        # 산문 세그먼트는 lazy mount(툴 직전 빈 세그먼트 방지).
        await self._leave_out(run)
        await run.conv.mount(self._question(tame(task)))
        run.conv.anchor()
        self._refresh_statusline()
        self._activity_on(run, _WORKING)
        if self._settings is not None and self._settings.primary == "local" and self._model_name == self._settings.openai_model:
            self._look_at_model()       # the last turn had to go to the cloud, and the server may be back
        # 세션별 group — 다른 세션의 턴을 취소하지 않고 나란히 돈다.
        self.run_worker(partial(run.runner.run_turn, task), thread=True,
                        exclusive=True, group=f"turn-{run.session.id}")
        self.refresh_panel()

    def _fold(self, run: SessionRun) -> None:
        """What is left open when a turn ends. A call whose end never came was stopped with it."""
        for run_id, step in run.tool_steps.items():
            self._finish_step(step, run_id, "(중단됨)", ok=False)
        run.tool_steps = {}
        for w in run.turn_widgets:
            if isinstance(w, ProcessGroup):
                w.summarize()

    def _end_turn(self, run: SessionRun | None = None) -> None:
        run = run or self._active
        run.busy, run.todos = False, []
        # 산문 세그먼트 스트림은 _on_turn_done/_on_turn_failed 가 _close_prose 로 이미 닫았다(여긴 방어).
        run.prose_stream = None
        # 턴 종료 시 미완 스텝 정리. worker 가 툴 도중 죽으면(ToolEnd 미도착) 진행 상태가 영구히
        # 남는다. 성공 턴은 이미 비어 no-op.
        self._fold(run)
        run.approval = None
        if not self.is_running:     # closing takes the widgets away one after the other
            return
        self._refresh_statusline()
        if run is self._active:
            if isinstance(self.screen, ApprovalModal):
                # approver timeout(=deny) 으로 응답 없이 턴이 끝난 고아 modal 정리 — 늦은 resolve 는
                # 이미 반환된 worker 에 no-op.
                self.screen.dismiss(False)
            self.query_one("#prompt", PromptArea).focus()
        self._sync_activity()
        self.refresh_panel()   # 턴 끝의 제목·마지막 답변 시각·상태를 패널에 반영
        if self._mcp_left:
            self._mcp_work(self._close_left)
        if self._settings is not None and asks_local_server(self._settings):
            self._look_at_model()

    # --- worker 메시지 핸들러 ---

    @on(TokenChunk)
    async def _on_token(self, msg: TokenChunk) -> None:
        run = self._run_of(msg)
        run.draft += msg.text
        self._goes_on(run)  # 본문 생성 시작 → reasoning 카운터 해제
        if run.prose_stream is None:
            await self._open_prose(run)   # lazy — 턴 시작·툴 직후 첫 토큰에 새 산문 세그먼트
        self._keep_up(run)
        run.prose_text += msg.text
        await run.prose_stream.write(msg.text)

    @on(ReplyStart)
    async def _on_reply_start(self, msg: ReplyStart) -> None:
        run = self._run_of(msg)
        if run.called or run.listed:        # a call that ran has closed the paragraph. One that was refused or cut has not
            await self._close_prose(run)
            if run.called:                  # words in front of a new list alone can be the report itself
                self._answer_starts(run)
            run.called = run.listed = False
        run.detail = ""             # a call that was declined or refused never began, and nothing else says that it is over
        run.reply_md, run.reply_at, run.reply_draft_at = run.prose_md, len(run.prose_text) if run.prose_md else 0, len(run.draft)
        if run.label != _AWAY:      # the next try at a server that is away begins like any reply. The first word from it ends the wait
            self._goes_on(run)

    async def _open_prose(self, run: SessionRun) -> None:
        """새 산문 세그먼트(Markdown)를 mount 하고 스트림을 연다. 첫 토큰에 lazy 호출."""
        md = Markdown("", classes="answer")
        self._keep_up(run)
        await run.conv.mount(md)
        run.turn_widgets.append(md)
        run.prose_md = md
        run.prose_text = ""
        if run.reply_md is None:
            run.reply_md, run.reply_at = md, 0
        run.prose_stream = Markdown.get_stream(md)
        # 본문이 시작되면 스텝 구간이 끊긴다. 이 단락 도중 도착하는 사고는 단락 앞 그룹(prose_group)에 들어간다.
        run.prose_group = run.cur_group
        self._group_ends(run)

    @staticmethod
    def _group_ends(run: SessionRun) -> None:
        """What was done so far folds into one line, and the next step begins a group of its own. Not while something in it still runs: then it folds when the turn ends."""
        if run.cur_group is not None and not run.tool_steps:
            run.cur_group.summarize()
        run.cur_group = run.cur_explore = None

    async def _close_prose(self, run: SessionRun) -> None:
        """현재 산문 세그먼트 스트림을 닫는다(툴 블록 진입·턴 종료·retry 시)."""
        if run.prose_stream is None:
            return
        try:
            await run.prose_stream.stop()
        except asyncio.CancelledError:
            pass  # 스트림 태스크가 기동 전에 취소된 극단 케이스 방어 — 핸들러 전파 시 앱이 죽는다
        run.prose_stream = None
        run.prose_md = run.prose_group = None   # 닫힌 단락은 기준점이 아니다. 다음 사고는 그 뒤의 새 그룹에 온다

    @on(PhaseEvent)
    async def _on_phase(self, msg: PhaseEvent) -> None:
        run = self._run_of(msg)
        phase = msg.phase
        if phase.startswith("think:"):
            n = phase[6:]
            self._goes_on(run)
            run.think_tok = int(n) if n.isdigit() else 0  # 활동바 전용
            return
        if phase.startswith("heartbeat:"):
            return  # 활동바 경과 초가 대체 — 로그·표시 불필요
        if phase.startswith("retry:"):
            await self._drop_prose(run, whole=not (server_lost(phase[6:]) or phase[6:] == "endless"))
            before, run.label = run.label, _AWAY if server_lost(phase[6:]) else "이어서 진행"
            if (before, run.label) != (_AWAY, _AWAY):       # the bar goes on saying it
                self.notify(retry_text(phase[6:]), severity="information" if phase == "retry:job" else "warning", timeout=4)
            return
        if phase.startswith("model:"):
            self.notify(phase[6:], severity="warning", timeout=8)
            self._look_at_model()       # the agent works with another model than was known
            return
        if phase == "edit":
            await self._close_prose(run)        # what comes now is another answer
            self._answer_starts(run)
            self.notify("검증에서 걸린 것이 있어 이어서 고칩니다.", timeout=4)
            return
        if phase in _PHASE_TUI:
            label, _theme = _PHASE_TUI[phase]
            run.label = label
            run.detail = ""
            return
        if phase.startswith("tool:"):
            name = phase[5:]
            self._goes_on(run)
            run.detail = tool_title(name, {})       # it is still being written. What it is for stands at its end
            run.called, run.listed = run.called or name != todo.NAME, True
            return
        if phase.startswith(("agent:", "todo:")):       # its line in the conversation says it, or the list
            if phase.endswith(" · 시작") and (step := next((s for s in run.agents.values() if s.waits and f" · {s.given[:60]} · " in phase), None)):
                step.start()
            return
        if phase.startswith("mcp:"):
            self.notify(phase[4:], timeout=3)
            return
        if phase.startswith("memory:"):
            self.notify(phase[7:], title="기억함 (/memory 로 보기)", timeout=5)
            return
        if phase.startswith("context:"):
            if phase.endswith("중"):
                run.label = phase[8:]
            else:                       # it has happened, and the next step already says something else in the bar
                self.notify(phase[8:], timeout=8)
            return
        # 자유 형식 (문맥 압축 중…, 메모리 갱신 중… 등)
        run.label = phase

    async def _drop_prose(self, run: SessionRun, whole: bool) -> None:
        """The text that does not count goes away, and nothing else: of an attempt that failed the reply alone, of an answer koda sends back (whole) every reply it took. The steps stay, because the tools did run."""
        group, run.called, run.listed = run.prose_group, False, False
        await self._close_prose(run)
        md, run.reply_md = run.reply_md, None
        if whole:
            for w in [w for w in run.turn_widgets[run.answer_from:] if isinstance(w, Markdown)]:
                run.turn_widgets.remove(w)
                await w.remove()
            run.draft = run.draft[:run.answer_draft_at]
            return
        run.draft = run.draft[:run.reply_draft_at]
        if md is None or md not in run.turn_widgets:
            return
        if run.reply_at:        # the next try goes on in the middle of this sentence
            run.prose_text = run.prose_text[:run.reply_at]
            run.prose_md, run.prose_group = md, group
            await md.update("")
            run.prose_stream = Markdown.get_stream(md)          # by the way it came: what update() has set, the next piece would take for a single line
            await run.prose_stream.write(run.prose_text)
        else:
            run.turn_widgets.remove(md)
            await md.remove()

    @on(TurnDone)
    async def _on_turn_done(self, msg: TurnDone) -> None:
        run = self._run_of(msg)
        result = msg.result
        final = (result.get("final") or "").strip()
        await self._close_prose(run)
        self._fold(run)
        await self._sum_up(run, f"{result.get('written') or ''}\n{final}")
        await self._correct(run, result.get("corrected") or {})
        # 스트림 전면 유실일 때만 정본을 산문 세그먼트로 폴백 mount — 스트림된 세그먼트가 있으면
        # 통째 교체 시 멀티툴 턴의 중간 산문이 소실되므로 그대로 둔다.
        if final and (result.get("taken_back") or not run.draft.strip()):
            md = Markdown(final, classes="answer")
            await run.conv.mount(md)
            run.turn_widgets.append(md)
            run.conv.anchor()

        verdict = result.get("verdict")
        elapsed = int(time.monotonic() - run.turn_t0)
        # 경로(route)와 trace 주소는 진단용이라 답변 아래에 남기지 않는다. 필요하면 /status 와 langfuse 에서 본다.
        mark, color, judged = _VERDICTS.get(verdict or "", _VERDICTS["fail"])
        footer = Text()         # quiet, so that the next question is what the eye finds, unless something is wrong
        footer.append(mark, style=self._theme_color(color))
        footer.append(f" 완료 · {elapsed}초", style="dim")
        if judged:
            footer.append(" · ", style="dim")
            footer.append(judged, style=f"{'' if verdict == 'pass' else 'bold '}{self._theme_color(color)}")
        if result.get("verify_detail"):   # 검증 상세는 우측 패널 대신 턴 footer 인라인 (패널 폐지)
            footer.append(f"\n판정: {result['verify_detail']}", style="dim")
        if result.get("old_tests"):
            footer.append(f"\n{tests_text(result)}", style=self._theme_color("warning"))
        if result.get("empty_final"):
            reason = result.get("empty_reason") or "unknown"
            hint = "출력 예산 소진(재시도 권장)" if reason == "length_truncation" else "재시도 권장"
            kept = "실행한 도구는 히스토리에 남김" if result.get("tool_calls") else "히스토리에 저장하지 않음"
            footer.append(f"\n빈 응답 — {hint} (사유: {reason}) · {kept}", style=self._theme_color("warning"))
            self.notify(f"빈 응답: {reason} · {hint} · {kept}", severity="error", timeout=6)
        if not run.turn_widgets:   # 산문·툴 세그먼트가 하나도 없는 빈 턴 — 시각적 공백 방지
            await run.conv.mount(Static("(응답 없음)", classes="turn-footer", markup=False))
        await run.conv.mount(Static(footer, classes="turn-footer"))
        run.conv.anchor()
        if run is not self._active:
            self.notify(f"'{run.session.title or run.session.id}' 세션 답변 완료", timeout=4)
        self._end_turn(run)
        await self._start_queued(run)
        if not run.busy:
            self._review_when_quiet(run)

    async def _correct(self, run: SessionRun, changed: dict[str, str]) -> None:
        """koda puts stray words of another language right after the answer was streamed. The screen says then what the session keeps."""
        for md in run.turn_widgets if changed else ():
            if isinstance(md, Markdown) and any(line in changed for line in md.source.split("\n")):
                await md.update("\n".join(changed.get(line, line) for line in md.source.split("\n")))

    @on(TurnCancelled)
    async def _on_turn_cancelled(self, msg: TurnCancelled) -> None:
        run = self._run_of(msg)
        await self._close_prose(run)
        self._fold(run)
        kept = f"그때까지 한 일: {msg.did} (/undo 로 파일 수정을 되돌릴 수 있음)" if msg.did else "실행된 것은 없음"
        await run.conv.mount(Static(Text(f"⏹ 중단됨 · {kept}", style=f"bold {self._theme_color('warning')}"), classes="turn-footer"))
        run.conv.anchor()
        self._end_turn(run)
        self._give_back(run, msg.unanswered)

    @on(TurnFailed)
    async def _on_turn_failed(self, msg: TurnFailed) -> None:
        run = self._run_of(msg)
        run.failed = True   # 패널에 ✕ 로 남는다. 다음 턴을 시작하면 지워진다
        await self._close_prose(run)
        self._fold(run)
        err_color = f"bold {self._theme_color('error')}"
        did = f"\n그때까지 한 일: {msg.did}" if msg.did else ""
        await run.conv.mount(Static(Text(f"턴 실패: {msg.error}{did}", style=err_color), classes="turn-footer"))
        run.conv.anchor()
        self.notify(f"턴 실패: {msg.error}", severity="error", timeout=8)
        self._end_turn(run)
        self._give_back(run, msg.unanswered)

    @on(CompactDone)
    async def _on_compact_done(self, msg: CompactDone) -> None:
        # /compact worker 완료 — busy 해제·입력 재활성(턴과 동일 경로) 후 결과 안내
        run = self._run_of(msg)
        self._end_turn(run)
        self.notify(msg.note, title="문맥 압축", timeout=5)
        await self._start_queued(run)

    @on(Delivered)
    async def _on_delivered(self, msg: Delivered) -> None:
        """작업 중에 보낸 말이 에이전트에게 닿은 자리에 그 말을 보인다."""
        run = self._run_of(msg)
        await self._close_prose(run)
        run.cur_group = run.cur_explore = None
        self._keep_up(run)
        for text in msg.texts:
            await run.conv.mount(self._question(text))
        self._answer_starts(run)

    @staticmethod
    def _keep_up(run: SessionRun) -> None:
        """Whoever stands at the end goes on following. A key that asks for more than there is lets the view go, and only a change of place takes it back."""
        conv = run.conv
        if conv.is_vertical_scroll_end and conv.scroll_target_y >= conv.max_scroll_y and (not conv.is_anchored or getattr(conv, "_anchor_released", True)):       # not on its way up. Each anchor() scrolls, and an answer comes in hundreds of pieces
            conv.anchor()

    # --- 과정 가시화 (ToolActivityHandler 콜백 → 그룹 안의 스텝 줄) ---

    async def _group(self, run: SessionRun) -> ProcessGroup:
        """현재 스텝 구간의 그룹. 없으면 산문을 닫고 대화 끝에 새로 만든다."""
        if run.cur_group is not None and run.cur_group.full and not run.tool_steps:       # the older steps of a long turn fold while it goes on, when none of them is still running
            run.cur_group.summarize()
            run.cur_group = run.cur_explore = None
        if run.cur_group is None or not run.cur_group.is_attached:
            await self._close_prose(run)
            run.cur_group = await self._mount_group(run)
        return run.cur_group

    async def _mount_group(self, run: SessionRun, before=None) -> ProcessGroup:
        group = ProcessGroup()
        self._keep_up(run)
        await run.conv.mount(group, before=before)
        run.turn_widgets.append(group)   # retry 폐기 대상(스텝은 그룹과 함께 제거된다)
        return group

    @on(TodoList)
    def _on_todos(self, msg: TodoList) -> None:
        self._run_of(msg).todos = msg.todos
        self._show_todos()

    def _show_todos(self) -> None:
        """While the agent works. Afterwards the answer says what became of it."""
        todos, box = self._active.todos if self._active.busy else [], self.query_one("#todo", Static)
        box.display = bool(todos)
        if todos:
            box.update(todo_text(todos))

    async def _sum_up(self, run: SessionRun, answer: str) -> None:
        """One line in front of a turn that took several steps, see WorkLine. Whatever is a part of the answer stays, wherever it stands: what was answered before the user added something, or an answer that koda has fallen back on."""
        flat = lambda text: " ".join(text.split())
        whole = flat(answer)
        way = [w for w in run.turn_widgets[:run.answer_from] if not isinstance(w, DiffBlock) and w.is_attached and not (isinstance(w, Markdown) and flat(w.source.strip().rsplit("\n\n", 1)[-1]) in whole)]          # its end is what counts: a remark can stand in front of it in the same piece
        steps = [s for w in way for s in (w.steps() if isinstance(w, ProcessGroup) else [w] if isinstance(w, AgentStep) else [])]
        if len(way) < 2 or not steps:
            return
        run.work = WorkLine(f"{elapsed_text(int(time.monotonic() - run.turn_t0))} 작업함 · {in_short(tally(steps))}", way)
        await run.conv.mount(run.work, before=run.turn_widgets[0])

    @on(ToolStart)
    async def _on_tool_start(self, msg: ToolStart) -> None:
        # 툴 진입 → 현재 산문 세그먼트를 닫아 다음 토큰이 새 세그먼트를 열게 한다(시간순 인터리브).
        run = self._run_of(msg)
        self._goes_on(run)
        self._keep_up(run)
        run.detail = msg.title
        if msg.agent:
            if (agent := run.agents.get(msg.agent)) is not None and agent.is_attached:
                run.tool_steps[msg.run_id] = await agent.begin(msg.run_id, msg.name, msg.title, msg.target, msg.command)
            return
        if msg.starts:
            await self._agent_starts(run, msg)
            return
        group = await self._group(run)
        self._answer_starts(run)
        # mount(await) 전에 매핑에 넣는다. 그 사이 턴이 끝나면 _end_turn 의 미완 스텝 정리가 이 스텝을 놓친다.
        if msg.target is None:
            run.cur_explore = None      # 편집·실행 도구는 탐색 병합을 끊는다
            step = StepLine(msg.title, msg.name, command=msg.command)
            run.tool_steps[msg.run_id] = step
            await group.add(step)
        else:
            fresh = run.cur_explore is None or not run.cur_explore.is_attached or run.cur_explore.full
            if fresh:
                run.cur_explore = ExploreStep()
            run.cur_explore.add(msg.run_id, *msg.target, msg.command)
            run.tool_steps[msg.run_id] = run.cur_explore
            if fresh:
                await group.add(run.cur_explore)

    async def _agent_starts(self, run: SessionRun, msg: ToolStart) -> None:
        """A sub-agent has a line of its own in the conversation, which stays when the steps around it fold."""
        await self._close_prose(run)
        self._group_ends(run)
        step = run.tool_steps[msg.run_id] = run.agents[msg.starts] = AgentStep("탐색 에이전트", msg.title) if msg.name == "explore" else AgentStep("하위 에이전트", msg.title, waits=True)
        await run.conv.mount(step)
        run.turn_widgets.append(step)
        self._answer_starts(run)

    @on(ReasoningEnd)
    async def _on_reasoning_end(self, msg: ReasoningEnd) -> None:
        # 사고는 그 호출의 본문보다 먼저 일어났으므로, 산문 세그먼트가 흐르는 중이면 그 앞 그룹에 넣는다.
        run = self._run_of(msg)
        run.cur_explore = None      # 새 LLM 라운드. 다음 탐색이 이전 라운드의 줄에 섞이면 순서가 뒤틀린다
        if not self._thinking_visible:
            return
        if run.prose_md is not None and run.prose_md.is_attached:
            if run.prose_group is None or not run.prose_group.is_attached:
                run.prose_group = await self._mount_group(run, before=run.prose_md)
            group = run.prose_group
        else:
            group = await self._group(run)
        self._keep_up(run)
        await group.add(ReasoningStep(msg.text))
        if group is not run.cur_group:      # it stands in front of words that are being written, and no step joins it any more
            group.summarize()

    @on(ToolEnd)
    async def _on_tool_end(self, msg: ToolEnd) -> None:
        run = self._run_of(msg)
        step = run.tool_steps.pop(msg.run_id, None)
        if not run.tool_steps:
            run.detail = ""
        if step is None:
            return
        self._finish_step(step, msg.run_id, msg.output, msg.ok)
        if msg.agent:           # its edits stand behind its line, and the answer says what came of them
            return
        if not msg.ok:
            run.cur_explore = None      # 실패가 섞이면 다음 탐색은 새 줄
            if [t for s in self._mcp for t in s.active_tools] != self._mcp_tools:       # the call has found out that a server has ended
                self._apply_mcp()
            return
        if msg.name in DIFF_TOOLS:
            summary, _, body = msg.output.partition("\n")
            if body.startswith("@@"):
                await self._mount_diff(run, summary, body)

    @staticmethod
    def _answer_starts(run: SessionRun) -> None:
        """Whatever is said from here on belongs to the next answer: a call or words of the user stand in front of it."""
        run.answer_from, run.answer_draft_at = len(run.turn_widgets), len(run.draft)

    async def _mount_diff(self, run: SessionRun, title: str, diff: str) -> None:
        """편집 diff 를 과정 그룹 밖 대화에 붙인다. 결과이므로 턴이 끝나 그룹이 접혀도 그대로 보여야 한다."""
        block = DiffBlock(title, diff)
        self._keep_up(run)
        await run.conv.mount(block)
        run.turn_widgets.append(block)
        self._group_ends(run)   # 이후 스텝은 diff 아래 새 그룹으로 (시간순 유지)

    @staticmethod
    def _finish_step(step, run_id: str, output: str, ok: bool) -> None:
        if isinstance(step, ExploreStep):
            step.finish_one(run_id, output, ok)
        else:
            step.finish(output, ok)

    @on(ApprovalRequest)
    def _on_approval(self, msg: ApprovalRequest) -> None:
        run = self._run_of(msg)
        run.approval = msg
        if run is self._active:
            self._show_approval(run)
        else:
            # 배경 세션의 승인은 그 세션을 열 때 묻는다 — 보고 있던 대화 위로 모달이 튀어나오지 않게 한다. The status line says so until then.
            self._refresh_statusline()
            self.notify(f"'{run.session.title or run.session.id}' 세션이 '{msg.tool}' 승인을 기다립니다.",
                        severity="warning", timeout=8)

    def _show_approval(self, run: SessionRun) -> None:
        msg = run.approval
        if msg is None or (isinstance(self.screen, ApprovalModal) and self.screen.request is msg):
            return
        if run is not self._active:         # the user moved on while the question waited for a pause in typing
            self.notify(f"'{run.session.title or run.session.id}' 세션이 '{msg.tool}' 승인을 기다립니다.", severity="warning", timeout=8)
            return
        wait = self.last_key_at + _TYPING_PAUSE_S - time.monotonic()
        if wait > 0:
            self.set_timer(wait, partial(self._show_approval, run))
            return

        def resolve(answer) -> None:
            if run.approval is msg:
                run.approval = None
            if answer is not None:      # None: the turn was stopped. That is no refusal, and the turn's own end frees the question
                msg.resolve(answer)

        # modal 닫힘(ESC)·거부·승인 결과가 resolve 로 worker 의 threading.Event 를 깨운다
        self.push_screen(ApprovalModal(msg.tool, msg.args, msg.offers, msg), resolve)

    # --- 텍스트 선택 → 복사 ---

    def on_mouse_up(self, event) -> None:
        # 선택 구간은 mouse move 로 갱신되고 up 에서 확정된다. 렌더 뒤에 읽어야 마지막 구간까지 들어온다.
        self.call_after_refresh(self._copy_selection)

    def _copy_selection(self) -> bool:
        """화면 선택 텍스트가 있으면 클립보드로 보내고 True. 없으면 False (호출자가 원래 동작을 이어간다)."""
        text = self.screen.get_selected_text()
        if not text:
            return False
        self.copy_to_clipboard(text)
        self.notify(f"복사됨 · {len(text)}자", timeout=2)
        return True

    # --- 종료 ---

    def action_graceful_quit(self) -> None:
        busy = [r.session.id for r in self._runs.values() if r.busy]
        if busy:
            self.notify(f"턴 실행 중입니다. 끝난 뒤에 종료할 수 있습니다 ({', '.join(busy)})", severity="warning")
            return
        self._leave()

    def action_ctrl_c(self) -> None:
        # A selection is copied. Otherwise the first press stops the answer on the screen, or says how to leave when there is none, and a second one within two seconds leaves.
        if self._copy_selection():
            self.screen.clear_selection()
            return
        now = time.monotonic()
        again = now - self._ctrl_c_at < _CTRL_C_WINDOW_S
        self._ctrl_c_at = now
        if again:
            self._leave()
            return
        if self._stop(self._active):
            self.notify("답변을 중단합니다. 바로 한 번 더 누르면 koda 를 종료합니다.", timeout=3)
        else:
            self.notify("한 번 더 Ctrl+C 를 누르면 종료합니다 (Ctrl+Q 는 바로 저장 후 종료).", timeout=2)

    def action_esc(self) -> None:
        # Other tools of this kind stop an answer with Esc, so people press it here as well. It takes two, because the first can be meant for a window that has just closed.
        run, now = self._active, time.monotonic()
        if not run.busy or run.label == _STOPPING:
            return
        again, self._esc_at = now - self._esc_at < _CTRL_C_WINDOW_S, now
        if again and self._stop(run):
            self.notify("답변을 중단합니다.", timeout=3)
        else:
            self.notify("한 번 더 Esc 를 누르면 답변을 중단합니다.", timeout=2)

    def _stop(self, run: SessionRun) -> bool:
        """Stops the answer that is being written. False when there is none."""
        if not run.busy:
            return False
        self._put_back(run, *run.runner.take())     # now, because the turn may have its answer already and would start what waits
        if not run.runner.cancel_turn():
            return False
        if isinstance(self.screen, ApprovalModal):
            self.set_timer(2.0, partial(self.screen.request.resolve, False))      # should the turn not notice that it was stopped
            self.screen.dismiss(None)
        run.label = _STOPPING
        return True

    def _leave(self) -> None:
        """Closes koda. on_unmount stops what is still running, and a turn that is stopped writes itself down."""
        self._close_requested = True
        for run in self._runs.values():
            run.runner.save_again()
        self.exit(any(r.session.turns for r in self._runs.values()))


def run_tui(args) -> int:
    """`koda tui` 진입점. 세션/메모리/MCP 준비는 chat(_cmd_chat)과 동일 흐름."""
    ws = Workspace(args.workspace)
    memory = Memory(ws.root)

    left = "" if args.resume or args.go_on else Session.unfinished(ws.root)
    if (session := open_session(ws, args.resume, args.go_on)) is None:
        return 2

    # MCP 는 화면이 뜬 뒤 백그라운드로 세션당 1회 붙는다(로그는 stderr 가 아니라 /mcp 화면·상태줄).
    dirs = None if args.no_mcp else mcp_dirs(ws.root, args.mcps_dir)

    # 설정은 앱이 들고 다닌다(/model 이 교체). statusline 모델명은 PRIMARY 가 아니라 실제로 선택된 provider 기준.
    settings, model_name, notice, window, effort = None, "", "", 0, ""
    try:
        from ..config import load_model_settings
        settings = load_model_settings()
        provider, _ = select_provider(settings)
        if provider == "local":
            fitted, _, notice = match_local_server(settings)        # for the screen. The agent looks for itself, and what is configured has to outlive a /model
            model_name, window, effort = fitted.local_model, fitted.context_budget_tokens, fitted.reasoning_effort
        else:
            model_name = settings.openai_model
    except Exception:
        pass

    if left:
        notice = f"{notice}\n지난번에 답이 나오기 전에 꺼진 세션이 있습니다: \"{left}\". 왼쪽 목록(Ctrl+B)에서 열면 이어서 할 수 있습니다.".strip()
    notice = f"{notice}\n{Session.left_running(ws.root)}".strip()
    app = KodaTui(ws, session, memory, dirs, auto_yes=args.yolo, model_name=model_name, settings=settings, notice=notice, window=window, effort=effort)
    # Textual 은 stderr 에 화면을 그린다. fd 2 는 건드리지 않고, stdio MCP 서버의 로그만 파일로 간다(mcp._patch_stdio_errlog).
    log = child_log_path(ws.root)
    before = log.stat().st_size if log.is_file() else 0
    app.run()
    final = app.runner.session      # the one on the screen at the end, not the one koda started with
    if final.history:
        _err(f"세션을 저장하지 못했습니다: {final.id}" if app.runner.unsaved else f"세션 저장됨: {final.id}  (재개: koda --resume {final.id})")
    farewell()
    if log.is_file() and log.stat().st_size > before:
        _err(f"MCP 서버 로그: {log}")
    return 0
