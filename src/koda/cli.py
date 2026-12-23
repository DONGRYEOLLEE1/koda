from __future__ import annotations

import argparse
import asyncio
import select
import signal
import sys
import threading
import time
import warnings
from contextlib import contextmanager

# with_structured_output 의 Pydantic v2 직렬화 과정에서 나오는 경고는 무해하므로 억제한다.
warnings.filterwarnings("ignore", message="Pydantic serializer warnings")

from .agent import compact, review_session, run_task
from .approvals import SessionApprover, preview
from .config import load_model_settings
from .llm import explain
from .memory import Memory, parse_remember
from .mcp import close_mcp, load_mcp_tools, mcp_dirs
from .session import Session, SessionBusy
from .session_turn import UNDO_MARKS, SessionTurn, Undo
from .textfile import printable
from .workspace import Workspace

_PHASE = {"verify": "🔍 검증 중"}
_UNVERIFIED = 3      # exit code of `koda run`: the work is done but koda could not confirm it


def retry_text(reason: str) -> str:
    if reason == "도구 미사용":
        return "도구를 쓰지 않고 답해 다시 요청함"
    if reason in ("no_content", "length_truncation", "unknown", "empty"):
        return f"빈 응답({reason}), 이어서 다시 요청함"
    return f"모델 연결 오류({reason}), 그 호출만 다시 시도함"


def _use_rich_renderer() -> bool:
    """Rich 마크다운 렌더링 사용 여부. stdout 이 TTY 일 때만 활성화한다(출력 대상 기준이지 stdin 기준이 아니다)."""
    return sys.stdout.isatty()


def _format_phase(phase: str) -> str:
    """phase 이벤트 → 표시 문자열 (rich/plain 공용)."""
    if phase in _PHASE:
        return f"[{_PHASE[phase]}…]"
    if phase.startswith("tool:"):
        return f"· 도구 실행: {phase[5:]}"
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


class MarkdownStreamRenderer:
    """The answer while it is written: on a terminal a Markdown region that is drawn over again, elsewhere plain text as it comes. Either way the text stays on the screen exactly once; a region leaves it there in finalize()."""

    def __init__(self, use_rich: bool):
        self._rich = use_rich
        self._buffer = ""
        self._buffer_shown = False
        self._status = ""
        self._phase_status = ""    # 마지막 phase 라벨 (think 표시 해제 시 복귀 지점)
        self._last_flush = 0.0     # 시간 기반 쓰로틀
        self._char_since_flush = 0  # 문자 수 기반 쓰로틀
        self._live = None           # the region, from the first thing to show until finalize()
        if use_rich:
            from rich.console import Console, Group
            from rich.live import Live
            from rich.markdown import Markdown
            from rich.text import Text
            self._Live, self._Group, self._Markdown, self._Text = Live, Group, Markdown, Text
            self._console = Console()

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.finalize()         # a turn that breaks off keeps what it has written so far
        return False

    def on_token(self, text: str):
        self._buffer += text
        self._buffer_shown = True
        if not self._rich:
            sys.stdout.write(text)
            sys.stdout.flush()
            return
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
        if phase.startswith("retry:"):
            # 빈 응답 재시도: 1차 시도의 부분 스트림을 폐기해 "앞부분이 두 번 나오는" 버퍼 오염을 막는다.
            self._buffer = ""
        if phase.startswith("think:"):
            # Only the status line: a label for each would fill the scrollback. Plain output stays silent, the heartbeat is its sign of life.
            if self._rich:
                self._status = _format_phase(phase)
                self._render()
            return
        label = _format_phase(phase)
        self._status = label
        self._phase_status = label
        if self._rich:
            # Through the console that owns the region. A second one would lose track of the cursor.
            self._console.print(label, style="dim italic")
            self._render()
        else:
            if phase.startswith("retry:") and self._buffer_shown:       # what was printed cannot be taken back, so say that it does not count
                sys.stdout.write("\n[koda: 위의 답은 버리고 다시 씁니다]\n")
                sys.stdout.flush()
                self._buffer_shown = False
            prefix = "\n\n" if phase in _PHASE else "  "
            sys.stderr.write(f"{prefix}{label}\n")
            sys.stderr.flush()

    def finalize(self, answer: str | None = None):
        """Closes the region and prints its text for good, or the answer in its place. Also before a question, which a region as tall as the window would push off the screen. What is written later opens a new one."""
        text, self._buffer = answer if answer and answer.strip() else self._buffer, ""
        if self._live:
            self._live.update("")       # stop() draws the last frame once more in full length, and what scrolls off the window with it cannot be taken back
            self._live.stop()
            self._live = None
        if self._rich and text.strip():
            self._console.print(self._Markdown(text))

    def _render(self):
        """Draws the text so far. The status below it is a Text of its own, because Markdown does not read Rich's markup."""
        md = self._Markdown(self._buffer)
        view = self._Group(md, self._Text(self._status, style="dim italic")) if self._status else md
        if self._live is None:      # transient: closing it takes the last frame off the screen
            self._live = self._Live(console=self._console, transient=True, auto_refresh=False)
            self._live.start()
        self._live.update(view)
        self._live.refresh()
        self._char_since_flush = 0
        self._last_flush = time.monotonic()


