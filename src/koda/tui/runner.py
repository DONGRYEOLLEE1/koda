from __future__ import annotations

import asyncio
import threading
import time

from ..agent import compact, review_session, run_task
from ..approvals import SessionApprover
from ..cli import _auto_approver
from ..gitinfo import git_ref
from ..llm import explain
from ..notes import MEMOS
from ..session import SessionBusy
from ..session_turn import SessionTurn
from .model import (
    ApprovalRequest,
    CompactDone,
    Delivered,
    MemorySaved,
    PhaseEvent,
    TokenChunk,
    TurnCancelled,
    TurnDone,
    TurnFailed,
    UndoDone,
)
from .tool_handler import ToolActivityHandler

HEARTBEAT_S = 30.0


async def _heartbeat(task: asyncio.Task, on_phase, interval: float = HEARTBEAT_S):
    """장시간 무출력 생성 중에도 살아있음을 표시한다. task 가 취소되면 CancelledError 가 그대로 올라온다."""
    start = time.monotonic()
    while True:
        done, _ = await asyncio.wait({task}, timeout=interval)
        if done:
            return task.result()
        on_phase(f"heartbeat:{int(time.monotonic() - start)}s")


class ApprovalBridge:
    """Asks in the TUI. Called in a thread of the turn, where it waits for the answer from the UI."""

    def __init__(self, post):
        self._post = post  # runner.post (thread-safe, 세션 표시를 붙인다)
        self._resolve = None

    def __call__(self, name, args, offers, stop):
        answered, box = threading.Event(), []

        def resolve(answer) -> None:
            box.append(answer)
            answered.set()

        self._resolve = resolve
        self._post(ApprovalRequest(name, args, resolve, offers))
        answered.wait()         # somebody who is away has not said no, so the work waits for them
        return box[0]

    def cancel(self) -> None:
        if self._resolve:
            self._resolve(False)


