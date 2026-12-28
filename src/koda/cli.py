from __future__ import annotations

import argparse
import asyncio
import os
import select
import signal
import sys
import termios
import threading
import time
import warnings
from contextlib import contextmanager, suppress
from pathlib import Path

# with_structured_output makes pydantic say this, and nothing is wrong.
warnings.filterwarnings("ignore", message="Pydantic serializer warnings")

from langchain_core.callbacks import BaseCallbackHandler

from . import __version__, proc, trust
from .agent import compact, review_session, run_task
from .approvals import SessionApprover, preview
from . import claude
from .commands import unusable
from .config import ModelSettings, clear_out, gone_settings, known_as, load_model_settings, move_old_home, origin, take_store
from .files import readable
from .llm import explain
from .memory import Memory, parse_remember, project_of
from .mcp import close_mcp, load_mcp_tools, mcp_dirs
from .notes import ASIDE
from .session import Session, SessionBusy
from .says import says
from .session_turn import SessionTurn
from .textfile import printable, tame, visible
from .tools.undo import OTHERS, Undo, few, listed, places
from .workspace import Workspace

_SIGNS = {"agent": "◆", "todo": "☐", "memory": "+", "think": "· 🤔"}
_UNVERIFIED = 3      # exit code of `koda run`: the work is done but koda could not confirm it
_FRAME_S = 0.1       # between two drawings of an answer that is being written


def _use_rich_renderer() -> bool:
    return sys.stdout.isatty()


def _format_phase(phase: str) -> str:
    """A line for an event of the agent, see says.py."""
    kind = phase.partition(":")[0]
    return f"[🔍 {says(phase)}…]" if kind in ("verify", "edit") else f"{_SIGNS.get(kind, '·')} {says(phase)}"


class _Tail:
    """What a window has room for of the text of a turn: its last rows and the status below. Rich alone would draw the first ones and stop there."""

    def __init__(self, markdown, text: str, replies: list[int], status):
        """replies: where in the text one begins. Each is a document of its own, so reading can start there."""
        self._markdown, self._text, self._replies, self._status = markdown, text, replies, status

    def __rich_console__(self, console, options):
        from rich.segment import Segment
        width, height = options.size
        enough = 2 * width * height         # letters. A turn can be hours long, and all of it is not worth reading for every frame
        since = next((at for at in reversed(self._replies) if len(self._text) - at > enough), 0)
        status = console.render_lines(self._status, options, pad=False) if self._status else []
        rows = console.render_lines(self._markdown(self._text[since:]), options, pad=False)
        for line in [*rows[-max(1, height - 1 - len(status)):], *status]:
            yield from line
            yield Segment.line()


def _say(text: str) -> None:
    """On stdout, while somebody reads: Ctrl+C ends `tee` as well, and `head` leaves when it has enough. That is no failure of the turn. See _drop_unread()."""
    with suppress(BrokenPipeError):
        sys.stdout.write(tame(text))
        sys.stdout.flush()


