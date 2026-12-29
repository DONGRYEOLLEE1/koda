from __future__ import annotations

import asyncio
import threading
from functools import partial

from ..agent import compact, review_session, run_task
from ..approvals import SessionApprover
from ..cli import _auto_approver
from ..gitinfo import git_ref
from ..llm import explain
from ..session import SessionBusy
from ..session_turn import SessionTurn
from ..tools.undo import few, places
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
    UserQuestion,
)
from .tool_handler import ToolActivityHandler

def _cancel(work: tuple | None) -> bool:
    """Ends work that goes on in the loop of another thread. False when there is none."""
    if work is None:
        return False
    loop, task = work
    try:
        loop.call_soon_threadsafe(task.cancel)
    except RuntimeError:        # it ended this very moment
        return False
    return True


class _Bridge:
    """Asks in the TUI. Called in a thread of the turn, where it waits for the answer from the UI."""

    def __init__(self, post):
        self._post = post
        self._resolve = None

    def _ask(self, message, *what):
        answered, box = threading.Event(), []

        def resolve(answer) -> None:
            box.append(answer)
            answered.set()

        self._resolve = resolve
        self._post(message(*what, resolve))
        answered.wait()         # somebody who is away has not said no, so the work waits for them
        return box[0]

    def cancel(self) -> None:
        if self._resolve:
            self._resolve(False)


class ApprovalBridge(_Bridge):
    def __call__(self, name, args, offers, stop, why=""):
        return self._ask(lambda resolve: ApprovalRequest(name, args, resolve, offers, why))


class QuestionBridge(_Bridge):
    """See tools/ask.py."""

    def __call__(self, question, options):
        return self._ask(partial(UserQuestion, question, options))


