from __future__ import annotations

import argparse
import asyncio
import os
import select
import signal
import sys
import threading
import time
import warnings
from contextlib import contextmanager, suppress
from pathlib import Path

# with_structured_output 의 Pydantic v2 직렬화 과정에서 나오는 경고는 무해하므로 억제한다.
warnings.filterwarnings("ignore", message="Pydantic serializer warnings")

from langchain_core.callbacks import BaseCallbackHandler

from . import __version__, proc, trust
from .agent import compact, review_session, run_task, says_a_rule
from .approvals import SessionApprover, preview
from . import claude
from .config import PROVIDER_PROFILES, clear_out, follow, load_model_settings, origin
from .llm import explain
from .memory import Memory, parse_remember, project_of
from .mcp import close_mcp, load_mcp_tools, mcp_dirs
from .notes import ASIDE
from .session import Session, SessionBusy
from .session_turn import UNDO_MARKS, SessionTurn, Undo
from .textfile import printable, tame, visible
from .workspace import Workspace

_PHASE = {"verify": "🔍 검증 중", "edit": "검증에서 걸린 것을 고치는 중"}
_UNVERIFIED = 3      # exit code of `koda run`: the work is done but koda could not confirm it
_SENT_BACK = {"도구 미사용": "도구를 쓰지 않고 답해 다시 요청함", "다른 언어": "한국어가 아닌 말로 답해 다시 요청함", "job": "뒤에서 돌린 명령의 결과까지 보고 다시 답함", "할 일 남음": "할 일 목록에 남은 것이 있어 이어서 함", "끝내지 않음": "하다 만 일을 이어서 하게 함", "승인을 말로 물음": "실행해도 되는지 말로 물어 직접 호출하게 함", "endless": "끝날 기미가 없는 답을 끊고 다시 요청함"}


def server_lost(reason: str) -> bool:
    """Whether koda tries again because it could not reach the model server. The reason is the name of an exception then, such as APIConnectionError."""
    return reason.isascii() and reason[:1].isupper()


def tests_text(result: dict) -> str:
    """What the user should look at even if the answer does not speak of it. Green tests prove little when they were changed along with the code."""
    return tame(f"기존 테스트에서 고치거나 지운 줄: {result['old_tests']}") if result.get("old_tests") else ""


def _broke(phase: str) -> bool:
    """Whether a "retry:" is for one attempt at a reply that failed. Any other objects to the answer, however many replies it took."""
    return server_lost(phase[6:]) or phase[6:] == "endless"


def retry_text(reason: str) -> str:
    if server_lost(reason):
        return f"모델 연결 오류({reason}), 그 호출만 다시 시도함"
    if reason in ("no_content", "length_truncation", "unknown", "empty"):
        return f"빈 응답({reason}), 이어서 다시 요청함"
    return _SENT_BACK.get(reason) or f"답을 받지 않고 다시 요청함({reason})"


def _use_rich_renderer() -> bool:
    """Rich 마크다운 렌더링 사용 여부. stdout 이 TTY 일 때만 활성화한다(출력 대상 기준이지 stdin 기준이 아니다)."""
    return sys.stdout.isatty()


def _format_phase(phase: str) -> str:
    """phase 이벤트 → 표시 문자열 (rich/plain 공용)."""
    if phase in _PHASE:
        return f"[{_PHASE[phase]}…]"
    if phase.startswith("tool:"):
        return f"· 도구 실행: {phase[5:]}"
    if phase.startswith("agent:"):
        return f"◆ {phase[6:]}"
    if phase.startswith("todo:"):
        return f"☐ 할 일 {phase[5:]}"
    if phase.startswith("retry:"):
        return f"· {retry_text(phase[6:])}"
    if phase.startswith("model:"):
        return f"· {phase[6:]}"
    if phase.startswith("mcp:"):
        return f"· {phase[4:]}"
    if phase.startswith("context:"):
        return f"· {phase[8:]}"
    if phase.startswith("memory:"):
        return f"+ 기억: {phase[7:]}"
    if phase.startswith("heartbeat:"):
        return f"· 진행 중… ({phase[10:]} 경과)"
    if phase.startswith("think:"):
        return f"· 🤔 생각 중… (~{phase[6:]} tok)"
    return f"· {phase}"


class _Tail:
    """What a window has room for of the text of a turn: its last rows, where something happens, and the status below. Rich alone would draw the first ones and stop there."""

    def __init__(self, markdown, text: str, replies: list[int], status):
        """replies: where in the text one begins. Each is a document of its own, so reading can start there."""
        self._markdown, self._text, self._replies, self._status = markdown, text, replies, status

    def __rich_console__(self, console, options):
        from rich.segment import Segment
        width, height = options.size
        since = next((at for at in reversed(self._replies) if len(self._text) - at > 2 * width * height), 0)       # a turn can be hours long, and all of it is not worth reading for every frame
        status = console.render_lines(self._status, options, pad=False) if self._status else []
        for line in [*console.render_lines(self._markdown(self._text[since:]), options, pad=False)[-max(1, height - 1 - len(status)):], *status]:
            yield from line
            yield Segment.line()


def _say(text: str) -> None:
    """On stdout, while somebody reads: Ctrl+C ends `tee` as well, and `head` leaves when it has enough. That is no failure of the turn, and what cannot be written would change koda's exit code."""
    with suppress(OSError, ValueError):         # no file behind it
        pipe = select.poll()
        pipe.register(sys.stdout, select.POLLOUT)
        if any(state & (select.POLLERR | select.POLLHUP) for _, state in pipe.poll(0)):
            return
    with suppress(BrokenPipeError):
        sys.stdout.write(tame(text))
        sys.stdout.flush()


