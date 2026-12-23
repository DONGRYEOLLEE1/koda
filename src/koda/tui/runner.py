from __future__ import annotations

import asyncio
import threading
import time

from ..agents import run_task, summarize_history
from ..approvals import SessionApprover
from ..cli import _auto_approver
from ..llm import explain
from ..session_turn import SessionTurn
from .model import (
    ApprovalExpired,
    ApprovalRequest,
    CompactDone,
    MemorySaved,
    PhaseEvent,
    TokenChunk,
    TurnCancelled,
    TurnDone,
    TurnFailed,
    UndoDone,
)
from .tool_handler import ToolActivityHandler

APPROVAL_TIMEOUT_S = 600.0  # modal 무응답은 deny — 위험 도구가 무기한 대기하지 않는다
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
    """Asks in the TUI. Called in a thread of the turn, where it waits for the answer from the UI. No answer in time is a no."""

    def __init__(self, post, timeout: float = APPROVAL_TIMEOUT_S):
        self._post = post  # runner.post (thread-safe, 세션 표시를 붙인다)
        self._timeout = timeout
        self._resolve = None

    def __call__(self, name, args, offers=()):
        answered, box = threading.Event(), []

        def resolve(answer) -> None:
            box.append(answer)
            answered.set()

        self._resolve = resolve
        request = ApprovalRequest(name, args, resolve, offers)
        self._post(request)
        if not answered.wait(self._timeout):
            self._post(ApprovalExpired(request))
        return box[0] if box else False

    def cancel(self) -> None:
        if self._resolve:
            self._resolve(False)


class TuiTurnRunner:
    """세션 하나의 턴 파이프라인(실행 → 히스토리 반영 → 압축 → 저장). 세션마다 하나씩 두어 서로 다른 세션이 동시에 돌 수 있다."""

    def __init__(self, app, ws, session, memory, auto_yes: bool,
                 run_task_fn=None, approval_timeout: float = APPROVAL_TIMEOUT_S):
        self._app = app
        self._ws = ws
        self.session = session
        self.memory = memory
        self._turn_loop: asyncio.AbstractEventLoop | None = None   # 진행 중인 턴의 루프·태스크. cancel_turn 이 밖에서 끊는다
        self._turn_task: asyncio.Task | None = None
        self._run_task = run_task_fn or run_task
        self.approver = _auto_approver if auto_yes else SessionApprover(ApprovalBridge(self.post, approval_timeout), ws.root)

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
        post = self.post
        turn = SessionTurn(self.session, task)
        result, stopped = None, False
        try:
            with asyncio.Runner() as runner:
                result = self._run(runner, self._run_task(
                    task, self._ws, self.approver,
                    lambda t: post(TokenChunk(t)),
                    lambda p: post(PhaseEvent(p)),
                    mcp_tools=self.mcp_tools,
                    mcps_dir=None,  # MCP 는 세션당 1회 사전 로드 (AC 10)
                    # 툴 가시화: langfuse 와 동일한 config.callbacks 채널로만 관측(실행 로직 무변경).
                    extra_callbacks=[ToolActivityHandler(post)],
                    settings=self.settings,
                    **turn.inputs(),
                ), lambda p: post(PhaseEvent(p)))
                if turn.finish(result) and not result.get("empty_final"):
                    # Cancellable like the turn itself: leaving koda must not wait for this model call.
                    self._run(runner, turn.afterwards(
                        self.memory, result, self.settings, self._app._ctx_budget,
                        lambda kind, note: post(MemorySaved(kind, note)), lambda text: post(PhaseEvent(text))), lambda p: None)
        except asyncio.CancelledError:
            if result is None:
                post(TurnCancelled(self._keep(turn, "사용자가 중단함")))
                return
            stopped = True          # the answer is stored, only the work after it ended early
        except Exception as e:      # 예외가 thread worker 를 뚫으면 exit_on_error 로 앱이 통째로 죽는다
            if result is None:
                post(TurnFailed(explain(e, self.settings), self._keep(turn, f"오류로 끝남: {type(e).__name__}")))
            else:                   # the work is done, so the request must not come back to be sent again
                post(TurnFailed(f"답은 나왔지만 세션에 저장하지 못했습니다({type(e).__name__}: {e})", turn.log.digest() or "답변"))
            return
        post(TurnDone(result, turns=len(self.session.turns), stopped=stopped))

    @staticmethod
    def _keep(turn: SessionTurn, why: str) -> str:
        try:
            return turn.interrupted(why)
        except Exception:       # saving failed; the turn still has to end on the screen
            return turn.log.digest()

    def undo(self, undo) -> None:
        try:
            restored, _ = undo.run()
        except Exception as e:
            self.post(UndoDone(f"되돌리지 못했습니다: {e}", ok=False))
            return
        self.post(UndoDone(f"파일 {len(restored)}개를 되돌렸습니다."))

    def save_session(self) -> bool:
        """이력이 있으면 세션을 저장한다. 저장했으면 True."""
        if not self.session.history:
            return False
        self.session.save()
        return True

    def compact_now(self) -> None:
        """/compact: 현재 세션 이력을 요약 압축한다(최근 턴 유지). 임계값과 무관하게 수동으로 트리거한다."""
        post = self.post
        old = self.session.old_messages()
        if not old:
            post(CompactDone("압축할 오래된 이력이 없습니다 (최근 대화만 있음)."))
            return
        before = len(self.session.history)
        try:
            with asyncio.Runner() as runner:
                summary, new_title = self._run(runner, summarize_history(old, self.settings), lambda p: None)
            self.session.apply_compaction(summary)
            if new_title and not self.session.title_manual:
                self.session.title = new_title
            self.session.save()
        except asyncio.CancelledError:
            post(CompactDone("압축을 중단했습니다. 이력은 그대로입니다.", stopped=True))
            return
        except Exception as e:
            post(CompactDone(f"압축 실패({type(e).__name__}): {e}"))
            return
        post(CompactDone(f"문맥 압축 완료 — 이전 메시지 {len(old)}개를 요약으로 치환 (히스토리 {before}→{len(self.session.history)})."))