class TuiTurnRunner:
    """세션 하나의 턴 파이프라인(실행 → 히스토리 반영 → 압축 → 저장). 세션마다 하나씩 두어 서로 다른 세션이 동시에 돌 수 있다."""

    def __init__(self, app, ws, session, memory, auto_yes: bool,
                 run_task_fn=None):
        self._app = app
        self._ws = ws
        self.session = session
        self.memory = memory
        self._turn_loop: asyncio.AbstractEventLoop | None = None   # 진행 중인 턴의 루프·태스크. cancel_turn 이 밖에서 끊는다
        self._turn_task: asyncio.Task | None = None
        self._review: tuple | None = None       # (loop, task) of a running review
        self._run_task = run_task_fn or run_task
        self.queue: list[str] = []      # sent while a turn runs. The agent takes it at its next step; what comes too late starts the next turn
        self._taking = threading.Lock()
        self.unsaved = False            # whether a turn could not be written when it ended
        self.approver = _auto_approver if auto_yes else SessionApprover(ApprovalBridge(self.post), ws.root)

    # 모델 설정과 MCP 도구는 세션이 아니라 앱의 것이다 — /model·/mcp 변경이 모든 세션에 같이 적용된다.
    @property
    def settings(self):
        return self._app._settings

    @settings.setter
    def settings(self, value) -> None:
        self._app._settings = value

    @property
    def mcp_tools(self) -> list:
        return self._app._mcp_tools

    @mcp_tools.setter
    def mcp_tools(self, value: list) -> None:
        self._app._mcp_tools = value

    def post(self, msg) -> None:
        """worker → UI 메시지. 어느 세션의 이벤트인지 표시해 동시 실행에서도 화면이 섞이지 않게 한다."""
        msg.session_id = self.session.id
        if self._app.is_running:        # while koda closes there is no place left where it could be shown
            self._app.post_message(msg)

    # --- 아래 메서드들은 worker thread 진입점: run_worker(..., thread=True) 로만 호출 ---

    def cancel_turn(self) -> bool:
        """진행 중인 턴을 취소한다(UI 스레드에서 호출). 턴이 없으면 False."""
        loop, task = self._turn_loop, self._turn_task
        if loop is None or task is None:
            return False
        try:
            loop.call_soon_threadsafe(task.cancel)
        except RuntimeError:        # the turn ended this very moment
            return False
        return True

    def _run(self, runner: asyncio.Runner, coroutine, on_phase):
        """Run a step of the turn so that cancel_turn can end it."""
        self._turn_loop = runner.get_loop()
        self._turn_task = self._turn_loop.create_task(coroutine)
        try:
            return runner.run(_heartbeat(self._turn_task, on_phase))
        finally:
            self._turn_loop = self._turn_task = None

    def run_turn(self, task: str) -> None:
        try:
            with self.session.working():        # until it is stored. In between another window would take it for one that was cut off
                self._play(task)
        except SessionBusy as e:        # nothing of this turn has happened, and the record belongs to the koda that is at work
            self.post(TurnFailed(str(e), "", [task]))
        except OSError as e:
            self.post(TurnFailed(f"세션을 저장할 곳에 쓸 수 없습니다: {e}", "", [task]))

    def _play(self, task: str) -> None:
        post = self.post
        turn = SessionTurn(self.session, task)
        result = None
        try:
            with asyncio.Runner() as runner:
                result = self._run(runner, self._run_task(
                    task, self._ws, self.approver,
                    lambda t: post(TokenChunk(t)),
                    lambda p: post(PhaseEvent(p)),
                    mcp_tools=self.mcp_tools,       # loaded once for all sessions
                    inbox=self._taken,
                    # 툴 가시화: langfuse 와 동일한 config.callbacks 채널로만 관측(실행 로직 무변경).
                    extra_callbacks=[ToolActivityHandler(post)],
                    settings=self.settings,
                    **turn.inputs(),
                ), lambda p: post(PhaseEvent(p)))
                self.session.branch = git_ref(self._ws.root)[0]         # the work may have changed it, and so may the user
                if turn.finish(result):
                    self.unsaved = False
        except asyncio.CancelledError:
            left = self._unanswered(task)
            post(TurnCancelled(self._keep(turn, "사용자가 중단함"), left))
            return
        except Exception as e:      # 예외가 thread worker 를 뚫으면 exit_on_error 로 앱이 통째로 죽는다
            if result is None:
                left = self._unanswered(task)
                post(TurnFailed(explain(e, self.settings), self._keep(turn, f"오류로 끝남: {type(e).__name__}"), left))
            else:                   # the work is done, so the request must not come back to be sent again
                self.unsaved = True
                post(TurnFailed(f"답은 나왔지만 세션에 저장하지 못했습니다({type(e).__name__}: {e})", turn.log.digest() or "답변"))
            return
        post(TurnDone(result, turns=len(self.session.turns)))

    def _unanswered(self, task: str) -> list[str]:
        """What the user has asked for since the agent's last answer, when the turn breaks off. The transcript knows: words sent during the work stand in it too, and so does whether an answer came before or after them."""
        entries, start = self.session.transcript.entries, self.session.transcript.unfinished
        if start < 0 or entries[start].data["text"] != task:       # it broke off before the agent had the request
            return [task]

        def note(i: int) -> str:
            return entries[i].data["note"] if 0 <= i < len(entries) and entries[i].kind == "note" else ""

        asked: list[str] = []
        for i, e in enumerate(entries[start:], start):
            if e.kind == "user":
                asked.append(e.data["text"])
            elif e.kind == "ai" and not e.data["calls"] and note(i - 1) not in MEMOS and note(i + 1) not in ("cut", "no_work", "language", "job", "leave", "todo", "given_up"):      # no memo, and nothing that was cut short or that koda has taken back
                asked = []
        return asked

    def _keep(self, turn: SessionTurn, why: str) -> str:
        try:
            self.session.branch = git_ref(self._ws.root)[0]
            return turn.interrupted(why)
        except Exception:       # the turn still has to end on the screen
            self.unsaved = True
            return turn.log.digest()

    def review(self) -> None:
        """What later sessions should know of this one. Worker thread; given up without a word when the user goes on or something fails."""
        async def main():
            self._review = asyncio.get_running_loop(), asyncio.current_task()
            return await review_session(self.session, self.memory, self.settings)

        try:
            for scope, note in asyncio.run(main()):
                self.post(MemorySaved(scope, note))
            self.session.save()
        except (asyncio.CancelledError, Exception):
            pass
        finally:
            self._review = None

    def cancel_review(self) -> None:
        if review := self._review:
            loop, task = review
            try:
                loop.call_soon_threadsafe(task.cancel)
            except RuntimeError:
                pass

    def take(self) -> list[str]:
        """What waits goes to whoever asks first: the agent between two steps, or the prompt when the user has pressed Ctrl+C."""
        texts = []
        with self._taking:
            while self.queue:
                texts.append(self.queue.pop(0))
        return texts

    def _taken(self) -> list[str]:
        """What the user has sent since the last look. Called by the agent, in the thread of the turn."""
        if texts := self.take():
            self.post(Delivered(texts))
        return texts

    def undo(self, undo) -> None:
        try:
            restored, _ = undo.run()
        except Exception as e:
            self.post(UndoDone(f"되돌리지 못했습니다: {e}", ok=False))
            return
        self.post(UndoDone(f"파일 {len(restored)}개를 되돌렸습니다." + (f" 되돌리기 직전의 파일은 {undo.aside} 에 있습니다." if undo.aside else "")))

    def save_again(self) -> None:
        """One more try when koda closes. Everything else was saved when it happened, and writing a session that was only open would take back what another window has added to it."""
        if self.unsaved:
            try:
                self.session.save()
                self.unsaved = False
            except OSError:
                pass

    def compact_now(self) -> None:
        """/compact: 최근 단계만 남기고 앞부분을 기록으로 바꾼다. 창이 차기 전에 사용자가 직접 부르는 길이다."""
        post = self.post
        try:
            with asyncio.Runner() as runner:
                before, after = self._run(runner, compact(self.session, self._ws, self.settings, self.mcp_tools), lambda p: None)
        except asyncio.CancelledError:
            post(CompactDone("압축을 중단했습니다. 대화는 그대로입니다."))
            return
        except SessionBusy as e:
            post(CompactDone(str(e)))
            return
        except Exception as e:
            post(CompactDone(f"압축 실패({type(e).__name__}): {e}"))
            return
        post(CompactDone(f"문맥 압축 완료: 약 {before:,} → {after:,} 토큰" if after < before else "압축할 만큼 오래된 내용이 없습니다."))
