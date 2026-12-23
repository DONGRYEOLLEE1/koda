"""A turn of a saved session, shared by `koda chat` and the TUI: what the agent is given, what is stored afterwards, and how its edits are taken back."""
from __future__ import annotations

from .agents import remember_from_turn, summarize_history
from .agents.toollog import ToolLog
from .checkpoint import Checkpoints
from .session import Session

_TITLE_TRIES = 2


class SessionTurn:
    def __init__(self, session: Session, task: str):
        self.session = session
        self.task = task
        self.log = ToolLog()        # filled while the turn runs, so it is still there when the turn is cancelled or fails

    def inputs(self) -> dict:
        """What run_task needs from the session. Without a title run_task makes one at the end of the turn; a session that failed to get one twice uses the first words of the request."""
        s = self.session
        name = s.title or (" ".join(self.task.split())[:15] if s.title_tries >= _TITLE_TRIES else "")
        return {"history": s.history, "record": s.record, "run_id": s.id, "trace_name": name, "tool_log": self.log}

    def finish(self, result: dict) -> bool:
        """Store a turn that ran to its end. False when it did nothing and said nothing: such a pair would only confuse the next turn."""
        s = self.session
        if not s.title and s.title_tries < _TITLE_TRIES:
            s.title_tries += 1
            s.title = result.get("title", "")
        answer = result["final"]
        if result.get("empty_final"):
            if not result.get("tool_calls"):
                return False
            answer = f"(응답 없음 · 이 턴에서 실행: {result.get('tool_summary') or '도구'})"
        self._store(answer, result["route"], result.get("verdict"))
        return True

    def interrupted(self, why: str) -> str:
        """Store what a cancelled or failed turn did until then and return it. "" when it did nothing, and then nothing is stored."""
        did = self.log.digest()
        if did:
            self._store(f"({why}. 답은 없다.)", "", None)
        return did

    def _store(self, answer: str, route: str, verdict: str | None) -> None:
        self.session.add_turn(self.task, answer, route, verdict, record=self.log.digest(), undo=self._checkpoints())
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

    async def afterwards(self, memory, result: dict, settings, budget: int, on_memory, on_status) -> None:
        """Memory and the size of the history, once the answer is stored. A failure here must not make a finished turn look failed."""
        s = self.session
        try:
            for kind, text in await remember_from_turn(memory, self.task, result["final"], settings):
                on_memory(kind, text)
        except Exception as e:
            on_status(f"메모리 판정 생략({type(e).__name__})")
        old = s.old_messages() if s.needs_compaction(budget) else []
        if not old:
            return
        on_status("문맥 압축 중…")
        try:
            summary, title = await summarize_history(old, settings)
        except Exception as e:
            on_status(f"문맥 압축 생략({type(e).__name__})")
            return
        s.apply_compaction(summary)
        if title and not s.title_manual:        # the summary saw the whole conversation, so its title fits better
            s.title = title
        s.save()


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
            last = self.session.turns[-1]
            last["record"] = " · ".join(filter(None, [last.get("record"), f"그 뒤 사용자가 /undo 로 되돌린 파일: {names}"]))
            self.session.save()
        return restored, [*skipped, *self._entry["unrecorded"]]

    def skip(self) -> None:
        """Leave this turn as it is, so that the next /undo looks at the one before it."""
        self.turn["undone"] = True
        self.session.save()