class TuiTurnRunner:
    """Plays the turns of one session. Each session has its own, so that several can be at work side by side."""

    def __init__(self, app, ws, session, memory, auto_yes: bool, run_task_fn=None):
        self._app = app
        self._ws = ws
        self.session = session
        self.memory = memory
        self._turn: tuple | None = None         # (loop, task) of the turn that runs
        self._review: tuple | None = None       # ... and of the review
        self._run_task = run_task_fn or run_task
        self.queue: list[str] = []      # sent while a turn runs. The agent takes it at its next step; what comes too late starts the next turn
        self._taking = threading.Lock()
        self.unsaved = False            # whether a turn could not be written when it ended
        self.approver = _auto_approver if auto_yes else SessionApprover(ApprovalBridge(self.post), ws.root)
        self.ask = QuestionBridge(self.post)
        self.leaving = False

    # These belong to the app: /model and /mcp hold for all sessions.
    @property
    def settings(self):
        return self._app._settings

    @property
    def mcp_tools(self) -> list:
        return self._app._mcp_tools

    def post(self, msg) -> None:
        """From a worker to the screen, with the name of the session."""
        msg.session_id = self.session.id
        if self._app.is_running:        # while koda closes there is no place left where it could be shown
            self._app.post_message(msg)

    def cancel_turn(self) -> bool:
        """False when none runs."""
        return _cancel(self._turn)

    def leave(self) -> None:
        """koda closes, and nothing goes on working while the window is taken apart."""
        self.leaving = True
        self.cancel_turn()

    def cancel_review(self) -> None:
        _cancel(self._review)

    async def _within_reach(self, coroutine):
        """Runs a coroutine so that cancel_turn can end it."""
        self._turn = asyncio.get_running_loop(), asyncio.current_task()
        if self.leaving:        # between the request and this line
            asyncio.current_task().cancel()
        try:
            return await coroutine
        finally:
            self._turn = None

    # --- what a worker runs in a thread of its own ---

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
            result = asyncio.run(self._within_reach(self._run_task(
                task, self._ws, self.approver,
                lambda t: post(TokenChunk(t)),
                lambda p: post(PhaseEvent(p)),
                mcp_tools=self.mcp_tools,       # loaded once for all sessions
                inbox=self._taken,
                ask=self.ask,
                extra_callbacks=[ToolActivityHandler(post)],
                settings=self.settings,
                **turn.begin(),
            )))
            self.session.branch = git_ref(self._ws.root)         # the work may have changed it, and so may the user
            if turn.finish(result):
                self.unsaved = False
        except asyncio.CancelledError:
            left = self._unanswered(task)
            post(TurnCancelled(self._keep(turn, "사용자가 중단함"), left))
            return
        except Exception as e:      # one that left the worker would end the app
            if result is None:
                left = self._unanswered(task)
                post(TurnFailed(explain(e, self.settings), self._keep(turn, f"오류로 끝남: {type(e).__name__}"), left))
            else:                   # the work is done, so the request must not come back to be sent again
                self.unsaved = True
                post(TurnFailed(f"답은 나왔지만 세션에 저장하지 못했습니다({type(e).__name__}: {e})", turn.log.digest() or "답변"))
            return
        post(TurnDone(result))

    def _unanswered(self, task: str) -> list[str]:
        """What the user has asked for since the agent's last answer, when the turn breaks off. Words sent during the work stand in the transcript too."""
        entries, start = self.session.transcript.entries, self.session.transcript.unfinished
        if start < 0 or entries[start].data["text"] != task:       # it broke off before the agent had the request
            return [task]

        asked: list[str] = []
        for i, e in enumerate(entries[start:], start):
            if e.kind == "user":
                asked.append(e.data["text"])
            elif e.kind == "ai" and not e.data["calls"] and self.session.transcript.counts(e):
                asked = []
        return asked

    def _keep(self, turn: SessionTurn, why: str) -> str:
        try:
            self.session.branch = git_ref(self._ws.root)
            return turn.interrupted(why, self.leaving)
        except Exception:       # the turn still has to end on the screen
            self.unsaved = True
            return turn.log.digest()

    def review(self) -> None:
        """What later sessions should know of this one. Given up without a word when the user goes on or something fails."""
        async def main():
            self._review = asyncio.get_running_loop(), asyncio.current_task()
            return await review_session(self.session, self.memory, self.settings)

        try:
            for _, note in asyncio.run(main()):
                self.post(MemorySaved(note))
            self.session.save()
        except (asyncio.CancelledError, Exception):
            pass
        finally:
            self._review = None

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

    def undo(self, undo, others: bool) -> None:
        try:
            restored, left = undo.run(others)
        except Exception as e:
            self.post(UndoDone(f"되돌리지 못했습니다: {e}", ok=False))
            return
        said = f"파일 {len(restored)}개를 되돌렸습니다."
        if undo.aside:
            said += f" 되돌리기 직전의 파일은 {undo.aside} 에 있습니다."
        if left:
            said += f"\n그대로 둔 파일: {few(places(left))}"
        self.post(UndoDone(said))

    def save_again(self) -> None:
        """One more try when koda closes. A session that was only open is not written: another window may have added to it."""
        if self.unsaved:
            try:
                self.session.save()
                self.unsaved = False
            except (OSError, SessionBusy):
                pass

    def compact_now(self) -> None:
        """/compact: a summary takes the place of everything but the last answer."""
        post = self.post
        try:
            before, after = asyncio.run(self._within_reach(compact(self.session, self._ws, self.settings, self.mcp_tools)))
        except asyncio.CancelledError:
            post(CompactDone("압축을 중단했습니다. 대화는 그대로입니다."))
            return
        except SessionBusy as e:
            post(CompactDone(str(e)))
            return
        except Exception as e:
            post(CompactDone(f"압축 실패({type(e).__name__}): {e}"))
            return
        if after < before:
            post(CompactDone(f"문맥 압축 완료: 약 {before:,} → {after:,} 토큰"))
        else:
            post(CompactDone("압축할 만큼 오래된 내용이 없습니다."))