class PlainRenderer:
    """The answer in a pipe or a file. What is written there cannot be taken back, so a reply waits until it is complete."""

    def __init__(self):
        self._pieces = [""]        # what the replies have said and is not written yet
        self._labels: list[str] = []        # of the calls the running reply asks for. They come behind its words
        self._written = ""         # what was written last

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.finalize()         # a turn that breaks off keeps what it has written so far
        return False

    def _write(self, end: str) -> None:
        text, labels = "".join(self._pieces), self._labels
        self._pieces, self._labels = [""], []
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
        kind = phase.partition(":")[0]
        if kind == "lost":              # an attempt that failed takes only itself back ...
            self._pieces[-1], self._labels = "", []
        elif kind in ("sent_back", "edit"):         # ... an objection the whole answer
            self._pieces, self._labels = [""], []
        if kind == "tool":
            self._labels.append("  " + _format_phase(phase))
            if said := self._pieces[-1].rstrip("\n"):       # what it may say behind the call stands apart
                self._pieces[-1] = said + "\n\n"
        elif kind != "think":           # the heartbeat is the sign of life here
            _err(("\n\n" if kind in ("verify", "edit") else "  ") + _format_phase(phase))

    def finalize(self, answer: str | None = None):
        """Writes what waits, or the answer in its place. Not when it stands there already: koda can fall back on one that was sent back."""
        if answer and answer.strip():
            said = answer.strip()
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
        self._live = None           # the region, from the first thing to show until finalize()
        self._drawn_at = 0.0
        self._buffer = ""
        self._replies = [0]         # where in the buffer the replies of the turn begin
        self._answer = 0            # and where what follows the last call
        self._over = False          # the text so far belongs to a reply that is complete
        self._was_over = False      # ... when the running one began
        self._status = ""
        self._phase_status = ""     # the last one that was no sign of thinking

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
        while self._over and self._buffer and not self._buffer.endswith("\n\n"):       # a heading would otherwise stand in the last line of the reply before
            self._buffer += "\n"
        self._over = False
        self._buffer += tame(text)
        self._status = self._phase_status       # it writes, so it thinks no longer
        if time.monotonic() - self._drawn_at >= _FRAME_S:
            self._render()

    def on_phase(self, phase: str):
        kind = phase.partition(":")[0]
        if kind == "lost":              # an attempt that failed takes only itself back ...
            self._buffer, self._over = self._buffer[:self._replies[-1]], self._was_over
            self._answer = min(self._answer, len(self._buffer))
        elif kind == "sent_back":       # ... an objection the whole answer
            self._buffer, self._over = self._buffer[:self._answer], True
        elif kind in ("tool", "edit"):
            self._answer, self._over = len(self._buffer), True
        self._status = tame(_format_phase(phase))
        if kind != "think":             # that is for the status line alone: a label for each would fill the scrollback
            self._phase_status = self._status
            self._console.print(self._status, style="dim italic", markup=False)         # it owns the region. A second one would lose track of the cursor
        self._render()

    def finalize(self, answer: str | None = None):
        """Closes the region and prints its text for good, or the answer in its place. Also before a question, or the region would push that off the screen."""
        text = tame(answer) if answer and answer.strip() else self._buffer
        self._buffer, self._replies, self._answer = "", [0], 0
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
        self._live.update(view, refresh=True)
        self._drawn_at = time.monotonic()


class _Replies(BaseCallbackHandler):
    """Tells the renderer where a reply of the agent begins. A call beside the conversation, such as a judge's, writes nothing on the screen."""

    def __init__(self, renderer: "PlainRenderer | MarkdownStreamRenderer"):
        self._renderer = renderer

    def on_chat_model_start(self, serialized, messages, *, tags=None, **kwargs) -> None:
        if ASIDE not in (tags or ()):
            self._renderer.on_reply()

    def on_tool_start(self, serialized, input_str, **kwargs) -> None:
        self._renderer.on_call()


_YES = ("y", "yes")
_NO = ("", "n", "no")
_FOR_THE_SESSION = "as"         # letters, one for each scope that is offered
_NO_ANSWER = "답이 아닙니다(한글 입력 상태면 영문으로 바꾸세요)."


def _can_ask() -> bool:
    return sys.stdin.isatty() and sys.stderr.isatty()


def _agrees(question: str) -> bool:
    """A question of koda's own on the terminal."""
    sys.stderr.write(f"{question} (y/N): ")
    while True:
        sys.stderr.flush()
        line = sys.stdin.readline()
        answer = line.strip().lower()
        if answer in _YES:
            return True
        if answer in _NO or not line:
            return False
        sys.stderr.write(f"{_NO_ANSWER} (y/N): ")