class PlainRenderer:
    """The answer in a pipe or a file. What is written there cannot be taken back, so a reply waits until it is complete and koda has put its words right."""

    def __init__(self):
        self._pieces = [""]        # what the replies have said and is not written yet
        self._labels: list[str] = []        # of the calls the running reply asks for. They come behind its words
        self._written = ""         # what was written last

    def __enter__(self):
        proc.before_end.append(self.finalize)       # an answer that waits for its check is lost otherwise when a time limit or a closed terminal ends koda
        return self

    def __exit__(self, *args):
        proc.before_end.remove(self.finalize)
        self.finalize()         # a turn that breaks off keeps what it has written so far
        return False

    def _write(self, end: str) -> None:
        text, self._pieces, labels, self._labels = "".join(self._pieces), [""], self._labels, []
        if text.strip():
            self._written = text.strip()
            _say(text.rstrip("\n") + end)
        for label in labels:
            _err(label)

    def on_reply(self):
        """The model is asked for the next reply. One that was cut by the output limit goes on in it without a break."""
        if self._labels:        # none of its calls has run
            self._write("\n\n")
        self._pieces.append("")

    def on_call(self):
        """The reply is whole and its calls begin."""
        self._write("\n\n")

    def on_token(self, text: str):
        self._pieces[-1] += text

    def on_phase(self, phase: str):
        if phase == "edit" or phase.startswith("retry:"):       # an attempt that failed takes only itself back, an objection the whole answer
            self._pieces, self._labels = [*self._pieces[:-1], ""] if _broke(phase) else [""], []
        if phase.startswith("tool:"):
            self._labels.append("  " + _format_phase(phase))
            if said := self._pieces[-1].rstrip("\n"):       # what it may say behind the call stands apart
                self._pieces[-1] = said + "\n\n"
        elif not phase.startswith("think:"):      # the heartbeat is the sign of life here
            _err(("\n\n" if phase in _PHASE else "  ") + _format_phase(phase))

    def finalize(self, answer: str | None = None, written: str | None = None):
        """Writes what waits, or the answer in its place. Not when it stands there already: koda can fall back on one that was sent back. written: the answer as it was streamed, when koda has corrected words in it since."""
        if answer and answer.strip():
            said = (written or answer).strip()
            again = "".join(self._pieces).strip() == said
            self._pieces = [""] if self._written.endswith(said) and not again else [answer]
        self._write("\n")


class MarkdownStreamRenderer:
    """The answer on a terminal, a Markdown region that is drawn over again while it is written. finalize() leaves the text there, exactly once."""

    def __init__(self):
        from rich.console import Console
        from rich.live import Live
        from rich.markdown import Markdown
        from rich.text import Text
        self._Live, self._Markdown, self._Text = Live, Markdown, Text
        self._console = Console()
        self._buffer = ""
        self._replies = [0]        # where in the buffer the replies of the turn begin
        self._answer = 0           # and where what follows the last call
        self._over = self._was_over = False         # the text so far belongs to a reply that is complete, now and when the running one began
        self._status = ""
        self._phase_status = ""    # 마지막 phase 라벨 (think 표시 해제 시 복귀 지점)
        self._last_flush = 0.0     # 시간 기반 쓰로틀
        self._char_since_flush = 0  # 문자 수 기반 쓰로틀
        self._live = None           # the region, from the first thing to show until finalize()

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.finalize()         # a turn that breaks off keeps what it has written so far
        return False

    def on_reply(self):
        """The model is asked for the next reply. What it writes from here on is what a retry takes back."""
        self._replies.append(len(self._buffer))
        self._was_over = self._over

    def on_call(self):
        """See PlainRenderer. Here the words are on the screen already."""

    def on_token(self, text: str):
        if self._over and self._buffer:     # a heading would otherwise stand in the last line of the reply before. One that was cut and goes on is still the same text
            end = self._buffer[-2:]
            text = "\n\n"[len(end) - len(end.rstrip("\n")):] + text
        self._over = False
        self._buffer += (text := tame(text))
        if self._status != self._phase_status:
            self._status = self._phase_status  # 내용 생성 시작 → "생각 중" 표시 해제
        self._char_since_flush += len(text)
        elapsed = time.monotonic() - self._last_flush
        # 갱신 전략: 문단 경계 즉시 / 80자+50ms / 20자+100ms. 문단 경계는 버퍼 꼬리에서 찾아 청크
        # 2개에 걸쳐 쪼개져도 검출한다.
        if ("\n\n" in self._buffer[-(len(text) + 1):]
                or (self._char_since_flush >= 80 and elapsed >= 0.05)
                or (self._char_since_flush >= 20 and elapsed >= 0.1)):
            self._render()

    def on_phase(self, phase: str):
        if phase.startswith("retry:"):       # 빈 응답 재시도: 1차 시도의 부분 스트림을 폐기해 "앞부분이 두 번 나오는" 버퍼 오염을 막는다.
            broke = _broke(phase)
            self._buffer = self._buffer[:self._replies[-1] if broke else self._answer]
            self._answer, self._over = min(self._answer, len(self._buffer)), self._was_over if broke else True
        elif phase.startswith("tool:") or phase == "edit":
            self._over, self._answer = True, len(self._buffer)
        label = self._status = tame(_format_phase(phase))
        if not phase.startswith("think:"):      # that is for the status line alone: a label for each would fill the scrollback
            self._phase_status = label
            # Through the console that owns the region. A second one would lose track of the cursor.
            self._console.print(label, style="dim italic", markup=False)
        self._render()

    def finalize(self, answer: str | None = None, written: str | None = None):
        """Closes the region and prints its text for good, or the answer in its place. Also before a question, which a region as tall as the window would push off the screen. What is written later opens a new one. written: see PlainRenderer."""
        text, self._buffer, self._replies, self._answer = tame(answer) if answer and answer.strip() else self._buffer, "", [0], 0
        if self._live:
            self._live.update("")       # stop() draws the last frame once more in full length, and what scrolls off the window with it cannot be taken back
            self._live.stop()
            self._live = None
        if text.strip():
            self._console.print(self._Markdown(text))

    def _render(self):
        """Draws the end of the text so far. The status below it is a Text of its own, because Markdown does not read Rich's markup."""
        view = _Tail(self._Markdown, self._buffer, list(self._replies), self._Text(self._status, style="dim italic"))
        if self._live is None:      # transient: closing it takes the last frame off the screen
            self._live = self._Live(console=self._console, transient=True, auto_refresh=False)
            self._live.start()
        self._live.update(view)
        self._live.refresh()
        self._char_since_flush = 0
        self._last_flush = time.monotonic()


