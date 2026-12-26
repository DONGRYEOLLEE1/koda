"""A turn of a saved session, shared by `koda chat` and the TUI: what the agent is given, what is stored afterwards, and how its edits are taken back."""
from __future__ import annotations

import time
from contextlib import contextmanager, suppress
from pathlib import Path

from .agent.toollog import ToolLog
from .checkpoint import Checkpoints
from .files import readable
from .memory import Memory
from .session import Session


_SEEN = 3000        # characters of a reply that was stopped halfway which the next request gets


def rescue(root: Path, way: dict) -> None:
    """Gives a turn whose koda was killed the record that undo needs. way: its entry, with what is known of it under "lost". What a command had changed, or somebody has since, stays as it is and is named."""
    lost = way.pop("lost", None)
    with suppress(Exception):           # a session that cannot be opened would be worse than one turn that cannot be taken back
        checkpoints, log = Checkpoints(root), ToolLog.rescued(root, **lost)
        if record := checkpoints.record(log.checkpoint, checkpoints.take(like=log.checkpoint), log):
            way["record"] = record


class SessionTurn:
    """Whoever plays a turn holds the session (Session.working) from before run_task until finish() or interrupted() has returned. In between another window would take it for one that was cut off."""

    def __init__(self, session: Session, task: str):
        self.session = session
        self.task = task
        self.asked = ""                         # the request with what the user added meanwhile
        self.log = ToolLog(session.root)        # filled while the turn runs, so it is still there when the turn is cancelled or fails

    def inputs(self) -> dict:
        """What run_task needs from the session."""
        return {"session": self.session, "tool_log": self.log}

    def finish(self, result: dict) -> bool:
        """Store a turn that ran to its end. False when it did nothing and said nothing."""
        s = self.session
        if result.get("title") and not s.title_manual:      # a name given with /rename during the turn stays
            s.title = result["title"]
        answer, self.asked = result["final"], result.get("task") or ""
        if result.get("empty_final"):
            if not result.get("tool_calls"):
                s.transcript.end()
                return False
            answer = f"(응답 없음 · 이 턴에서 실행: {result.get('tool_summary') or '도구'})"
        if result.get("verdict") == "fail":     # an answer alone can claim work that is not there
            self._tell("doubt", f"(koda: 바로 앞 답은 검증을 통과하지 못했다. 확인되지 않은 것으로 다뤄라. 검증 의견: {result.get('verify_detail', '')[:600]})")
        self._store(answer, result.get("verdict"))
        s.transcript.end()
        return True

    def interrupted(self, why: str) -> str:
        """Store what a cancelled or failed turn did until then and return it. "" when it did nothing."""
        did, log = self.log.digest(), self.session.transcript
        if log.unfinished < 0 and not did:      # it failed before the agent had it. A note would speak of the request before
            return ""
        self.asked, first = log.asked, log.answered
        if answer := "\n\n".join(filter(None, [first, log.answer])) if log.answer else "":        # it stands on the screen already, only the check of it was stopped
            self._store(answer, "unverified" if self.log.checkpoint is not None else None)      # before the note: a turn the log calls over and nobody has stored would be gone
            self._tell("stopped", f"(koda: 바로 앞 답은 나왔지만 확인하는 도중에 멈췄다({why}). 검증되지 않은 것으로 다뤄라.)")
            return did or "답변"
        if rejected := log.rejected:            # it stands on the screen too. koda was at work on what the verifier had found
            first = log.answered_before(rejected.n)
        begin = f"앞 요청의 답은 나왔지만 검증에서 걸렸고, 그것을 고치던 도중에 멈췄다({why}). 그 답은 확인되지 않은 것으로 다뤄라." if rejected else f"앞 요청은 답이 나오기 전에 멈췄다({why})."
        seen = log.writing.strip()          # the user has read it and may speak of it: "the second one"
        if len(seen) > _SEEN:
            seen = f"{seen[:_SEEN // 2]}\n…\n{seen[-_SEEN // 2:]}"
        added = rejected and any(e.kind == "user" for e in log.entries[rejected.n:])
        if rejected:
            self._store("\n\n".join(filter(None, [first, log.answer_in(log.unfinished, rejected.n + 1).strip(), added and f"({why}. 덧붙인 요청의 답은 없다.)"])), "fail")
        elif did or first:
            self._store(f"{first}\n\n({why}. 덧붙인 요청의 답은 없다.)" if first else f"({why}. 답은 없다.)", None)
        self._tell("stopped", f"(koda: {begin} " + (f"그때까지 한 일: {did}. 끝나지 않은 일이 있을 수 있다." if did else "실행된 것은 없다.") + (f" 사용자는 쓰다 만 답을 여기까지 보았다:\n{seen}" if seen else "") + ")")
        return did or (rejected or first) and "답변"

    def _tell(self, kind: str, text: str) -> None:
        """A note for the next request. The turn is kept without it as well: a full disk may be what has broken it off, and Session.working() ends it in the log once there is room."""
        with suppress(OSError):
            self.session.transcript.close_calls()       # behind a note a result would come too late for its call
            self.session.transcript.note(kind, text)

    def _store(self, answer: str, verdict: str | None) -> None:
        self.session.add_turn(self.asked or self.task, answer, verdict, record=self.log.digest(), undo=self._checkpoints())
        if self.log.runs:
            with suppress(Exception):       # what koda learns from a turn is worth less than the turn
                Memory(self.session.root).ways.learn(self.log.runs)
        self.session.save()

    def _checkpoints(self) -> dict | None:
        """What /undo needs, or None when the turn changed nothing. {"why": ...} when it did but there is no way back: /undo has to say so instead of taking back an older turn."""
        before, log = self.log.checkpoint, self.log
        if not isinstance(before, str):
            return {"why": "스냅샷을 만들지 못한 턴이라 기록이 없다"} if log.edited or log.put_back or log.commands_that_write() else None
        try:
            checkpoints = Checkpoints(self.session.root)
            with self.session.moving:       # an undo that was cancelled still goes on in its thread
                record = checkpoints.record(before, checkpoints.take(like=before), log)
        except (OSError, ValueError) as e:
            return {"why": str(e)}
        except Exception as e:          # a fault of koda's own must not cost the user the turn
            return {"why": f"koda 가 이 턴의 변경을 정리하지 못했다({type(e).__name__})"}
        return {"record": record} if record else None