class TerminalAsk:
    """Approval questions on the terminal: y once, a or s for the session, anything else is a no."""

    asking = False
    renderer: MarkdownStreamRenderer | None = None      # writes on the same terminal

    def __call__(self, name, args, offers, stop):
        self.asking = True
        try:
            if self.renderer:
                self.renderer.finalize()
            return self._question(name, args, offers, stop)
        finally:
            self.asking = False

    def _question(self, name, args, offers, stop):
        scopes = dict(zip("as", offers))
        choices = ["y 이번 한 번", *(f"{key} 이번 세션 동안 {scope.label} 허용" for key, scope in scopes.items()), "Enter 거부"]
        self._forget_typed()
        sys.stderr.write(f"\n[승인 필요] {name}\n{preview(name, args)}\n  {' · '.join(choices)}: ")
        sys.stderr.flush()
        answer = self._read(stop).strip().lower()
        return True if answer in ("y", "yes") else scopes.get(answer, False)

    @staticmethod
    def _forget_typed() -> None:
        """What was typed before the question appeared does not answer it."""
        try:
            import termios
        except ImportError:
            return
        try:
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


def _run_turn(turn: SessionTurn, ws: Workspace, approver, ask: TerminalAsk, failed: str, **mcp) -> tuple[dict | None, bool]:
    """A turn from its request to the session, with the answer on the screen: (result, whether the user stopped it). None when it broke off; what it had written and done until then is kept all the same."""
    try:
        with MarkdownStreamRenderer(use_rich=_use_rich_renderer()) as renderer:
            ask.renderer = renderer
            result = asyncio.run(_run_with_heartbeat(
                run_task(turn.task, ws, approver, renderer.on_token, renderer.on_phase, **mcp, **turn.inputs()),
                renderer.on_phase, approver,
            ))
            with _undisturbed():
                renderer.finalize(result["final"])
    except SessionBusy as e:        # nothing of this turn has happened, and the record belongs to the koda that is at work
        _err(f"\n{e}")
        return None, False
    except (Exception, KeyboardInterrupt) as e:
        stopped = isinstance(e, KeyboardInterrupt)
        with _undisturbed():
            _err("\n중단됨" if stopped else f"\n{failed}: {explain(e, load_model_settings())}")
            try:
                did = turn.interrupted("사용자가 중단함" if stopped else f"오류로 끝남: {type(e).__name__}")
            except OSError as full:         # the disk may be why the turn broke off
                did = turn.log.digest()
                _err(f"세션에 기록하지 못했습니다: {full}")
            if did:
                _err(f"그때까지 한 일: {did}")
        return None, stopped
    with _undisturbed():
        turn.finish(result)
    return result, bool(result.get("stopped"))