class _Replies(BaseCallbackHandler):
    """Tells the renderer where a reply of the agent begins. A call beside the conversation, such as a judge's, writes nothing on the screen."""

    def __init__(self, renderer: "PlainRenderer | MarkdownStreamRenderer"):
        self._renderer = renderer

    def on_chat_model_start(self, serialized, messages, *, tags=None, **kwargs) -> None:
        if ASIDE not in (tags or ()):
            self._renderer.on_reply()

    def on_tool_start(self, serialized, input_str, **kwargs) -> None:
        self._renderer.on_call()


_NO = ("", "n", "no")
_NO_ANSWER = "답이 아닙니다(한글 입력 상태면 영문으로 바꾸세요)."


def _agrees(question: str) -> bool:
    """A question of koda's own on the terminal."""
    sys.stderr.write(f"{question} (y/N): ")
    while True:
        sys.stderr.flush()
        line = sys.stdin.readline()
        if (answer := line.strip().lower()) in ("y", "yes") or answer in _NO or not line:
            return answer in ("y", "yes")
        sys.stderr.write(f"{_NO_ANSWER} (y/N): ")


class TerminalAsk:
    """Approval questions on the terminal: y once, a or s for the session, anything else is a no."""

    asking = False
    renderer: PlainRenderer | MarkdownStreamRenderer | None = None      # writes on the same terminal

    def __init__(self):
        self.typed: list[str] = []      # requests that were typed before a question came up. They wait for their turn

    def __call__(self, name, args, offers, stop):
        self.asking = True
        try:
            self.write_first()
            return self._question(name, args, offers, stop)
        finally:
            self.asking = False

    def write_first(self) -> None:
        """What the agent has said stands above the question about its call."""
        if self.renderer:
            self.renderer.on_call()
            self.renderer.finalize()

    def refuse(self, name, args) -> bool:
        """비대화형 입력에서 승인 질문은 불가 — stdin 을 읽으면 다음 작업 줄을 승인 답변으로 삼킨다. --yolo 없인 안전하게 거부한다."""
        self.write_first()
        _err(f"[승인 거부] 비대화형 모드에서 --yolo 없이 위험 도구 '{name}' 는 실행하지 않습니다.")
        return False

    def _question(self, name, args, offers, stop):
        scopes = dict(zip("as", offers))
        choices = ["y 이번 한 번", *(f"{key} 이번 세션 동안 {scope.label} 허용" for key, scope in scopes.items()), "Enter 거부"]
        self._forget_typed()
        sys.stderr.write(f"\n[승인 필요] {name}\n{preview(name, args)}\n  {' · '.join(choices)}: ")
        while True:
            sys.stderr.flush()
            answer = self._read(stop).strip().lower()
            if answer in ("y", "yes") or answer in scopes:
                return scopes.get(answer, True)
            if answer in _NO or not sys.stdin.isatty():
                return False
            sys.stderr.write(f"  {_NO_ANSWER} {' · '.join(choices)}: ")

    def _forget_typed(self) -> None:
        """What was typed before the question appeared does not answer it. A whole line was the next request, unless it looks like an answer to an earlier question."""
        try:
            import termios
        except ImportError:
            return
        try:
            while sys.stdin.isatty() and select.select([sys.stdin], [], [], 0)[0] and (line := sys.stdin.readline()):
                if line.strip().lower() not in ("", "y", "yes", "a", "s", "n", "no"):
                    self.typed.append(line)
            termios.tcflush(sys.stdin, termios.TCIFLUSH)
        except (termios.error, OSError, ValueError, TypeError):
            pass        # not a terminal: a script answers its questions in advance

    @staticmethod
    def _read(stop: threading.Event) -> str:
        """One line. Waits in short steps, so that a cancelled question does not swallow the next line the user types."""
        if sys.stdin.isatty():      # from a pipe Python reads ahead, and the next answer would wait in its buffer unseen
            while not select.select([sys.stdin], [], [], 0.2)[0]:
                if stop.is_set():
                    return ""
        return sys.stdin.readline()


def _auto_approver(name, args) -> bool:
    return True


_auto_approver.auto = True  # denygate confirm 등급이 자동 승인을 거부하는 근거 (HITL 필수)


@contextmanager
def _undisturbed():
    """Ctrl+C does nothing while a stopped turn is written down. A second press would otherwise lose the record."""
    try:
        old = signal.signal(signal.SIGINT, signal.SIG_IGN)
    except ValueError:      # not the main thread
        yield
        return
    try:
        yield
    finally:
        signal.signal(signal.SIGINT, old)