class TerminalAsk:
    """Approval questions on the terminal: y once, a or s for the session, anything else is a no."""

    asking = False
    renderer: PlainRenderer | MarkdownStreamRenderer | None = None      # writes on the same terminal

    def __init__(self):
        self.typed: list[str] = []      # requests that were typed before a question came up. They wait for their turn

    def __call__(self, name, args, offers, stop, why=""):
        self.asking = True
        try:
            self.write_first()
            return self._question(name, args, offers, stop, why)
        finally:
            self.asking = False

    def write_first(self) -> None:
        """What the agent has said stands above the question about its call."""
        if self.renderer:
            self.renderer.on_call()
            self.renderer.finalize()

    def refuse(self, name, args, why="") -> bool:
        """For a batch: an answer read from stdin would be the next request."""
        self.write_first()
        _err(f"[승인 거부] 비대화형 모드에서 --yolo 없이 위험 도구 '{name}' 는 실행하지 않습니다.")
        return False

    def _question(self, name, args, offers, stop, why):
        scopes = dict(zip(_FOR_THE_SESSION, offers))
        choices = " · ".join(["y 이번 한 번", *(f"{key} 이번 세션 동안 {scope.label} 허용" for key, scope in scopes.items()), "Enter 거부"])
        self._set_aside()
        sys.stderr.write(f"\n[승인 필요] {name}\n{preview(name, args, why)}\n  {choices}: ")
        while True:
            sys.stderr.flush()
            answer = self._read(stop).strip().lower()
            if answer in _YES or answer in scopes:
                return scopes.get(answer, True)
            if answer in _NO or not sys.stdin.isatty():
                return False
            sys.stderr.write(f"  {_NO_ANSWER} {choices}: ")

    def _set_aside(self) -> None:
        """What was typed before the question appeared does not answer it. An answer among it was for an older question, any other line is the next request."""
        if not sys.stdin.isatty():      # a script answers its questions in advance
            return
        while select.select([sys.stdin], [], [], 0)[0] and (line := sys.stdin.readline()):
            if line.strip().lower() not in (*_YES, *_NO, *_FOR_THE_SESSION):
                self.typed.append(line)
        termios.tcflush(sys.stdin, termios.TCIFLUSH)

    @staticmethod
    def _read(stop: threading.Event) -> str:
        """One line. Waits in short steps, so that a cancelled question does not swallow the next line the user types."""
        if sys.stdin.isatty():      # from a pipe Python reads ahead, and the next answer would wait in its buffer unseen
            while not select.select([sys.stdin], [], [], 0.2)[0]:
                if stop.is_set():
                    return ""
        return sys.stdin.readline()


def _auto_approver(name, args, why="") -> bool:
    return True


_auto_approver.auto = True      # nobody looks, so the deny gate refuses what a person has to see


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
    """Says now and then that koda is still at work, but not below an open question."""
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
    """What a folder has settled for koda is asked about before it counts, and one that was renamed gets back what koda has kept of it. trusted: --trust."""
    for folder in dict.fromkeys((ws.root, project_of(ws.root))):
        if not (was := known_as(folder)):
            continue
        if not _can_ask():
            _err(f"이 폴더의 예전 이름이 {was} 라면, 거기서 쓰던 세션과 기억은 터미널에서 koda 를 열어 이어받을 수 있습니다. 여기서 세션을 시작하기 전에 하세요.")
        elif _agrees(f"이 폴더의 예전 이름이 {visible(was)} 인가요? 그러면 거기서 쓰던 세션과 기억을 이어서 씁니다."):
            take_store(was, folder)
            trust.moved(was, folder)
    threading.Thread(target=clear_out, args=(ws.root,), daemon=True).start()
    for folder in _folders(ws.root):
        if trusted:
            trust.settle(folder, True, once=True)
            continue
        said = trust.answer(folder)
        if said is None and _can_ask():
            said = _ask_to_trust(folder)
        elif said and Session.take_over(folder):        # agreed to before koda moved them
            trust.settle(folder, True)
        if not said:
            left_out = ", ".join(dict.fromkeys(what.split()[0] for what, *_ in trust.brought(folder)))
            _err(f"이 폴더가 정한 설정은 쓰지 않습니다: {left_out}  (보고 정하려면: koda trust, 이번만 쓰려면: --trust)")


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
    if yes and trust.left_by_older(folder):
        try:
            here, left = Memory(folder).take_over()
        except OSError as e:
            _err(f"예전 기억을 옮기지 못했습니다: {e}")
        else:
            if left:
                _err(f"예전 기억 {here + left}개 중 {left}개는 길거나 자리가 없어 옮기지 않았습니다: {folder / '.koda'}")
        if Session.take_over(folder):       # they are not there any more, and that is no change to ask about
            items = [i for i in items if i[0] != ".koda"] + [i for i in trust.brought(folder) if i[0] == ".koda"]
    if not (kept := trust.settle(folder, yes, items)):
        _err("홈 폴더에 쓸 수 없어 이 답은 이번 실행에만 남습니다. 다음에도 쓰려면 실행할 때 --trust 를 붙이세요.")
    return kept