PUT_BACK = "되돌림"         # how the agent's undo tool begins its report when files went back
UNDO_MARKS = {"A": "없앰", "M": "이전 내용으로", "D": "복구", "R": "제자리로"}
_NAMED = 30        # files listed by name in a record: it becomes part of the next request


def standing(turns: list[dict]) -> list[dict]:
    """The turns whose edits are in the files now. One is gone when the user took it back, or when a later one in which the agent did so still stands itself."""
    out, there, later = [], set(), set()
    for t in reversed(turns):
        gone = t.get("undone") or any(by in there or by not in later for by in t.get("undone_by", ()))      # what is not among the later ones is the turn that is running
        later.add(t.get("request"))
        if not gone:
            out.append(t)
            if t.get("undo"):       # one that has changed nothing in the end, because the agent put the work back by hand, holds nothing down
                there.add(t.get("request"))
    return out[::-1]


class Undo:
    """The way back to before a turn. Without one: the newest that changed something and has not been taken back. Each use then goes one turn further, never past a turn that could not be undone: skip() does that."""

    def __init__(self, session: Session, turn: dict | None = None):
        self.session = session
        self.turn = turn or self._newest()
        self.aside = ""         # after run(): the folder that holds the files as they were until then
        self.moved: list[str] = []          # and what went back to its place with the content it has now

    def _newest(self) -> dict | None:
        return next((t for t in reversed(standing(self.session.turns)) if t.get("undo") and not t.get("skipped")), None)

    @contextmanager
    def _held(self):
        """The session for this window alone, as it is now. OSError when another window has gone on in it since the user was asked."""
        asked = self.turn.get("at")
        with self.session.working():
            self.turn = self._newest()
            if self.turn is None or self.turn.get("at") != asked:
                raise OSError("그 사이에 다른 창에서 이 세션이 이어졌다. 다시 확인하고 /undo 하라")
            yield

    def _record(self) -> str:
        """OSError when this turn has no way back."""
        entry = self.turn["undo"]
        entry = entry if isinstance(entry, dict) else {}
        if "lost" in entry:
            rescue(self.session.root, entry)
        if "record" not in entry:
            raise OSError(entry.get("why") or "이전 버전의 koda 가 남긴 기록이라 읽을 수 없다")
        return entry["record"]

    def plan(self) -> tuple[list[tuple[str, str]], list[str]]:
        """([(mark, path)] to put back, paths left alone). OSError when this turn has no way back."""
        todo, left = Checkpoints(self.session.root).plan(self._record())
        return [(mark, readable(path)) for mark, path in todo], list(map(readable, left))

    def take_back(self, by: int | None = None, log=None) -> tuple[list[str], list[str]]:
        """(restored, left alone). by, log: the request and the log of the turn that is doing it, when the agent was asked to."""
        start, checkpoints = time.time(), Checkpoints(self.session.root)
        with self.session.moving:
            found = {c.path: c.new for c in checkpoints.files(self._record())}
            in_files = any(t is self.turn for t in standing(self.session.turns))
            restored, left, self.aside = checkpoints.undo(self._record())
            self.moved = sorted(readable(path) for path in checkpoints.along)
            if log:
                for now, (was, home) in checkpoints.along.items():          # a second undo of the same turn can move it on
                    log.along[now] = log.along.pop(was, (was, ""))[0], home
            for path in restored if log else ():
                if path in found:
                    log.was_put_back(path, found[path], start)
            if restored:
                self.turn["kept"] = sorted({*(map(readable, found) if in_files else self.turn.get("kept", ()))} - {*map(readable, restored)})
            if restored and by is None:
                self.turn["undone"] = True
            elif restored:
                self.turn.setdefault("undone_by", []).append(by)
        return list(map(readable, restored)), list(map(readable, left))

    def run(self) -> tuple[list[str], list[str]]:
        with self._held():
            restored, left = self.take_back(log=ToolLog(self.session.root))        # which tells the koda in another window that it was not its own turn
            if restored:        # the next turn would otherwise count on edits that are gone
                few = lambda paths: ", ".join(paths[:_NAMED]) + (f" 외 {len(paths) - _NAMED}개" if len(paths) > _NAMED else "")
                with suppress(OSError):         # the files are back, whatever a full disk says. What could not be written goes with the next save
                    asked, files = " ".join(self.turn["task"].split())[:80], [path for path in restored if path not in self.moved]
                    said = [f"사용자가 /undo 로 되돌린 파일: {few(files)}. 이 파일들은 요청 \"{asked}\" 이전의 내용이다."] if files else [f"사용자가 요청 \"{asked}\" 을 /undo 로 되돌렸다."]
                    said += [f"제자리로 옮긴 것: {few(self.moved)}. 그 내용은 되돌리지 않았다."] if self.moved else []
                    self.session.transcript.note("undone", f"(koda: {' '.join(said)}" + (f" 되돌리기 직전의 파일은 {self.aside} 에 있다.)" if self.aside else ")"))
                    self.session.save()
            return restored, left

    def skip(self) -> None:
        """Leave this turn as it is, so that the next /undo looks at the one before it."""
        with self._held():
            self.turn["skipped"] = True
            with suppress(OSError):             # as in run()
                self.session.save()