async def _run_with_heartbeat(coro, on_phase, approver=None, interval: float = 30.0):
    """장시간 무출력 생성 중에도 살아있음을 표시한다. on_phase("heartbeat:Ns") 로 통합 — rich 는 status line, plain 은 stderr. 승인 질문이 떠 있는 동안은 질문 아래에 찍지 않는다."""
    task = asyncio.ensure_future(coro)
    start = time.monotonic()
    while True:
        try:
            done, _ = await asyncio.wait({task}, timeout=interval)       # not wait_for: a turn can end with a TimeoutError of its own
        except asyncio.CancelledError:
            task.cancel()
            return await task       # a turn that only had its title left still has an answer to return
        if done:
            return task.result()
        if not getattr(approver, "asking", False):
            on_phase(f"heartbeat:{int(time.monotonic() - start)}s")


def _look_around(ws: Workspace, trusted: bool = False) -> None:
    """Before anything of the folder counts: what it has settled for koda is shown and asked about, and a folder that was renamed gets back what koda has kept of it. trusted: the user has agreed for this once, with --trust."""
    for folder in dict.fromkeys((ws.root, project_of(ws.root))):
        if was := follow(folder):
            trust.moved(was, folder)
            _err(f"이 폴더의 예전 이름({was})에서 쓰던 세션과 기억, 되돌리기 기록을 이어서 씁니다.")
    threading.Thread(target=clear_out, args=(ws.root,), daemon=True).start()
    for folder in _folders(ws.root):
        if trusted:
            trust.settle(folder, True, once=True)
            continue
        said = trust.answer(folder)
        if said is None and sys.stdin.isatty() and sys.stderr.isatty():
            said = _ask_to_trust(folder)
        if not said:
            _err(f"이 폴더가 정한 설정은 쓰지 않습니다: {', '.join(dict.fromkeys(what.split()[0] for what, *_ in trust.brought(folder)))}  (보고 정하려면: koda trust, 이번만 쓰려면: --trust)")


def _folders(root: Path) -> list[Path]:
    """The folder koda is started in, whose .env it reads, and the one it works in."""
    return list(dict.fromkeys((Path.cwd().resolve(), root)))


def _ask_to_trust(folder: Path) -> bool:
    items = trust.brought(folder)
    _err(f"\n{visible(str(folder))} 에는 koda 가 시작하면서 따를 설정이 있습니다.\n{trust.shown(items)}\n"
         f"모두 {len(items)}가지입니다. 직접 만들었거나 믿을 수 있는 폴더일 때만 허용하세요. 남에게서 받은 폴더라면 모르는 프로그램이 실행되고 키와 코드가 새 나갈 수 있습니다.")
    yes = _agrees("허용할까요?")
    _settle(folder, yes, items)
    return yes and bool(trust.answer(folder))       # it can have changed while the question stood there


def _settle(folder: Path, yes: bool, items: list) -> bool:
    """items: what the user was shown. False when the answer holds only as long as this koda."""
    if not (kept := trust.settle(folder, yes, items)):
        _err("홈 폴더에 쓸 수 없어 이 답은 이번 실행에만 남습니다. 다음에도 쓰려면 실행할 때 --trust 를 붙이세요.")
    if yes and trust.left_by_older(folder):
        try:
            here, left = Memory(folder).take_over()
        except OSError as e:
            _err(f"예전 기억을 옮기지 못했습니다: {e}")
        else:
            if left:
                _err(f"예전 기억 {here + left}개 중 {left}개는 길거나 자리가 없어 옮기지 않았습니다: {folder / '.koda'}")
    return kept


def open_session(ws: Workspace, session_id: str | None, go_on: bool = False) -> Session | None:
    """The session to go on with, or a new one. None when there is none of that name. go_on: the newest one."""
    if up := Session.left_running(ws.root):
        _err(up)
    if go_on and not session_id and not (session_id := Session.newest(ws.root)):
        _err("이 폴더에는 이어서 할 세션이 없습니다")
        return None
    if not session_id:
        if left := Session.unfinished(ws.root):
            _err(f"지난번에 답이 나오기 전에 꺼진 세션이 있습니다: \"{left}\"  (이어서 하려면 --continue)")
        return Session(ws.root)
    try:
        session = Session.load(ws.root, session_id)
    except FileNotFoundError:
        _err(f"세션 없음: {session_id} (목록: {', '.join(Session.list_ids(ws.root)) or '없음'})")
        return None
    except Exception as e:      # a file that is broken or not koda's
        _err(f"세션 파일을 읽지 못했습니다: {session_id} ({type(e).__name__}: {e})")
        return None
    _err(f"세션 재개: {session.id} (턴 {len(session.turns)}개 로드)")
    if session.elsewhere:
        _err(f"예전 버전의 koda 로도 이 세션을 이어 썼습니다. 거기서 나눈 대화는 여기에 없고 {session.elsewhere} 에 있습니다.")
    return session


def _run_turn(turn: SessionTurn, ws: Workspace, approver, ask: TerminalAsk, failed: str, **mcp) -> tuple[dict | None, bool, bool | None]:
    """A turn from its request to the session, with the answer on the screen: (result, whether the user stopped it, whether it was saved). The result is None when it broke off; what it had written and done until then is kept all the same. The last is None when there was nothing to save."""
    try:
        with turn.session.working():        # until it is stored. In between another window would take it for one that was cut off
            return _play(turn, ws, approver, ask, failed, **mcp)
    except SessionBusy as e:        # nothing of this turn has happened, and the record belongs to the koda that is at work
        _err(f"\n{e}")
    except OSError as e:
        _err(f"\n{failed}: 세션을 저장할 곳에 쓸 수 없습니다: {e}")
    return None, False, None


class _Quiet:
    """The phases of a turn, held back while a question stands on the terminal: a sub-agent beside the one that asks works on, and its lines would push the question out of sight."""

    def __init__(self, on_phase, approver):
        self._on_phase, self._approver = on_phase, approver
        self._held: list[str] = []

    def __call__(self, phase: str) -> None:
        self._held.append(phase)
        if not getattr(self._approver, "asking", False):
            held, self._held = self._held, []
            for p in held:
                self._on_phase(p)