def _cmd_run(args) -> int:
    if (rc := _preflight_config(need_server=True)) is not None:
        return rc
    ws = Workspace(args.workspace)
    if (session := open_session(ws, args.resume, args.go_on)) is None:
        return 2
    ask = TerminalAsk()
    approver = _auto_approver if args.yolo else SessionApprover(ask, ws.root)
    mcps_dir = None if args.no_mcp else mcp_dirs(ws.root, args.mcps_dir)
    result, stopped = _run_turn(SessionTurn(session, printable(args.task)), ws, approver, ask, "실행 실패", mcps_dir=mcps_dir)
    if result is None:
        if session.turns:
            _err(f"이어서 하려면: koda run --resume {session.id} \"계속\"  또는  koda chat --resume {session.id}")
        return 130 if stopped else 2
    verdict = result.get("verdict")
    print(f"\n\n--- 세션 {session.id}{f' | verdict: {verdict}' if verdict else ''} ---")
    if result.get("verify_detail"):
        print(f"판정 근거: {result['verify_detail']}")
    if result.get("trace_url"):
        print(f"langfuse trace: {result['trace_url']}")
    if result.get("empty_final"):  # 빈 final 은 verdict 유무와 무관하게 실패다
        print(f"실행 실패: empty_final ({result.get('empty_reason') or 'unknown'})", file=sys.stderr)
        return 1
    return {None: 0, "": 0, "pass": 0, "unverified": _UNVERIFIED}.get(verdict, 1)


def _err(msg: str) -> None:
    sys.stderr.write(msg + "\n")
    sys.stderr.flush()


def _preflight_config(need_server: bool = False) -> int | None:
    """쓸 수 있는 엔드포인트가 하나도 없으면 첫 호출의 401/연결 오류 대신 안내를 낸다. 정상이면 None. 로컬 서버가 꺼져 있으면 알리고, need_server 면 끝낸다(대화형은 나중에 서버를 켤 수 있다)."""
    from pydantic import ValidationError
    from .llm import probe, select_provider
    try:
        settings = load_model_settings()
    except ValidationError as e:
        _err(f"설정값이 잘못됐습니다: {e}")
        return 2
    provider, _reason = select_provider(settings)
    if provider == "openai" and not settings.openai_api_key:
        key_env = "DEEPSEEK_API_KEY" if settings.provider_name == "deepseek" else "OPENAI_API_KEY"
        _err(f"API 키가 없습니다. 모델 '{settings.openai_model}' ({settings.provider_name}, {settings.openai_base_url}) 에 쓸 키를 넘기세요:")
        _err(f"  export {key_env}=...")
        _err("  # 모델 전환은 MODEL=gpt-5 / MODEL=deepseek-v4-flash 처럼 모델명만 바꾸면 된다 (base_url·파라미터는 자동)")
        _err(f"  # 로컬 llama.cpp 를 쓰려면: PRIMARY=local LOCAL_OPENAI_BASE_URL=... (현재 {settings.local_base_url} 미응답)")
        return 2
    if provider == "local" and not probe(settings.local_base_url, settings.local_api_key).up:
        _err(f"로컬 모델 서버가 응답하지 않습니다: {settings.local_base_url}")
        _err("  서버를 켜거나 LOCAL_OPENAI_BASE_URL 을 확인하세요. 클라우드 모델로 자동 전환하려면 FALLBACK_ENABLED=true 를 설정합니다.")
        return 2 if need_server else None
    return None


