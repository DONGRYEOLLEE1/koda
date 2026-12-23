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

    def _checkpoints(self) -> list | None:
        """[before, after, files this turn changed], or None when there is nothing to take back."""
        before = self.log.checkpoint
        if not isinstance(before, str):
            return None
        try:
            checkpoints = Checkpoints(self.session.root)
            after = checkpoints.take(like=before)
            mine = [path for _, path in checkpoints.changes(before, after) if self.log.changed_it(checkpoints.root / path)]
        except OSError:
            return None
        return [before, after, mine] if mine else None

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


class Undo:
    """The newest turn whose edits have not been taken back. Each use goes one turn further."""

    def __init__(self, session: Session):
        self.session = session
        self.turn = next((t for t in reversed(session.turns) if t.get("undo") and not t.get("undone")), None)

    def plan(self) -> tuple[list[tuple[str, str]], list[str]]:
        return Checkpoints(self.session.root).plan(*self.turn["undo"])

    def run(self) -> tuple[list[str], list[str]]:
        restored, skipped = Checkpoints(self.session.root).undo(*self.turn["undo"])
        self.turn["undone"] = True
        if restored:        # the next turn would otherwise count on edits that are gone
            last = self.session.turns[-1]
            last["record"] = " · ".join(filter(None, [last.get("record"), "그 뒤 사용자가 /undo 로 되돌린 파일: " + ", ".join(restored)]))
        self.session.save()
        return restored, skipped