def _play(turn: SessionTurn, ws: Workspace, approver, ask: TerminalAsk, failed: str, **mcp) -> tuple[dict | None, bool, bool | None]:
    saved = None
    try:
        with MarkdownStreamRenderer() if _use_rich_renderer() else PlainRenderer() as renderer:
            ask.renderer, on_phase = renderer, _Quiet(renderer.on_phase, approver)
            result = asyncio.run(_run_with_heartbeat(
                run_task(turn.task, ws, approver, renderer.on_token, on_phase, extra_callbacks=[_Replies(renderer)], **mcp, **turn.inputs()),
                on_phase, approver,
            ))
            with _undisturbed():
                renderer.finalize(result["final"], result.get("written"))
    except (Exception, KeyboardInterrupt) as e:
        stopped = isinstance(e, KeyboardInterrupt)
        with _undisturbed():
            _err("\n중단됨" if stopped else f"\n{failed}: {explain(e, mcp['settings'])}")
            log = turn.session.transcript
            if stopped and log.unfinished >= 0:         # a second press can have broken off what the first had the agent stop. Before the agent had the request nothing of this turn runs
                asyncio.run(turn.session.jobs.stop_slow(log.answered_at))
            try:
                did = turn.interrupted("사용자가 중단함" if stopped else f"오류로 끝남: {type(e).__name__}")
                saved = True if did else None
            except OSError as full:         # the disk may be why the turn broke off
                did, saved = turn.log.digest(), False
                _err(f"세션에 기록하지 못했습니다: {full}")
            if did:
                _err(f"그때까지 한 일: {did}")
        return None, stopped, saved
    with _undisturbed():
        try:
            saved = turn.finish(result) or None
        except Exception as e:      # the work is done and its answer on the screen, so only the record is missing
            saved = False
            _err(f"\n답은 나왔지만 세션에 저장하지 못했습니다: {type(e).__name__}: {e}")
    return result, bool(result.get("stopped")), saved


def _exit_code(result: dict) -> int:
    """What a script learns from a turn that has ended: 1 when it failed or gave no answer, 3 when koda could not confirm it."""
    if result.get("empty_final"):       # 빈 final 은 verdict 유무와 무관하게 실패다
        return 1
    return {None: 0, "": 0, "pass": 0, "unverified": _UNVERIFIED}.get(result.get("verdict"), 1)


def _cmd_run(args) -> int:
    ws = Workspace(args.workspace)
    _look_around(ws, args.trust)
    if (rc := _preflight_config(need_server=True)) is not None:
        return rc
    if (session := open_session(ws, args.resume, args.go_on)) is None:
        return 2
    session.jobs.until_answer = True
    ask = TerminalAsk()
    approver = _auto_approver if args.yolo else SessionApprover(ask, ws.root)
    mcps_dir = None if args.no_mcp else mcp_dirs(ws.root, args.mcps_dir)
    settings = load_model_settings()
    result, stopped, _ = _run_turn(SessionTurn(session, printable(args.task)), ws, approver, ask, "실행 실패", mcps_dir=mcps_dir, settings=settings)
    if result is None:
        if session.turns:
            _err(f"이어서 하려면: koda run --resume {session.id} \"계속\"  또는  koda chat --resume {session.id}")
        farewell()
        return 130 if stopped else 2
    verdict = result.get("verdict")
    with suppress(OSError):         # the reader can be gone, as in _say
        print(f"\n--- 세션 {session.id}{f' | verdict: {verdict}' if verdict else ''} ---")
        if result.get("verify_detail"):
            print(f"판정 근거: {result['verify_detail']}")
        if result.get("old_tests"):
            print(tests_text(result))
        if result.get("trace_url"):
            print(f"langfuse trace: {result['trace_url']}")
    if result.get("empty_final"):
        _err(f"실행 실패: empty_final ({result.get('empty_reason') or 'unknown'})")
    if says_a_rule(args.task) and len(session.turns) > session.reviewed:
        _review(session, Memory(ws.root), settings)
    farewell()
    return _exit_code(result)


def _review(session: Session, memory: Memory, settings) -> None:
    _err("다음 세션에 남길 것이 있는지 보는 중… (Ctrl-C 로 건너뛰기)")
    try:
        for scope, note in asyncio.run(asyncio.wait_for(review_session(session, memory, settings), 30)):
            _err(f"  + 기억({scope}): {note}")
        session.save()
    except (Exception, KeyboardInterrupt):
        _err("  건너뜀")


def farewell() -> None:
    """What the agent has started goes with koda, and its answer may have said that it runs on."""
    for command in proc.still_up():
        _err(f"koda 와 함께 껐습니다: {command}")


def _err(msg: str) -> None:
    """While somebody reads it. With `2>&1 | tee` Ctrl+C ends that for stderr too, and the turn still has to be stored. The pipe stays broken, so a conversation nobody can follow ends at its next prompt."""
    with suppress(OSError):
        sys.stderr.write(tame(msg) + "\n")
        sys.stderr.flush()


def _drop_unread() -> None:
    """What a reader who is gone has not taken goes nowhere. Python would try to write it once more when it ends, and make 120 of koda's exit code."""
    for out in filter(None, (sys.stdout, sys.stderr)):
        try:
            out.flush()
        except OSError:
            os.dup2(os.open(os.devnull, os.O_WRONLY), out.fileno())