def _deny_approver(name, args) -> bool:
    """비대화형 입력에서 승인 질문은 불가 — stdin 을 읽으면 다음 작업 줄을 승인 답변으로 삼킨다. --yolo 없인 안전하게 거부한다."""
    _err(f"[승인 거부] 비대화형 모드에서 --yolo 없이 위험 도구 '{name}' 는 실행하지 않습니다.")
    return False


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
            sys.stderr.write("되돌릴까요? (y/N): ")
            sys.stderr.flush()
            if sys.stdin.readline().strip().lower() not in ("y", "yes"):
                _err("그대로 둡니다.")
                return
        restored, skipped = undo.run()
    except SessionBusy as e:
        _err(str(e))
        return
    except OSError as e:
        restored, skipped = [], []
        _err(f"되돌릴 수 없는 턴입니다 ({task}): {e}")
    if restored:
        _err(f"되돌림 ({task}): {', '.join(restored)}" + (f"\n되돌리기 직전의 파일은 {undo.aside} 에 있습니다." if undo.aside else ""))
    if skipped:
        _err(f"그대로 둔 파일 (이 턴이 바꾼 것이 아니거나, 그 뒤에 또 바뀌었거나, 기록이 없음): {', '.join(skipped[:20])}")
    if not restored:
        _err("되돌린 파일이 없습니다. 이 턴을 건너뛰고 그 앞 턴을 되돌리려면 /undo skip")


def _cmd_chat(args) -> int:
    """멀티턴 REPL. stdin 이 tty 가 아니면 줄 단위 배치 실행(파이프 검증 경로)."""
    if (rc := _preflight_config()) is not None:
        return rc
    ws = Workspace(args.workspace)
    ask = TerminalAsk()
    if args.yolo:
        approver = _auto_approver
    elif sys.stdin.isatty():
        approver = SessionApprover(ask, ws.root)
    else:
        approver = _deny_approver
    memory = Memory(ws.root)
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
        _err("명령: /undo /compact /remember [user|project] <내용> /memory /exit  (Ctrl-C 답변 중단, Ctrl-D 종료)")

    code = 0
    while True:
        if interactive:
            sys.stderr.write("\n» ")
            sys.stderr.flush()
        try:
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
            except ValueError as e:
                _err(f"기억하지 못했습니다: {e}")
            continue
        if line == "/memory":
            _err(memory.read() or "(비어 있음)")
            continue

        if line == "/undo" or line.startswith("/undo "):
            with _undisturbed():
                _undo(session, line[len("/undo"):].strip())
            continue
        if line == "/compact":
            try:
                before, after = asyncio.run(compact(session, ws, mcp_tools=mcp_tools))
                _err(f"문맥 압축: 약 {before:,} → {after:,} 토큰")
            except (Exception, KeyboardInterrupt) as e:
                _err(f"문맥 압축을 끝내지 못했습니다({type(e).__name__}). 대화는 그대로입니다.")
            continue

        result, stopped = _run_turn(SessionTurn(session, line), ws, approver, ask, "턴 실패", mcp_tools=mcp_tools)
        if result:
            if verdict := result.get("verdict"):
                _err(f"\n--- verdict: {verdict} ---")
            if result.get("empty_final"):
                _err(f"(빈 응답, 재시도 권장. 사유: {result.get('empty_reason') or 'unknown'})")
        if stopped and not interactive:     # the rest of a batch was written for a run that went well
            _err("남은 요청은 실행하지 않습니다.")
            code = 130
            break

    if interactive and len(session.turns) > max(opened_with, session.reviewed):
        _err("다음 세션에 남길 것이 있는지 보는 중… (Ctrl-C 로 건너뛰기)")
        try:
            for scope, note in asyncio.run(asyncio.wait_for(review_session(session, memory), 30)):
                _err(f"  + 기억({scope}): {note}")
            session.save()
        except (Exception, KeyboardInterrupt):
            _err("  건너뜀")
    if session.turns:       # saved after every turn. Once more could take back what another window has added since
        _err(f"세션 저장됨: {session.id}  (재개: koda chat --resume {session.id})")
    return code


