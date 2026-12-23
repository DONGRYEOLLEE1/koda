"""A turn of a saved session, shared by `koda chat` and the TUI: what the agent is given, what is stored afterwards, and how its edits are taken back."""
from __future__ import annotations

from .agent.toollog import ToolLog
from .checkpoint import Checkpoints
from .session import Session


class SessionTurn:
    def __init__(self, session: Session, task: str):
        self.session = session
        self.task = task
        self.log = ToolLog()        # filled while the turn runs, so it is still there when the turn is cancelled or fails

    def inputs(self) -> dict:
        """What run_task needs from the session."""
        return {"session": self.session, "tool_log": self.log}

    def finish(self, result: dict) -> bool:
        """Store a turn that ran to its end. False when it did nothing and said nothing."""
        s = self.session
        if result.get("title"):
            s.title = result["title"]
        answer = result["final"]
        if result.get("empty_final"):
            if not result.get("tool_calls"):
                return False
            answer = f"(응답 없음 · 이 턴에서 실행: {result.get('tool_summary') or '도구'})"
        if result.get("verdict") == "fail":     # an answer alone can claim work that is not there
            s.transcript.note("doubt", f"(koda: 바로 앞 답은 검증을 통과하지 못했다. 확인되지 않은 것으로 다뤄라. 검증 의견: {result.get('verify_detail', '')[:600]})")
        self._store(answer, result.get("verdict"))
        return True

    def interrupted(self, why: str) -> str:
        """Store what a cancelled or failed turn did until then and return it. "" when it did nothing."""
        did = self.log.digest()
        self.session.transcript.note("stopped", f"(koda: 앞 요청은 답이 나오기 전에 멈췄다({why}). " + (f"그때까지 한 일: {did}. 끝나지 않은 일이 있을 수 있다.)" if did else "실행된 것은 없다.)"))
        if did:
            self._store(f"({why}. 답은 없다.)", None)
        return did

    def _store(self, answer: str, verdict: str | None) -> None:
        self.session.add_turn(self.task, answer, verdict, record=self.log.digest(), undo=self._checkpoints(), worked=self.log.worked())
        self.session.save()

    def _checkpoints(self) -> dict | None:
        """What /undo needs, or None when the turn changed nothing. {"why": ...} when it did but there is no way back: /undo has to say so instead of taking back an older turn."""
        before, log = self.log.checkpoint, self.log
        if not isinstance(before, str):
            return {"why": "스냅샷을 만들지 못한 턴이라 기록이 없다"} if log.edited or log.commands_that_write() else None
        try:
            checkpoints = Checkpoints(self.session.root)
            after = checkpoints.take(like=before)
            mine = [path for _, path in checkpoints.own_changes(before, after, log)]
            unrecorded = checkpoints.unrecorded(after, log)
            checkpoints.keep(before, mine)
        except OSError as e:
            return {"why": str(e)}
        if not mine and not unrecorded:
            return None
        return {"before": before, "after": after, "paths": mine, "unrecorded": unrecorded}


_NAMED = 30        # files listed by name in a record: it becomes part of the next request


class Undo:
    """The newest turn that changed something and has not been taken back. Each use goes one turn further, never past a turn that could not be undone: skip() does that."""

    def __init__(self, session: Session):
        self.session = session
        self.turn = next((t for t in reversed(session.turns) if t.get("undo") and not t.get("undone")), None)

    @property
    def _entry(self) -> dict:
        return self.turn["undo"]

    def plan(self) -> tuple[list[tuple[str, str]], list[str]]:
        """([(mark, path)] to put back, paths left alone). OSError when this turn has no way back."""
        if why := self._entry.get("why"):
            raise OSError(why)
        todo, skipped = Checkpoints(self.session.root).plan(self._entry["before"], self._entry["after"], self._entry["paths"])
        return todo, [*skipped, *self._entry["unrecorded"]]

    def run(self) -> tuple[list[str], list[str]]:
        if why := self._entry.get("why"):
            raise OSError(why)
        restored, skipped = Checkpoints(self.session.root).undo(self._entry["before"], self._entry["after"], self._entry["paths"])
        if restored:        # the next turn would otherwise count on edits that are gone
            self.turn["undone"] = True
            names = ", ".join(restored[:_NAMED]) + (f" 외 {len(restored) - _NAMED}개" if len(restored) > _NAMED else "")
            self.session.transcript.note("undone", f"(koda: 사용자가 /undo 로 되돌린 파일: {names}. 이 파일들은 그 요청 이전의 내용이다.)")
            self.session.save()
        return restored, [*skipped, *self._entry["unrecorded"]]

    def skip(self) -> None:
        """Leave this turn as it is, so that the next /undo looks at the one before it."""
        self.turn["undone"] = True
        self.session.save()