def _preflight_config(need_server: bool = False) -> int | None:
    """쓸 수 있는 엔드포인트가 하나도 없으면 첫 호출의 401/연결 오류 대신 안내를 낸다. 정상이면 None. 로컬 서버가 꺼져 있으면 알리고, need_server 면 끝낸다(대화형은 나중에 서버를 켤 수 있다)."""
    from pydantic import ValidationError
    from .llm import probe, select_provider
    try:
        settings = load_model_settings()
    except ValidationError as e:
        for wrong in e.errors():
            field = str(wrong["loc"][0]) if wrong["loc"] else ""
            _err(f"설정값이 잘못됐습니다: {field}={wrong['input']} ({wrong['msg'].removeprefix('Value error, ')})" + (f"\n  읽은 곳: {where}" if (where := origin(field)) else ""))
        return 2
    provider, _reason = select_provider(settings)
    if provider == "openai" and not settings.cloud_key:
        key_env = f"{settings.cloud.upper()}_API_KEY" if settings.cloud in PROVIDER_PROFILES else "OPENAI_API_KEY"
        _err(f"API 키가 없습니다. 모델 '{settings.openai_model}' 을(를) {settings.openai_base_url} 에서 쓰려면 그곳의 키를 넘기세요:")
        _err(f"  export {key_env}=...    # 이 터미널에서만. 계속 쓰려면 ~/.koda/.env 에 {key_env}=... 한 줄로 적어 두세요")
        if settings.openai_api_key:
            _err(f"  # 지금 있는 OPENAI_API_KEY 는 {settings.openai_key_host} 의 키라서 다른 곳으로 보내지 않습니다")
        if where := origin("openai_model"):
            _err(f"  # 모델 이름은 여기서 읽었습니다: {where}")
        _err("  # 모델 전환은 MODEL=gpt-5 / MODEL=claude-sonnet-5-6 / MODEL=deepseek-flash 처럼 모델명만 바꾸면 된다 (base_url·파라미터는 자동)")
        _err(f"  # 로컬 llama.cpp 를 쓰려면: PRIMARY=local LOCAL_OPENAI_BASE_URL=... (현재 {settings.local_base_url} 미응답)")
        return 2
    if provider == "openai" and settings.cloud == "anthropic" and (said := claude.missing()):
        _err(said)
        return 2
    if provider == "local" and not probe(settings.local_base_url, settings.local_api_key).up:
        _err(f"로컬 모델 서버가 응답하지 않습니다: {settings.local_base_url}")
        _err("  서버를 켜거나 LOCAL_OPENAI_BASE_URL 을 확인하세요. 클라우드 모델로 자동 전환하려면 FALLBACK_ENABLED=true 를 설정합니다.")
        return 2 if need_server else None
    return None


def _undo(session, arg: str = "") -> None:
    undo = Undo(session)
    if undo.turn is None:
        _err("되돌릴 수정이 없습니다.")
        return
    task = " ".join(undo.turn["task"].split())[:40]
    try:
        if arg == "skip":
            undo.skip()
            _err(f"이 턴은 그대로 둡니다 ({task}). 다시 /undo 하면 그 앞 턴을 되돌립니다.")
            return
        todo, skipped = undo.plan()
        if todo and sys.stdin.isatty():
            _err(f"되돌릴 요청: {task}\n" + "\n".join(f"  {path} ({UNDO_MARKS[mark]})" for mark, path in todo[:20]) + (f"\n  외 {len(todo) - 20}개" if len(todo) > 20 else ""))
            if not _agrees("되돌릴까요?"):
                _err("그대로 둡니다.")
                return
        restored, skipped = undo.run()
    except SessionBusy as e:
        _err(str(e))
        return
    except (OSError, ValueError) as e:
        if arg == "skip":
            _err(f"건너뛰지 못했습니다: {e}")
            return
        restored, skipped = [], []
        _err(f"되돌릴 수 없는 턴입니다 ({task}): {e}")
    if restored:
        _err(f"되돌림 ({task}): {', '.join(restored)}" + (f"\n되돌리기 직전의 파일은 {undo.aside} 에 있습니다." if undo.aside else ""))
    if skipped:
        _err(f"그대로 둔 파일 (이 턴이 바꾼 것이 아니거나, 그 뒤에 또 바뀌었거나, 기록이 없음): {', '.join(skipped[:20])}")
    if not restored:
        _err("되돌린 파일이 없습니다. 이 턴을 건너뛰고 그 앞 턴을 되돌리려면 /undo skip")


_CHAT_COMMANDS = "명령: /help /undo /compact /remember [user|project] <내용> /memory /exit  (Ctrl-C 답변 중단, Ctrl-D 종료)"
_MOST_LEFT = 100_000        # requests of a batch koda counts when it ends early


def _never_read() -> list[str]:
    """The requests of a batch that koda will not run any more, as far as they are there: whoever writes them may go on for hours."""
    lines, fd = [], None
    try:
        fd = sys.stdin.fileno()
        select.select([fd], [], [], 0.1)
        os.set_blocking(fd, False)      # Python may hold lines the pipe does not have any more, so readline has to be asked, and must not wait
    except (OSError, ValueError, TypeError, AttributeError):        # no file behind it, so nothing to wait for
        pass
    try:
        while len(lines) < _MOST_LEFT and (line := sys.stdin.readline()):       # `yes` never comes to an end
            lines.append(line.strip())
    except (OSError, ValueError, TypeError):        # nothing more for now
        pass
    finally:
        if fd is not None:
            os.set_blocking(fd, True)
    return list(filter(None, lines))