def open_session(ws: Workspace, session_id: str | None, go_on: bool = False) -> Session | None:
    """The session to go on with, or a new one. None when there is none of that name. go_on: the newest one."""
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
    return session


def _run_turn(turn: SessionTurn, ws: Workspace, approver, ask: TerminalAsk, failed: str, **mcp) -> tuple[dict | None, bool, bool | None]:
    """(result, whether the user has stopped it, whether it was saved). No result when the turn broke off, None for saved when there was nothing to save."""
    try:
        with turn.session.working():        # until it is stored. In between another window would take it for one that was cut off
            return _play(turn, ws, approver, ask, failed, **mcp)
    except SessionBusy as e:        # nothing of this turn has happened, and the record belongs to the koda that is at work
        _err(f"\n{e}")
    except OSError as e:
        _err(f"\n{failed}: 세션을 저장할 곳에 쓸 수 없습니다: {e}")
    return None, False, None


class _Quiet:
    """Holds the phases of a turn back while a question stands on the terminal. A sub-agent may work on, and its lines would push the question out of sight."""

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
                run_task(turn.task, ws, approver, renderer.on_token, on_phase, extra_callbacks=[_Replies(renderer)], **mcp, **turn.begin()),
                on_phase, approver,
            ))
            with _undisturbed():
                renderer.finalize(result["final"])
    except (Exception, KeyboardInterrupt) as e:
        stopped = isinstance(e, KeyboardInterrupt)
        with _undisturbed():
            _err("\n중단됨" if stopped else f"\n{failed}: {explain(e, mcp['settings'])}")
            log = turn.session.transcript
            # A second press can have broken off what the first had the agent stop. Before the agent had the request nothing of this turn runs.
            if stopped and log.unfinished >= 0:
                asyncio.run(turn.session.jobs.stop_slow())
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
    if result.get("empty_final"):
        return 1
    return {None: 0, "": 0, "pass": 0, "unverified": _UNVERIFIED}.get(result.get("verdict"), 1)


def _cmd_run(args) -> int:
    ws = Workspace(args.workspace)
    _look_around(ws, args.trust)
    if (rc := _preflight_config(need_server=True)) is not None:
        return rc
    if said := gone_settings():
        _err(said)
    if (session := open_session(ws, args.resume, args.go_on)) is None:
        return 2
    session.jobs.until_answer = True
    ask = TerminalAsk()
    approver = _auto_approver if args.yolo else SessionApprover(ask, ws.root)
    settings = load_model_settings()
    result, stopped, _ = _run_turn(
        SessionTurn(session, printable(args.task)), ws, approver, ask, "실행 실패",
        mcps_dir=None if args.no_mcp else mcp_dirs(ws.root, args.mcps_dir), settings=settings,
    )
    if result is None:
        if session.turns:
            _err(f"이어서 하려면: koda run --resume {session.id} \"계속\"  또는  koda chat --resume {session.id}")
        farewell()
        return 130 if stopped else 2
    _close(result, _say, session.id)        # on stdout, where scripts read the session
    if sys.stdout.isatty() and len(session.turns) > session.reviewed:        # a script would wait for it
        _review(session, Memory(ws.root), settings)
    farewell()
    return _exit_code(result)


