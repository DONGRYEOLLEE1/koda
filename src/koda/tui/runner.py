from __future__ import annotations

import asyncio
import os
import threading
from concurrent.futures import Future
from functools import partial

from ..agent import compact, review_session, run_task
from ..approvals import Grants, SessionApprover
from ..cli import _auto_approver
from ..facts import Fact, fact
from ..files import readable
from ..gitinfo import git_ref
from ..llm import explain
from ..notes import TITLE
from ..session import SessionBusy
from ..session_turn import SessionTurn
from ..tools.undo import few, places
from ..words import phrase, said, unforeseen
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
        self._lock = threading.Lock()
        self._pending: set[Future] = set()

    def _ask(self, message, *what, stop=None):
        answer = Future()

        def resolve(value) -> None:
            with self._lock:
                if answer in self._pending:
                    self._pending.remove(answer)
                    answer.set_result(value)

        with self._lock:
            if stop is not None and stop.is_set():
                return False
            self._pending.add(answer)
        try:
            if self._post(message(*what, resolve)) is False:
                return False
            return answer.result()
        finally:
            with self._lock:
                self._pending.discard(answer)

    def cancel(self) -> None:
        with self._lock:
            for pending in self._pending:
                pending.set_result(False)
            self._pending.clear()


class ApprovalBridge(_Bridge):
    def __call__(self, name, args, offers, stop, why=""):
        return self._ask(lambda resolve: ApprovalRequest(name, args, resolve, offers, why, TITLE.get()), stop=stop)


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
        self.leaving = False
        self._grants = None if auto_yes else Grants(ws.root)
        self._listen()

    def _listen(self) -> None:
        """Grants last for the session. A sender and the questions it asks last for one turn."""
        self.owner = object()
        self.post = partial(self._post, self.owner)
        self.approver = _auto_approver if self._grants is None else SessionApprover(ApprovalBridge(self.post), grants=self._grants)
        self.ask = QuestionBridge(self.post)

    def _withdraw(self) -> None:
        if self._grants is not None:
            self.approver.cancel()
        self.ask.cancel()

    def end_turn(self) -> None:
        self._withdraw()
        with self._taking:
            self._listen()

    # These belong to the app: /model and /mcp hold for all sessions.
    @property
    def settings(self):
        return self._app._settings

    @property
    def mcp_tools(self) -> list:
        return self._app._mcp_tools

    def _post(self, owner, msg) -> bool:
        """A worker can outlive the session, or the turn its callback came from."""
        if owner is not self.owner or self.leaving or not self._app.is_running:
            return False
        msg.session_id, msg.owner = self.session.id, owner
        return self._app.post_message(msg)

    def cancel_turn(self) -> bool:
        """False when none runs."""
        if not _cancel(self._turn):
            return False
        self._withdraw()
        return True

    def leave(self) -> None:
        """koda closes, and nothing goes on working while the window is taken apart."""
        self.leaving = True
        if not self.cancel_turn():
            self._withdraw()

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
        if not os.path.isdir(self._ws.root):            # renamed or ejected since koda was started
            self.post(TurnFailed(phrase("turn.no_folder", path=self._ws.root), "", [task]))
            return
        turn = SessionTurn(self.session, task)
        try:
            with turn.running() as started:
                self._play(turn, **started)
        except SessionBusy as e:        # nothing of this turn has happened, and the record belongs to the koda that is at work
            self.post(TurnFailed(said(e), "", [task]))
        except OSError as e:
            self.post(TurnFailed(phrase("turn.cannot_store", error=e), "", [task]))

    def _play(self, turn: SessionTurn, **started) -> None:
        post, task = self.post, turn.task
        result = None
        try:
            result = asyncio.run(self._within_reach(self._run_task(
                task, self._ws, self.approver,
                lambda t: post(TokenChunk(t)),
                lambda p: post(PhaseEvent(p)),
                mcp_tools=self.mcp_tools,       # loaded once for all sessions
                inbox=partial(self._taken, self.owner),
                ask=self.ask,
                extra_callbacks=[ToolActivityHandler(post)],
                settings=self.settings,
                **started,
            )))
            self.session.branch = git_ref(self._ws.root)         # the work may have changed it, and so may the user
            if turn.finish(result):
                self.unsaved = False
        except asyncio.CancelledError:
            left = self._unanswered(task)
            post(TurnCancelled(self._keep(turn, fact("end_left" if self.leaving else "end_stopped")), left))
            return
        except Exception as e:      # one that left the worker would end the app
            if result is None:
                left = self._unanswered(task)
                why = explain(e, self.settings)
                post(TurnFailed(why, self._keep(turn, fact("end_failed", error=type(e).__name__), why), left))
            else:                   # the work is done, so the request must not come back to be sent again
                self.unsaved = True
                post(TurnFailed(phrase("turn.answer_not_stored", why=unforeseen(e)), turn.log.digest() or phrase("turn.answer")))
            return
        post(TurnDone(result))

    def _unanswered(self, task: str) -> list[str]:
        """What the user has asked for since the agent's last answer, when the turn breaks off. Words sent during the work stand in the transcript too."""
        entries, start = self.session.transcript.entries, self.session.transcript.unfinished
        if start < 0 or entries[start].data["text"] != task:       # it broke off before the agent had the request
            return [task]

        asked: list[str] = []
        for i, e in enumerate(entries[start:], start):
            if e.kind == "user" and not e.data.get("decided"):
                asked.append(e.data["text"])
            elif e.kind == "ai" and not e.data["calls"] and self.session.transcript.counts(e):
                asked = []
        return asked

    def _keep(self, turn: SessionTurn, why: Fact, error: str = "") -> str:
        try:
            self.session.branch = git_ref(self._ws.root)
            return turn.interrupted(why, self.leaving, error)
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

    def take(self, owner=None) -> list[str]:
        """What waits goes to whoever asks first: the agent between two steps, or the prompt when the user has pressed Ctrl+C."""
        texts = []
        with self._taking:
            if owner is not None and self.owner is not owner:
                return []
            while self.queue:
                texts.append(self.queue.pop(0))
        return texts

    def _taken(self, owner) -> list[str]:
        """What the user has sent since the last look. Called by the agent, in the thread of the turn."""
        if texts := self.take(owner):
            self._post(owner, Delivered(texts))
        return texts

    def undo(self, undo, others: bool) -> None:
        try:
            restored, left = undo.run(others)
        except Exception as e:
            self.post(UndoDone([], note=phrase("undo.failed", error=e), failed=True))
            return
        self.post(UndoDone([readable(c.path) for c in restored], str(undo.aside), phrase("undo.left_alone", files=few(places(left))) if left else ""))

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
            post(CompactDone(note=phrase("compact.stopped")))
            return
        except SessionBusy as e:
            post(CompactDone(note=said(e)))
            return
        except Exception as e:
            post(CompactDone(note=phrase("compact.failed", why=explain(e, self.settings))))
            return
        post(CompactDone(before, after) if after < before else CompactDone(note=phrase("compact.nothing_old")))
