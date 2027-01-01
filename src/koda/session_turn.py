"""A turn of a saved session, shared by `koda chat` and the TUI: what the agent is given, and what is stored afterwards."""
from __future__ import annotations

from contextlib import contextmanager, suppress
from typing import TYPE_CHECKING

from .agent.toollog import ToolLog
from .checkpoint import way_back
from .facts import Fact, fact, said
from .prompts import note_text
from .session import Session
from .textfile import both_ends
from .words import phrase

if TYPE_CHECKING:
    from .agent.run import TaskResult


class SessionTurn:
    """A saved request has one owner until its answer or interruption has been recorded."""

    def __init__(self, session: Session, task: str):
        self.session = session
        self.task = task
        self.log = ToolLog(session.root)        # still there when the turn is cancelled or fails
        self._ended = False

    @contextmanager
    def running(self):
        """Keep the session locked between recording the request and recording its outcome."""
        with self.session.working():
            yield self.begin()

    def begin(self) -> dict:
        """Stores that the turn has begun. What run_task needs from the session."""
        self.session.begin(self.task)
        self._ended = False
        return {"session": self.session, "tool_log": self.log}

    def finish(self, result: TaskResult) -> bool:
        """Store the answer once. False when there is nothing new to store."""
        if self._ended:
            return False
        self._ended = True
        s = self.session
        if result.get("title") and not s.title_manual:      # a name given with /rename during the turn stays
            s.title = result["title"]
        answer, verdict, ended = result["final"], result.get("verdict"), None
        if result.get("empty_final"):
            if not result.get("tool_calls"):
                s.transcript.end()
                s.forget()
                return False
            answer, ended = "", fact("did_no_answer")
        if verdict == "fail":           # an answer alone can claim work that is not there
            self._tell("doubt", note_text("rejected", why=result.get("verify_detail", "")[:600]))
        self._store(result.get("task") or self.task, answer, verdict, ended, result.get("verify_detail") or "")            # with what the user has added meanwhile
        s.transcript.end()
        return True

    def interrupted(self, why: Fact, leaving: bool = False, error: str = "") -> str:
        """Stores what a cancelled or failed turn did until then and returns it. "" when it did nothing.
        leaving: koda closes, so the request can go back to nobody. It stays begun, and the next koda offers to go on with it. error: what the person is told of it."""
        if self._ended:
            return ""
        self._ended = True
        did, log = self.log.digest(), self.session.transcript
        answer = log.answer       # it stands on the screen, whatever its check would have said
        if did or answer:         # before the note, which ends the request in the log: nobody would store it after that
            self._store(log.asked or self.task, answer, "unverified" if answer else None, fact("end_stopped") if leaving else why, error, leaving)         # an older koda knows no other word for it
        elif leaving:
            return ""
        else:
            self.session.forget()
        if did or log.unfinished >= 0:          # else it failed before the agent had it, and a note would speak of the request before
            seen = both_ends(log.writing.strip(), 3000)
            self._tell("stopped", note_text("stopped", why=why, done=did or "(none)", seen=seen or "(none)"))
        return said(did) or answer and phrase("turn.answer")

    def _tell(self, kind: str, text: str) -> None:
        """A note for the next request."""
        with suppress(OSError):         # a full disk may be what has broken the turn off. Session.working() ends it in the log later
            self.session.transcript.close_calls()       # behind a note a result would come too late for its call
            self.session.transcript.note(kind, text)

    def _store(self, task: str, answer: str, verdict: str | None, ended: Fact | None = None, why: Fact | str = "", left: bool = False) -> None:
        log, undo = self.log, None
        if log.checkpoint is not None:
            with self.session.moving:       # an undo that was cancelled still goes on in its thread
                undo = way_back(self.session.root, log.checkpoint, log.edits, log.ran, log.after)
        self.session.add_turn(task, answer, verdict, record=log.digest(), undo=undo, ended=ended, why=why, left=left)
        self.session.save()