def _close(result: dict, say, session_id: str = "") -> None:
    """The lines below an answer, as far as there is something to say."""
    verdict = result.get("verdict")
    if head := " | ".join(filter(None, [session_id and f"세션 {session_id}", verdict and f"verdict: {verdict}"])):
        say(f"\n--- {head} ---\n")
    if result.get("verify_detail"):
        say(f"판정 근거: {result['verify_detail']}\n")
    if result.get("trace_url"):
        say(f"langfuse trace: {result['trace_url']}\n")
    if result.get("empty_final"):
        _err(f"빈 응답입니다. 다시 요청해 보세요. (사유: {result.get('empty_reason') or 'unknown'})")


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
    """While somebody reads it: with `2>&1 | tee` Ctrl+C ends that for stderr too, and the turn still has to be stored."""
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
    """Says what is missing before the first call would fail with a bare 401, None when all is well. need_server: koda cannot wait for a local one."""
    from pydantic import ValidationError
    from .llm import probe
    try:
        settings = load_model_settings()
    except ValidationError as e:
        for wrong in e.errors():
            field = str(wrong["loc"][0]) if wrong["loc"] else ""
            field = ModelSettings.names().get(field, (field,))[0]
            shown = f"{field}={wrong['input']} " if field else ""          # without a field it is all settings, with the keys
            _err(f"설정값이 잘못됐습니다: {shown}({wrong['msg'].removeprefix('Value error, ')})")
            if where := origin(field):
                _err(f"  읽은 곳: {where}")
        return 2
    if settings.primary == "cloud" and not settings.cloud_key:
        key_env = settings.names()[settings.key_field][0]
        _err(f"API 키가 없습니다. 모델 '{settings.model}' 을(를) {settings.base_url} 에서 쓰려면 그곳의 키를 넘기세요:")
        _err(f"  export {key_env}=...    # 이 터미널에서만. 계속 쓰려면 ~/.koda/.env 에 {key_env}=... 한 줄로 적어 두세요")
        if settings.api_key:
            _err(f"  # 지금 있는 OPENAI_API_KEY 는 {settings.api_key_host} 의 키라서 다른 곳으로 보내지 않습니다")
        if where := origin("model"):
            _err(f"  # 모델 이름은 여기서 읽었습니다: {where}")
        _err("  # 모델 전환은 MODEL=gpt-6-luna / MODEL=claude-sonnet-5-6 / MODEL=deepseek-flash 처럼 모델명만 바꾸면 된다 (base_url·파라미터는 자동)")
        _err("  # 로컬 서버(llama.cpp, vLLM 등)를 쓰려면: PRIMARY=local LOCAL_OPENAI_BASE_URL=http://localhost:8080/v1")
        return 2
    if settings.provider == "anthropic" and (said := claude.missing()):
        _err(said)
        return 2
    if settings.primary == "local" and not probe(settings.local_base_url, settings.local_api_key).up:
        _err(f"로컬 모델 서버가 응답하지 않습니다: {settings.local_base_url}")
        _err("  서버를 켜거나 LOCAL_OPENAI_BASE_URL 을 확인하세요. 클라우드 모델을 쓰려면 PRIMARY 를 지우세요.")
        return 2 if need_server else None
    return None


def _show(lines: list[str]) -> None:
    _err("\n".join(f"  {line}" for line in lines))