def _cmd_chat(args) -> int:
    """멀티턴 REPL. stdin 이 tty 가 아니면 줄 단위 배치 실행(파이프 검증 경로)."""
    ws = Workspace(args.workspace)
    _look_around(ws, args.trust)
    if (rc := _preflight_config()) is not None:
        return rc
    ask = TerminalAsk()
    if args.yolo:
        approver = _auto_approver
    elif sys.stdin.isatty():
        approver = SessionApprover(ask, ws.root)
    else:
        approver = ask.refuse
    memory, settings = Memory(ws.root), load_model_settings()        # once: a line of .env that changes on the way must not send the conversation somewhere else
    if (session := open_session(ws, args.resume, args.go_on)) is None:
        return 2
    if not (args.resume or args.go_on):
        _err(f"새 세션: {session.id}")
    opened_with = len(session.turns)

    # MCP 는 세션당 1회 로드 (툴 목록 안정 = 프롬프트 캐시 prefix 안정, 턴당 로드 지연 제거)
    mcp_tools: list = []
    if not args.no_mcp:
        try:
            mcp_tools = asyncio.run(load_mcp_tools(mcp_dirs(ws.root, args.mcps_dir), on_log=lambda m: _err(f"  · {m}"), cwd=ws.root))
        except Exception as e:
            _err(f"  · MCP 로드 실패({type(e).__name__}) — 로컬 도구만 사용")

    interactive = sys.stdin.isatty()
    if interactive:
        _err(_CHAT_COMMANDS)

    code, unsaved = 0, False
    while True:
        if interactive:
            sys.stderr.write("\n» ")
            sys.stderr.flush()
        try:
            if ask.typed:
                line = ask.typed.pop(0)
                _err(line.rstrip("\n"))         # it was typed long ago, so say what goes on now
            else:
                line = sys.stdin.readline()
        except KeyboardInterrupt:       # often a second press for an answer that the first one has stopped already
            if interactive:
                _err("\n(끝내려면 Ctrl-D 또는 /exit)")
                continue
            code = 130
            break
        if not line:  # EOF
            break
        line = line.strip()
        if not line:
            continue
        if line in ("/exit", "/quit"):
            break
        if line.startswith("/remember"):
            scope, note = parse_remember(line[len("/remember"):])
            try:
                _err(f"기억함({scope})." if memory.remember(note, scope) else "이미 기억하고 있습니다.")
            except (OSError, ValueError) as e:
                _err(memory.refused(e))
            continue
        if line == "/memory":
            try:
                _err(memory.read() or "(비어 있음)")
            except (OSError, ValueError) as e:
                _err(f"메모리를 읽지 못했습니다: {e}")
            continue

        if line == "/undo" or line.startswith("/undo "):
            with _undisturbed():
                _undo(session, line[len("/undo"):].strip())
            continue
        if line == "/compact":
            try:
                before, after = asyncio.run(compact(session, ws, settings, mcp_tools=mcp_tools))
                _err(f"문맥 압축: 약 {before:,} → {after:,} 토큰")
            except SessionBusy as e:
                _err(str(e))
            except (Exception, KeyboardInterrupt) as e:
                _err(f"문맥 압축을 끝내지 못했습니다({type(e).__name__}). 대화는 그대로입니다.")
            continue

        if interactive and line.startswith("/") and "/" not in (name := line.split()[0])[1:]:        # as in the TUI: a slip is no request, but one can begin with a path
            _err(_CHAT_COMMANDS if name == "/help" else f"알 수 없는 명령: {name}\n{_CHAT_COMMANDS}")
            continue

        result, stopped, saved = _run_turn(SessionTurn(session, line), ws, approver, ask, "턴 실패", mcp_tools=mcp_tools, settings=settings)
        unsaved = unsaved if saved is None else not saved       # what a turn could not write goes with the next that can
        if stopped and ask.typed:       # as the terminal itself forgets on Ctrl+C what was typed ahead
            _err("실행하지 않은 요청: " + " · ".join(t.strip()[:200] for t in ask.typed))
            ask.typed.clear()
        if not interactive:
            _say("\n")
        if result:
            if not interactive:
                code = max(code, _exit_code(result), key=(0, _UNVERIFIED, 1).index)
            if verdict := result.get("verdict"):
                _err(f"\n--- verdict: {verdict} ---" + (f"\n판정 근거: {result['verify_detail']}" if result.get("verify_detail") else ""))
            if result.get("old_tests"):
                _err(tests_text(result))
            if result.get("empty_final"):
                _err(f"(빈 응답, 재시도 권장. 사유: {result.get('empty_reason') or 'unknown'})")
        if (stopped or result is None) and not interactive:     # the rest of a batch was written for a run that went well
            _err("남은 요청은 실행하지 않습니다.")
            code = 130 if stopped else 2
            break

    if code in (2, 130) and (rest := _never_read()):
        _err(f"실행하지 않은 요청 {len(rest)}건:\n" + "\n".join(f"  {line[:200]}" for line in rest[:50]) + (f"\n  외 {len(rest) - 50}건" if len(rest) > 50 else ""))
    if interactive and len(session.turns) > max(opened_with, session.reviewed):
        _review(session, memory, settings)
    if unsaved:             # everything else was saved after its turn
        try:
            session.save()
            unsaved = False
        except OSError:
            pass
    if session.turns:
        _err(f"세션을 저장하지 못했습니다: {session.id}" if unsaved else f"세션 저장됨: {session.id}  (재개: koda chat --resume {session.id})")
    farewell()
    return code


def _cmd_trust(args) -> int:
    """What the folder has settled for koda, and whether that counts."""
    code = 0
    for folder in _folders(Workspace(args.workspace).root):
        if not (what := trust.shown(items := trust.brought(folder))):
            print(f"{folder}: koda 에 정해 둔 것이 없습니다.")
        elif args.yes or args.no:
            kept = _settle(folder, args.yes, items)
            print(f"{folder}: {('허용했습니다' if args.yes else '쓰지 않습니다') if kept else '저장하지 못했습니다'}\n{what}")
            code = code if kept else 1
        elif sys.stdin.isatty():
            _ask_to_trust(folder)
        else:
            print(f"{folder}: {({True: '허용함', False: '쓰지 않음', None: '아직 정하지 않음'})[trust.answer(folder)]}\n{what}")
            code = 0 if trust.answer(folder) else 1
    return code