def _cmd_tui(args) -> int:
    """Textual TUI. lazy import — textual(extra: tui) 미설치 환경에서 run/chat 경로는 영향받지 않는다."""
    try:
        from .tui.app import run_tui
    except ModuleNotFoundError as e:
        if (e.name or "").split(".")[0] == "textual":
            _err('textual 미설치 — TUI extra 로 설치: uv tool install "koda[tui]"  (개발: uv sync --extra tui)')
            return 2
        raise
    if (rc := _preflight_config()) is not None:
        return rc
    return run_tui(args)


def main(argv=None) -> int:
    # chat/tui 및 bare `koda` 가 공유하는 사람용 옵션. top-level 에도 얹어 `koda --yolo` 처럼 서브커맨드 없이 쓸 수 있게 한다.
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--workspace", default=".")
    common.add_argument("--yolo", action="store_true", help="위험 도구 자동 승인")
    common.add_argument("--resume", metavar="SESSION_ID", help="저장된 세션 재개")
    common.add_argument("-c", "--continue", dest="go_on", action="store_true", help="이 폴더에서 마지막으로 쓴 세션 재개")
    common.add_argument("--mcps-dir", default=None,
                        help="프로젝트 MCP 설정 폴더 (기본: <workspace>/mcps). 전역 ~/.koda/mcps 는 항상 함께 읽는다")
    common.add_argument("--no-mcp", action="store_true", help="외부 MCP 로드 생략(로컬만, 빠름)")

    # 서브커맨드 없이 `koda [옵션]` 만 실행하면 TUI 로 진입한다 (사람용 기본 진입점).
    p = argparse.ArgumentParser(prog="koda", parents=[common],
                                description="로컬 LLM 기반 coding-agent koda")
    p.set_defaults(func=_cmd_tui)
    sub = p.add_subparsers(dest="cmd")

    pr = sub.add_parser("run", help="작업 실행 (답변 스트리밍, 단계 표시, langfuse 추적)")
    pr.add_argument("task")
    pr.add_argument("--workspace", default=".")
    pr.add_argument("--yolo", action="store_true", help="위험 도구 자동 승인")
    pr.add_argument("--resume", metavar="SESSION_ID", help="저장된 세션에서 이어서 실행")
    pr.add_argument("-c", "--continue", dest="go_on", action="store_true", help="이 폴더에서 마지막으로 쓴 세션에서 이어서 실행")
    pr.add_argument("--mcps-dir", default=None,
                    help="프로젝트 MCP 설정 폴더 (기본: <workspace>/mcps). 전역 ~/.koda/mcps 는 항상 함께 읽는다")
    pr.add_argument("--no-mcp", action="store_true", help="외부 MCP 로드 생략(로컬만, 빠름)")
    pr.set_defaults(func=_cmd_run)

    pc = sub.add_parser("chat", parents=[common], help="멀티턴 대화 REPL (세션 저장/재개, 영구 메모리)")
    pc.set_defaults(func=_cmd_chat)

    pt = sub.add_parser("tui", parents=[common], help='Textual TUI 조종석 (사람용 · extra 필요: uv tool install "koda[tui]")')
    pt.set_defaults(func=_cmd_tui)

    from .mcpcli import register as _register_mcp
    _register_mcp(sub)

    # `koda mcp add [이름] -- npx pkg …` 의 `--` 뒤는 통째로 실행 명령이다. argparse 가 첫 토큰을
    # 위치인자로 삼지 않도록 파싱 전에 잘라 둔다(claude·codex 와 같은 문법).
    raw = list(sys.argv[1:] if argv is None else argv)
    after: list[str] = []
    if "--" in raw:
        i = raw.index("--")
        raw, after = raw[:i], raw[i + 1:]
    args = p.parse_args(raw)
    if after:
        args.command = after
    if hasattr(sys.stdin, "reconfigure"):       # half a character, as Backspace leaves it on some terminals, is no reason to end
        sys.stdin.reconfigure(errors="replace")
    try:
        return args.func(args)
    except KeyboardInterrupt:
        _err("\n중단됨")
        return 130
    finally:
        close_mcp()   # 실행기 스레드가 살아 있을 때 세션(stdio 서버 프로세스)을 닫는다