def _undo(session, arg: str = "") -> None:
    undo, asks, others = Undo(session), sys.stdin.isatty(), False
    if undo.turn is None:
        _err("되돌릴 수정이 없습니다.")
        return
    try:
        if arg == "skip":
            undo.skip()
            _err(f"이 턴은 그대로 둡니다 ({undo.words}). 다시 /undo 하면 그 앞 턴을 되돌립니다.")
            return
        plan = undo.plan()
        _err(f"되돌릴 요청: {undo.words}")
        if plan.own and asks:
            _show(listed(plan.own, plan.stays))
            if not _agrees("되돌릴까요?"):
                _err("그대로 둡니다.")
                return
        if plan.others and asks:
            _err(OTHERS)
            _show(listed(plan.others, {} if plan.own else plan.stays))
            others = _agrees("이것도 되돌릴까요?")
        restored, left = undo.run(others)
    except SessionBusy as e:
        _err(str(e))
        return
    except (OSError, ValueError) as e:
        if arg == "skip":
            _err(f"건너뛰지 못했습니다: {e}")
            return
        restored, left = [], {}
        _err(f"되돌릴 수 없는 턴입니다 ({undo.words}): {e}")
    if restored:
        _err(f"되돌림: {few(readable(c.path) for c in restored)}")
        if undo.aside:
            _err(f"되돌리기 직전의 파일은 {undo.aside} 에 있습니다.")
    if left:
        _err(f"그대로 둔 파일: {few(places(left))}")
    if not restored:
        _err("되돌린 파일이 없습니다. 이 턴을 건너뛰고 그 앞 턴을 되돌리려면 /undo skip")


_CHAT_COMMANDS = "명령: /help /undo /compact /remember [user|project] <내용> /memory /exit  (Ctrl-C 답변 중단, Ctrl-D 종료)"


def _chat_command(line: str, session: Session, ws: Workspace, memory: Memory, settings, mcp_tools: list) -> bool:
    """Whether the line was a command of the conversation. It has been carried out then."""
    name, _, arg = line.partition(" ")
    if why := unusable(name, arg.strip()):
        _err(why)
    elif name == "/undo":
        with _undisturbed():
            _undo(session, arg.strip())
    elif name == "/compact":
        try:
            before, after = asyncio.run(compact(session, ws, settings, mcp_tools=mcp_tools))
            _err(f"문맥 압축: 약 {before:,} → {after:,} 토큰")
        except SessionBusy as e:
            _err(str(e))
        except (Exception, KeyboardInterrupt) as e:
            _err(f"문맥 압축을 끝내지 못했습니다({type(e).__name__}). 대화는 그대로입니다.")
    elif name == "/remember":
        scope, note = parse_remember(arg)
        try:
            _err(f"기억함({scope})." if memory.remember(note, scope) else "이미 기억하고 있습니다.")
        except (OSError, ValueError) as e:
            _err(memory.refused(e))
    elif name == "/memory":
        try:
            _err(memory.read() or "(비어 있음)")
        except (OSError, ValueError) as e:
            _err(f"메모리를 읽지 못했습니다: {e}")
    else:
        return False
    return True