_INSTALL = 'uv tool install --python 3.13 --force "koda[tui] @ git+https://github.com/DONGRYEOLLEE1/koda"'         # by the address: the name alone belongs to another package on PyPI


def _cmd_tui(args) -> int:
    """Textual TUI. lazy import — textual(extra: tui) 미설치 환경에서 run/chat 경로는 영향받지 않는다."""
    if not (sys.stdin.isatty() and sys.__stderr__.isatty()):        # Textual reads keys from the one and draws on the other, and would wait for ever
        _err('koda 의 화면에는 터미널이 필요합니다(ssh -t …, docker run -it …). 터미널 없이 쓰려면: koda run "할 일"')
        return 2
    try:
        from .tui.app import run_tui
    except ModuleNotFoundError as e:
        if (e.name or "").split(".")[0] == "textual":
            _err(f"textual 미설치. TUI extra 로 설치: {_INSTALL}  (개발: uv sync --extra tui)")
            return 2
        raise
    _look_around(Workspace(args.workspace), args.trust)
    if (rc := _preflight_config()) is not None:
        return rc
    return run_tui(args)


def main(argv=None) -> int:
    def options(**again) -> argparse.ArgumentParser:
        """What every way to run koda takes, in front of the subcommand and behind it. again: for behind, where an option nobody gave must not undo the one in front."""
        o = argparse.ArgumentParser(add_help=False)
        o.add_argument("--workspace", **{"default": ".", **again})
        o.add_argument("--yolo", action="store_true", help="위험 도구 자동 승인", **again)
        o.add_argument("--resume", metavar="SESSION_ID", help="저장된 세션 재개", **again)
        o.add_argument("-c", "--continue", dest="go_on", action="store_true", help="이 폴더에서 마지막으로 쓴 세션 재개", **again)
        o.add_argument("--mcps-dir", help="프로젝트 MCP 설정 폴더 (기본: <workspace>/mcps). 전역 ~/.koda/mcps 는 항상 함께 읽는다", **again)
        o.add_argument("--trust", action="store_true", help="이 폴더가 정한 mcps/ 와 .env 를 이번 실행에만 허용", **again)
        o.add_argument("--no-mcp", action="store_true", help="외부 MCP 로드 생략(로컬만, 빠름)", **again)
        return o

    # 서브커맨드 없이 `koda [옵션]` 만 실행하면 TUI 로 진입한다 (사람용 기본 진입점).
    p = argparse.ArgumentParser(prog="koda", parents=[options()], description="로컬 LLM 기반 coding-agent koda")
    p.add_argument("--version", action="version", version=f"koda {__version__}")
    p.set_defaults(func=_cmd_tui)
    sub = p.add_subparsers(dest="cmd")
    behind = options(default=argparse.SUPPRESS)

    pr = sub.add_parser("run", parents=[behind], help="작업 실행 (단계 표시, langfuse 추적)")
    pr.add_argument("task")
    pr.set_defaults(func=_cmd_run)

    pc = sub.add_parser("chat", parents=[behind], help="멀티턴 대화 REPL (세션 저장/재개, 영구 메모리)")
    pc.set_defaults(func=_cmd_chat)

    pt = sub.add_parser("tui", parents=[behind], help=f"Textual TUI 조종석 (사람용 · extra 필요: {_INSTALL})")
    pt.set_defaults(func=_cmd_tui)

    pw = sub.add_parser("trust", parents=[behind], help="폴더가 koda 에 정해 둔 것(mcps/, .env, 예전 .koda)을 보고 허용하거나 거둔다")
    pw.add_argument("--yes", action="store_true", help="묻지 않고 허용 (스크립트용)")
    pw.add_argument("--no", action="store_true", help="허용을 거둔다")
    pw.set_defaults(func=_cmd_trust)

    from .mcpcli import register as _register_mcp
    _register_mcp(sub)

    # `koda mcp add [이름] -- npx pkg …` 의 `--` 뒤는 통째로 실행 명령이다. argparse 가 첫 토큰을
    # 위치인자로 삼지 않도록 파싱 전에 잘라 둔다(claude·codex 와 같은 문법).
    raw = list(sys.argv[1:] if argv is None else argv)
    after: list[str] = []
    values = {i + 1 for i, a in enumerate(raw) if a in ("--workspace", "--resume", "--mcps-dir")}       # a folder can be called mcp
    if "--" in raw and next((a for i, a in enumerate(raw) if a in sub.choices and i not in values), "") == "mcp":        # elsewhere it means what it means everywhere: a request may begin with a dash
        i = raw.index("--")
        raw, after = raw[:i], raw[i + 1:]
    args = p.parse_args(raw)
    if after:
        args.command = after
    for stream in (sys.stdin, sys.stdout):      # half a character, as Backspace leaves it on some terminals, is no reason to end, nor is one the terminal's encoding lacks
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="replace")
    for stream in (sys.stdout, sys.stderr):     # a program that starts koda can have set them not to wait for a reader who is slow
        with suppress(OSError, ValueError, AttributeError):
            os.set_blocking(stream.fileno(), True)
    if not os.path.isdir(args.workspace):       # a slip must not make a new project of that name
        _err(f"작업할 폴더가 없습니다: {args.workspace}\n  --workspace 에 있는 폴더를 적으세요. 새 폴더라면 먼저 만드세요.")
        return 2
    try:
        return args.func(args)
    except KeyboardInterrupt:
        _err("\n중단됨")
        return 130
    finally:
        close_mcp()   # 실행기 스레드가 살아 있을 때 세션(stdio 서버 프로세스)을 닫는다
        _drop_unread()
