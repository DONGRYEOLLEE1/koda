from __future__ import annotations

import json
import os
import shutil
import threading
import time
import uuid
from contextlib import ExitStack, contextmanager
from pathlib import Path

from langchain_core.messages import AIMessage

from .checkpoint import Edit, way_back
from .config import mark, store_of
from .facts import Fact, again, fact, said, stored
from .files import locked
from .proc import Jobs
from .seen import Seen
from .subagents import SubAgents
from .textfile import tame
from .transcript import Transcript
from .words import known, phrase

_DAMAGED = (OSError, ValueError, AttributeError, TypeError, KeyError)       # what reading a session file can raise that is not one: [], null, half a file
_LOCK_S = 0.1           # who only asks whether somebody is at work holds the lock for a moment, too


def _in_use(lock: Path) -> bool:
    try:
        with open(lock, "r+") as f:
            return not locked(f, 0)
    except OSError:         # nobody has ever been at work, or it is not the user's
        return False


class SessionBusy(RuntimeError):
    """Another koda is at work in this session."""


class Session:
    """A conversation in a workspace, kept in koda's own store (config.store_of).

    <id>.jsonl is the transcript, written as it happens. <id>.json holds what lists and screens need: title, times, and the
    request, answer and way back of each turn. A turn stands there from its beginning. One without an answer is at work, or koda
    was killed in it.
    """

    def __init__(self, ws_root: str | Path, session_id: str | None = None):
        self.root = Path(ws_root).resolve()
        self.id = session_id or uuid.uuid4().hex[:8]
        self.path = store_of(self.root) / "sessions" / f"{self.id}.json"
        self.transcript = Transcript(self.path.with_suffix(".jsonl"))
        self.jobs = Jobs()              # commands that go on in the background, for as long as koda runs
        self.seen = Seen()              # and what the agent has read of the files
        self.sub_agents = SubAgents(store_of(self.root) / "agents" / self.id)
        self.moving = threading.Lock()  # held while an undo puts files back
        self.turns: list[dict] = []     # {"at", "task"}, and when it is over what add_turn() puts there
        self.reviewed = 0               # turns that have been looked through for things to remember
        self.title = ""                 # LLM 이 지은 세션 제목. langfuse trace 이름·세션 패널에 쓴다
        self.title_manual = False       # /rename 수동 제목. 다른 제목이 덮지 않는다
        self.created_at = time.time()
        self.updated_at = 0.0           # 마지막 답변을 받은 시각. 세션 목록의 시간 표시·정렬 기준이다
        self.branch = ""                # 이 세션이 작업한 git 브랜치 (턴마다 갱신, 저장소가 아니면 빈 값)
        self.told: set[str] = set()     # what the user has to hear only once, such as another model than the settings name
        self._stamp = 0                 # time of the .json as this process last read or wrote it
        self._door = threading.RLock()  # for the moments in which a thread of this koda comes in, goes, or writes the .json
        self._inside = 0                # how many have come in and not gone yet
        self._hold = ExitStack()        # the lock on the file, which the last of them lets go

    @property
    def _lock(self) -> Path:
        return self.path.with_suffix(".lock")

    @contextmanager
    def working(self):
        """Holds the session: for a turn until it is stored, and for any other change until it is saved.

        Two windows can have the same one open. SessionBusy when the other is at work, and what it has done meanwhile is read first.
        A thread of this window joins the one that is already in there.
        """
        with self._door:
            if not self._inside:
                self._lock.parent.mkdir(parents=True, exist_ok=True)
                with ExitStack() as hold:
                    if not locked(hold.enter_context(open(self._lock, "w")), _LOCK_S):
                        raise SessionBusy(fact("session_busy", session=self.id))
                    if self.transcript.outdated or self.path.is_file() and self.path.stat().st_mtime_ns != self._stamp:
                        self._read()
                    self._end_cut_off()
                    self._hold = hold.pop_all()
            self._inside += 1
        try:
            yield
        finally:
            with self._door:
                self._inside -= 1
                if not self._inside:
                    self._hold.close()

    # --- turns ---

    @property
    def begun(self) -> dict | None:
        """The turn that has no end yet."""
        return self.turns[-1] if self.turns and "answer" not in self.turns[-1] else None

    def begin(self, task: str) -> None:
        with self.working():
            self.turns.append({"at": time.time(), "task": task})
            self.save()

    def forget(self) -> None:
        """The turn that has begun came to nothing."""
        if self.begun:
            self.turns.pop()
            if self.turns:
                self.save()
            else:
                self.path.unlink(missing_ok=True)

    def add_turn(self, task: str, answer: str, verdict: str | None = None, record: str = "", undo: dict | None = None, ended: Fact | None = None) -> None:
        """The end of the turn that has begun. record: what koda saw it do. undo: see checkpoint.way_back(). ended: why, when it is not by its answer."""
        self.updated_at = time.time()
        if not self.begun:
            self.turns.append({"at": self.updated_at})
        self.turns[-1] |= {
            "task": task,
            "answer": answer,
            "verdict": verdict,
            "record": record,
            "undo": undo,
            "request": self.transcript.unfinished,          # its entry in the log
            **({"ended": stored(ended)} if ended else {}),
        }

    def _end_cut_off(self) -> None:
        """A turn in which koda was killed gets its end, from what the log has of it. Before anything else changes the files."""
        self._add_missing()
        log, start = self.transcript, self.transcript.unfinished
        if self.begun:
            entries, edits, answer = log.entries[start:] if start >= 0 else [], {}, log.answer
            for e in entries:
                if e.kind == "edit":
                    edits.setdefault(e.data["path"], []).append(Edit(e.data["found"], e.data["left"]))
            before = next((e.data["checkpoint"] for e in entries if e.kind == "snapshot"), "")
            undo = way_back(self.root, before, edits) if before or edits else None
            self.add_turn(log.asked or self.begun["task"], answer, "unverified" if answer and before else None, undo=undo, ended=fact("end_killed"))
            self._write()
            if start >= 0:
                log.mend()
        elif start >= 0:        # it is stored, and only the log could not be written
            log.end() if log.answer else log.mend()

    def _add_missing(self) -> None:
        """koda 0.2.0 stored a turn when it had ended, so one it did not survive is only in the log, or here as "cut_off"."""
        start = self.transcript.unfinished
        if start >= 0 and not self.begun and all(start not in (t.get("request"), t.get("cut_off")) for t in self.turns):
            self.turns.append({"at": self.transcript.entries[start].at, "task": self.transcript.asked})

    @property
    def history(self) -> list[dict]:
        """What was said, for the screen: [{"role": "user"|"assistant", "content": str}]."""
        out = []
        for t in self.turns:
            answer, ended = t.get("answer"), again(t.get("ended"))
            if answer is None:
                at_work = _in_use(self._lock)
                answer, ended = "" if at_work else self.transcript.answer, phrase("session.at_work") if at_work else fact("end_killed")
            notes = [answer, ended and f"({said(ended)})", known(f"session.doubt.{t.get('verdict')}") and phrase(f"session.doubt.{t['verdict']}")]
            out += [{"role": "user", "content": t["task"]}, {"role": "assistant", "content": "\n\n".join(filter(None, notes))}]
        return out

    # --- on disk ---

    def save(self) -> Path:
        """A change that somebody makes before this and not in working() is lost when another window has saved the session since."""
        with self.working(), self._door:
            self._write()
        return self.path

    def _write(self) -> None:
        data = {
            "id": self.id,
            "title": self.title,
            "title_manual": self.title_manual,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "branch": self.branch,
            "reviewed": self.reviewed,
            "seen": self.seen.kept(),
            "turns": self.turns,
        }
        tmp = self.path.with_suffix(".tmp")
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(json.dumps(data, indent=1))
            f.flush()
            os.fsync(f.fileno())        # or the name could point at an empty file after a power cut
        tmp.replace(self.path)  # 원자적 교체
        self._stamp = self.path.stat().st_mtime_ns
        self.transcript.keep()
        mark(self.root)

    def _read(self) -> None:
        """What the disk has of this session, FileNotFoundError when that is nothing. Without a whole .json there still is the conversation."""
        log, data = self.transcript.path, {}
        try:
            self._stamp = self.path.stat().st_mtime_ns
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (FileNotFoundError, ValueError):
            if not log.is_file():
                raise
        self._set(data, Transcript.load(log) if log.is_file() else Transcript(log))

    def _set(self, data: dict, transcript: Transcript) -> None:
        self.turns, self.transcript = data.get("turns", []), transcript
        self.title, self.title_manual = tame(data.get("title", "")), data.get("title_manual", False)
        self.created_at = data.get("created_at") or (transcript.entries[0].at if transcript.entries else self.created_at)
        self.updated_at, self.branch, self.reviewed = data.get("updated_at", 0.0), data.get("branch", ""), data.get("reviewed", 0)
        self.seen = Seen(data.get("seen") if transcript.entries else None)      # the agent has seen nothing without the conversation
        self._add_missing()

    @classmethod
    def load(cls, ws_root: str | Path, session_id: str) -> Session:
        """FileNotFoundError when there is no such session. Nothing is written, because another koda may be at work in it."""
        s = cls(ws_root, session_id)
        s._read()
        return s

    @classmethod
    def take_over(cls, ws_root: str | Path) -> bool:
        """Moves the sessions of a workspace into the store, once the user has said that they are theirs. Whether there were any.

        A koda before 0.2.0, or one in a container, has left them there. Can go two versions after 0.2.0.
        """
        root, moved = Path(ws_root).resolve(), False
        old = root / ".koda" / "sessions"
        for id in {p.stem for p in old.glob("*.json*")} if store_of(root) != old.parent else ():
            s, path, log = cls(root, id), old / f"{id}.json", old / f"{id}.jsonl"
            if s.path.exists() or _in_use(old / f"{id}.lock"):
                continue
            try:
                data = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}
                told = Transcript.load(log) if log.is_file() else Transcript()
                at = (path if path.is_file() else log).stat().st_mtime
                if history := data.get("history"):          # the oldest kept what was said apart from the turns
                    pairs = zip(history[::2], history[1::2])
                    data["turns"] = [{"at": at, "task": q["content"], "answer": a["content"]} for q, a in pairs]
                    for t in data["turns"]:
                        told.user(t["task"])
                        told.ai(AIMessage(t["answer"]))
                        told.end()
                for e in told.entries:
                    if e.kind in ("head", "facts"):         # the system prompt is written anew: this one can have come with the repository
                        e.kind, e.data = "gone", {}         # entries point at others by number, so its place stays
                told.path = s.transcript.path
                s._set({"updated_at": at, **data, "reviewed": len(data.get("turns", []))}, told)
                s.save()
            except _DAMAGED:
                continue
            for name in (path, log, old / f"{id}.lock"):
                name.unlink(missing_ok=True)
            moved = True
        return moved

    @staticmethod
    def _files(ws_root: str | Path) -> list[Path]:
        return [p for p in (store_of(Path(ws_root).resolve()) / "sessions").glob("*.json*") if p.suffix in (".json", ".jsonl")]

    @classmethod
    def files(cls, ws_root: str | Path) -> list[Path]:
        """The stored sessions of a folder."""
        return [p for p in cls._files(ws_root) if p.suffix == ".json"]

    @classmethod
    def delete(cls, ws_root: str | Path, session_id: str) -> bool:
        """저장된 세션 파일을 삭제한다. 있었으면 True. SessionBusy: another koda is at work in it."""
        s = cls(ws_root, session_id)
        if _in_use(s._lock):
            raise SessionBusy(phrase("session.busy_not_deleted", session=session_id))
        files = [p for p in (s.path, s.transcript.path) if p.is_file()]
        for p in [*files, s._lock]:
            p.unlink(missing_ok=True)
        for part in ("artifacts", "agents"):
            folder = store_of(s.root).resolve() / part / session_id
            if folder.resolve() == folder:      # a store in the workspace can have come with the repository, and a link leads anywhere
                shutil.rmtree(folder, ignore_errors=True)
        return bool(files)

    # --- lists ---

    @classmethod
    def newest(cls, ws_root: str | Path) -> str:
        """The id of the session that was worked in last, or ""."""
        files = cls._files(ws_root)
        return max(files, key=lambda p: p.stat().st_mtime_ns).stem if files else ""

    @classmethod
    def unfinished(cls, ws_root: str | Path) -> str:
        """How the newest session is called when koda was killed in its last turn before the answer had come, else ""."""
        if not (session_id := cls.newest(ws_root)):
            return ""
        try:
            s = cls.load(ws_root, session_id)
            if not s.begun or s.transcript.answer or _in_use(s._lock):
                return ""
            return s.title or " ".join(s.begun["task"].split())[:40]
        except _DAMAGED:
            return ""

    @classmethod
    def list_ids(cls, ws_root: str | Path) -> list[str]:
        return sorted({p.stem for p in cls._files(ws_root)})

    @classmethod
    def summaries(cls, ws_root: str | Path) -> list[dict]:
        """세션 목록용 요약, 마지막 답변순. answered 는 마지막 답변 시각(없으면 0), updated 는 정렬 기준이다. 깨진 파일은 건너뛴다."""
        out, folder = [], store_of(Path(ws_root).resolve()) / "sessions"
        for id in cls.list_ids(ws_root):
            try:
                try:
                    data = json.loads((folder / f"{id}.json").read_text(encoding="utf-8"))
                except (FileNotFoundError, ValueError):         # the log says less, and takes longer to read
                    data = vars(cls.load(ws_root, id))
                if turns := data["turns"]:
                    out.append({
                        "id": id,
                        "title": data["title"],
                        "turns": len(turns),
                        "first_task": turns[0]["task"],
                        "branch": data["branch"],
                        "answered": data["updated_at"],
                        "updated": data["updated_at"] or data["created_at"],
                    })
            except _DAMAGED:
                continue
        return sorted(out, key=lambda s: s["updated"], reverse=True)