def _cmd_chat(args) -> int:
    """A conversation line by line, or a batch of requests when stdin is a file or a pipe."""
    ws = Workspace(args.workspace)
    _look_around(ws, args.trust)
    if (rc := _preflight_config()) is not None:
        return rc
    if said := gone_settings():
        _err(said)
    ask, interactive = TerminalAsk(), sys.stdin.isatty()
    if args.yolo:
        approver = _auto_approver
    elif interactive:
        approver = SessionApprover(ask, ws.root)
    else:
        approver = ask.refuse
    memory = Memory(ws.root)
    settings = load_model_settings()        # once: a line of .env that changes on the way must not send the conversation somewhere else
    if (session := open_session(ws, args.resume, args.go_on)) is None:
        return 2
    if not (args.resume or args.go_on):
        _err(f"새 세션: {session.id}")
    opened_with = len(session.turns)

    mcp_tools: list = []        # loaded once: the list of tools stands at the front of every prompt
    if not args.no_mcp:
        try:
            mcp_tools = asyncio.run(load_mcp_tools(mcp_dirs(ws.root, args.mcps_dir), on_log=lambda m: _err(f"  · {m}"), cwd=ws.root))
        except Exception as e:
            _err(f"  · MCP 로드 실패({type(e).__name__}). 로컬 도구만 씁니다.")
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
        if not line or line.strip() in ("/exit", "/quit"):
            break
        line = line.strip()
        if not line or _chat_command(line, session, ws, memory, settings, mcp_tools):
            continue
        name = line.split()[0]
        if interactive and name.startswith("/") and "/" not in name[1:]:        # a slip is no request, but one can begin with a path
            _err(_CHAT_COMMANDS if name == "/help" else f"알 수 없는 명령: {name}\n{_CHAT_COMMANDS}")
            continue

        result, stopped, saved = _run_turn(SessionTurn(session, line), ws, approver, ask, "턴 실패", mcp_tools=mcp_tools, settings=settings)
        if saved is not None:
            unsaved = not saved         # what a turn could not write goes with the next that can
        if stopped and ask.typed:       # as the terminal itself forgets on Ctrl+C what was typed ahead
            _err("실행하지 않은 요청: " + " · ".join(t.strip() for t in ask.typed))
            ask.typed.clear()
        if not interactive:
            _say("\n")
        if result:
            _close(result, lambda text: _err(text.rstrip("\n")))
        if interactive:
            continue
        if stopped or result is None:       # the rest was written for a run that went well
            _err("남은 요청은 실행하지 않습니다.")
            code = 130 if stopped else 2
            break
        code = max(code, _exit_code(result), key=(0, _UNVERIFIED, 1).index)

    if interactive and len(session.turns) > max(opened_with, session.reviewed):
        _review(session, memory, settings)
    if unsaved:             # everything else was saved after its turn
        with suppress(OSError, SessionBusy):
            session.save()
            unsaved = False
    if unsaved:
        _err(f"세션을 저장하지 못했습니다: {session.id}")
    elif session.turns:
        _err(f"세션 저장됨: {session.id}  (재개: koda chat --resume {session.id})")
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


# By the address: the name alone belongs to another package on PyPI.
_INSTALL = 'uv tool install --python 3.13 --force "koda[tui] @ git+https://github.com/DONGRYEOLLEE1/koda"'


def _cmd_tui(args) -> int:
    """Textual is an extra, so it is loaded here and nowhere else."""
    if not (sys.stdin.isatty() and sys.__stderr__.isatty()):        # it reads keys from the one and draws on the other, and would wait for ever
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
    proc.clean_up_at_exit()

    def options(**again) -> argparse.ArgumentParser:
        """In front of the subcommand and behind it. again: for behind, where an option nobody gave must not undo the one in front."""
        o = argparse.ArgumentParser(add_help=False)
        o.add_argument("--workspace", **{"default": ".", **again})
        o.add_argument("--yolo", action="store_true", help="위험 도구 자동 승인", **again)
        o.add_argument("--resume", metavar="SESSION_ID", help="저장된 세션 재개", **again)
        o.add_argument("-c", "--continue", dest="go_on", action="store_true", help="이 폴더에서 마지막으로 쓴 세션 재개", **again)
        o.add_argument("--mcps-dir", help="프로젝트 MCP 설정 폴더 (기본: <workspace>/mcps). 전역 ~/.koda/mcps 는 항상 함께 읽는다", **again)
        o.add_argument("--trust", action="store_true", help="이 폴더가 정한 mcps/ 와 .env 를 이번 실행에만 허용", **again)
        o.add_argument("--no-mcp", action="store_true", help="외부 MCP 로드 생략(로컬만, 빠름)", **again)
        return o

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

    move_old_home()
    # What stands behind the -- of `koda mcp add name -- npx pkg` is a command. argparse would take its first word for an argument of koda's.
    raw = list(sys.argv[1:] if argv is None else argv)
    after: list[str] = []
    if "--" in raw and "mcp" in raw[:raw.index("--")]:
        i = raw.index("--")
        raw, after = raw[:i], raw[i + 1:]
    args = p.parse_args(raw)
    if after:
        args.command = after
    # Half a character, as Backspace leaves it on some terminals, is no reason to end, nor is one the terminal's encoding lacks.
    for stream in (sys.stdin, sys.stdout):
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
        close_mcp()
        _drop_unread()
