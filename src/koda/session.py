from __future__ import annotations

import json
import os
import shutil
import threading
import time
import uuid
from contextlib import ExitStack, contextmanager, suppress
from pathlib import Path

from langchain_core.messages import AIMessage

from .checkpoint import Edit, way_back
from .config import mark, store_of
from .facts import Fact, fact, names, stored
from .files import locked
from .proc import Jobs
from .seen import Seen
from .subagents import SubAgents
from .textfile import tame
from .transcript import Transcript
from .words import phrase

_DAMAGED = (OSError, ValueError, AttributeError, TypeError, KeyError)       # what reading a session file can raise that is not one: [], null, half a file
_LOCK_S = 0.1           # who only asks whether somebody is at work holds the lock for a moment, too
_Revision = tuple[tuple[int, ...] | None, ...]


def _in_use(lock: Path) -> bool:
    try:
        with open(lock, "r+") as f:
            return not locked(f, 0)
    except OSError:         # nobody has ever been at work, or it is not the user's
        return False


class SessionBusy(RuntimeError):
    """Another window is using the session or has removed it."""


def _session_name(name: str) -> bool:
    """The same id names a file under sessions and a directory under artifacts and agents."""
    return bool(name) and name != ".." and Path(name).name == name


@contextmanager
def _session_lock(path: Path, previous: os.stat_result | None = None, *, removing: bool = False):
    """The lock lasts through cleanup. A waiter may already have opened the file we unlink."""
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        stream = path.open("r+" if previous else "a")
    except FileNotFoundError:
        raise SessionBusy(phrase("session.removed", session=path.stem)) from None
    with stream:
        if not locked(stream, 0 if removing else _LOCK_S, required=removing):
            raise SessionBusy(phrase("session.busy_not_deleted", session=path.stem) if removing else fact("session_busy", session=path.stem))
        identity = os.fstat(stream.fileno())
        if not identity.st_nlink or not os.path.samestat(identity, path.lstat()) or previous and not os.path.samestat(identity, previous):
            raise SessionBusy(phrase("session.removed", session=path.stem))
        yield identity


class Session:
    """A conversation in a workspace, kept in koda's own store (config.store_of).

    <id>.jsonl is the transcript, written as it happens. <id>.json holds what lists and screens need: title, times, and the
    request, answer and way back of each turn. A turn stands there from its beginning. One without an answer is at work, or koda
    was killed in it.
    """

    def __init__(self, ws_root: str | Path, session_id: str | None = None):
        self.root = Path(ws_root).resolve()
        self.id = session_id or uuid.uuid4().hex[:8]
        if not _session_name(self.id):
            raise FileNotFoundError(self.id)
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
        self._metadata: dict = {}       # preserve fields written by newer versions without making them session attributes
        self._stamp: int | None = None  # time of the .json, 0 when only a log was loaded
        self._identity: os.stat_result | None = None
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
                with ExitStack() as hold:
                    identity = hold.enter_context(_session_lock(self._lock, self._identity))
                    if self._identity is None and self._stamp is not None and not self.path.exists() and not self.transcript.path.exists():
                        # A session from an older version may have had no lock when we read it.
                        self._lock.unlink()
                        raise SessionBusy(phrase("session.removed", session=self.id))
                    self._identity = identity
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

    def _moment(self) -> float:
        """Now, and a moment of its own, because it tells a turn from the others."""
        now, taken = time.time(), {turn.get("at") for turn in self.turns[-50:]}
        while now in taken:
            now += 1e-6
        return now

    def begin(self, task: str) -> None:
        with self.working():
            entry = {"at": self._moment(), "task": task}
            previous = self._stamp
            self.turns.append(entry)
            try:
                self.save()
            except OSError:
                # The transcript flush can fail after the JSON was replaced. Keep that recorded request.
                if self._stamp == previous and self.begun is entry:
                    self.turns.pop()
                raise

    def forget(self) -> None:
        """The turn that has begun came to nothing."""
        if self.begun:
            self.turns.pop()
            if self.turns:
                self.save()
            else:
                self.path.unlink(missing_ok=True)
                self._stamp = None

    def add_turn(self, task: str, answer: str, verdict: str | None = None, record: Fact | str = "", undo: dict | None = None, ended: Fact | None = None, why: Fact | str = "", left: bool = False) -> None:
        """The end of the turn that has begun. record: what koda saw it do. undo: see checkpoint.way_back(). ended: why, when it is not by its answer.
        why: what the person is told of the verdict, or of the error that has ended it. left: koda was closed in the middle of it."""
        self.updated_at = time.time()
        began = self.begun and self.begun.get("at")          # a turn of the oldest koda does not say
        took = int(self.updated_at - began) if began else None
        if not self.begun:
            self.turns.append({"at": self._moment()})
        self.turns[-1] |= {
            "task": task,
            "answer": answer,
            "verdict": verdict,
            "record": record,
            "undo": undo,
            "request": self.transcript.unfinished,          # its entry in the log
            **{name: value for name, value in (("ended", ended and stored(ended)), ("why", why and stored(why)), ("did", record and stored(record)), ("took", took), ("left", left)) if value},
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
            self.add_turn(log.asked or self.begun["task"], answer, "unverified" if answer else None, undo=undo, ended=fact("end_killed"))
            self.turns[-1].pop("took", None)            # it would last until somebody goes on, tomorrow for example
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

    def so_far(self) -> list[dict]:
        """The turns for the screen. One that has no end yet gets what can be said of it now: another koda is at it, or the log has its answer, or nobody has seen one."""
        if not self.begun:
            return self.turns
        log = self.transcript
        now = {"answer": log.answer, "request": log.unfinished}
        if _in_use(self._lock):
            now |= {"answer": "", "elsewhere": True}
        elif not log.answer:
            now["ended"] = stored(fact("end_killed"))
        else:          # a read-only answer may also have been interrupted before its check finished
            now["verdict"] = "unverified"
        return [*self.turns[:-1], self.turns[-1] | now]

    @staticmethod
    def key_of(turn: dict) -> object:
        """What tells a turn from the others. The oldest koda did not say when one began."""
        return turn.get("at") or (turn.get("task"), turn.get("answer"))

    @staticmethod
    def _left(turns: list[dict]) -> bool:
        """Whether koda was closed or killed in the last one, and nobody has gone on with it."""
        return not turns[-1].get("answer") and bool(turns[-1].get("left") or "end_killed" in names(turns[-1].get("ended")))

    @property
    def left(self) -> bool:
        """See _left()."""
        return bool(self.turns) and self._left(self.so_far())

    def summary(self) -> dict:
        """As summaries() has it, but without a look at the disk."""
        since = self.begun.get("at") if self.begun and not self._inside else None          # nobody is at it, so there it stands since then
        return self._summary(self.id, vars(self) | ({"updated_at": since} if since else {}))

    @staticmethod
    def _summary(id: str, data: dict) -> dict:
        turns = data["turns"]
        return {
            "id": id,
            "title": data["title"],
            "turns": len(turns),
            "first_task": turns[0]["task"][:100] if turns else "",       # for a line in a list. A script can hand over a whole diff
            "branch": data["branch"],
            "updated": float(data["updated_at"] or data["created_at"] or 0),
        }

    # --- on disk ---

    def save(self) -> Path:
        """A change that somebody makes before this and not in working() is lost when another window has saved the session since."""
        with self.working(), self._door:
            self._write()
        return self.path

    def _write(self) -> None:
        data = self._metadata | {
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
        tmp.replace(self.path)
        self._stamp = self.path.stat().st_mtime_ns
        self.transcript.keep()
        mark(self.root)

    def _read(self) -> None:
        """What the disk has of this session, FileNotFoundError when that is nothing. Without a whole .json there still is the conversation."""
        log, data, stamp = self.transcript.path, {}, 0
        try:
            stamp = self.path.stat().st_mtime_ns
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (FileNotFoundError, ValueError):
            if not log.is_file():
                raise
        if self._stamp and data.get("created_at") and data["created_at"] != self.created_at:
            raise SessionBusy(phrase("session.removed", session=self.id))
        self._set(data, Transcript.load(log) if log.is_file() else Transcript(log))
        self._stamp = stamp

    def _set(self, data: dict, transcript: Transcript) -> None:
        self._metadata = data
        self.turns, self.transcript = data.get("turns") or [], transcript
        for turn in self.turns[:-1]:        # only the last can be without an answer. Another program may have written in the file
            turn.setdefault("answer", "")
        self.title, self.title_manual = tame(data.get("title", "")), data.get("title_manual", False)
        self.created_at = data.get("created_at") or (transcript.entries[0].at if transcript.entries else self.created_at)
        self.updated_at, self.branch, self.reviewed = data.get("updated_at") or 0.0, data.get("branch", ""), data.get("reviewed", 0)
        self.seen = Seen(data.get("seen") if transcript.entries and not transcript.damaged else None)
        self._add_missing()

    @classmethod
    def load(cls, ws_root: str | Path, session_id: str) -> Session:
        """FileNotFoundError when there is no such session. Nothing is written, because another koda may be at work in it."""
        s = cls(ws_root, session_id)
        with suppress(FileNotFoundError):
            s._identity = s._lock.lstat()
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
            if not _session_name(id):
                continue
            s = cls(root, id)
            if s.path.exists() or s.transcript.path.exists():
                continue
            try:
                moved |= s._move_from(old)
            except (*_DAMAGED, SessionBusy):
                continue
        return moved

    def _move_from(self, old: Path) -> bool:
        path, log, lock = (old / f"{self.id}.{ext}" for ext in ("json", "jsonl", "lock"))
        had_lock = lock.exists()
        with _session_lock(lock, removing=True):
            moved = False
            try:
                data = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}
                told = Transcript.load(log) if log.is_file() else Transcript()
                if not told.intact:
                    return False          # never remove the only copy of a damaged log
                at = (path if path.is_file() else log).stat().st_mtime
                if history := data.pop("history", None):
                    if len(history) % 2:
                        return False
                    told.path = None       # convert the oldest format in memory, never append to its source
                    pairs = zip(history[::2], history[1::2])
                    data["turns"] = [{"at": at, "task": q["content"], "answer": a["content"]} for q, a in pairs]
                    for t in data["turns"]:
                        told.user(t["task"])
                        told.ai(AIMessage(t["answer"]))
                        told.end()
                for e in told.entries:
                    if e.kind in ("head", "facts"):         # a system prompt can have come with the repository
                        e.kind, e.data = "gone", {}         # references to later entries keep their meaning
                told.path = self.transcript.path
                self._set({"updated_at": at, **data, "reviewed": len(data.get("turns", []))}, told)
                with _session_lock(self._lock, removing=True):
                    if self.path.exists() or told.path.exists():
                        return False
                    try:
                        self._write()
                        moved = True
                    finally:
                        # Neither destination existed on entry. Even a partial copy would prevent the next attempt.
                        if not moved:
                            for unfinished in (self.path, told.path, self.path.with_suffix(".tmp")):
                                unfinished.unlink(missing_ok=True)
                    for name in (path, log):
                        with suppress(OSError):         # a koda in a container has left them as root
                            name.unlink()
                return True
            finally:
                if moved or not had_lock:
                    with suppress(OSError):
                        lock.unlink()

    @staticmethod
    def _files(ws_root: str | Path) -> list[Path]:
        return [p for p in (store_of(Path(ws_root).resolve()) / "sessions").glob("*.json*") if p.suffix in (".json", ".jsonl") and _session_name(p.stem)]

    @classmethod
    def files(cls, ws_root: str | Path) -> list[Path]:
        """The stored sessions of a folder."""
        return [p for p in cls._files(ws_root) if p.suffix == ".json"]

    def revision(self) -> _Revision:
        """The metadata is replaced on save, but a turn can also append to the log alone."""
        def identity(path: Path) -> tuple[int, ...] | None:
            try:
                st = path.stat()
            except FileNotFoundError:
                return None
            return st.st_dev, st.st_ino, st.st_mtime_ns, st.st_ctime_ns, st.st_size

        return identity(self.path), identity(self.transcript.path)

    @classmethod
    def delete(cls, ws_root: str | Path, session_id: str, *, expected: _Revision | None = None) -> bool:
        """Whether there was one to delete. SessionBusy: another koda is at work in it."""
        if not _session_name(session_id):
            return False
        s = cls(ws_root, session_id)
        with _session_lock(s._lock, removing=True):
            if expected is not None and s.revision() != expected:
                raise SessionBusy(phrase("session.changed_not_deleted", session=session_id))
            files = [p for p in (s.path, s.transcript.path) if p.is_file()]
            for p in files:
                p.unlink(missing_ok=True)
            for part in ("artifacts", "agents"):
                folder = store_of(s.root).resolve() / part / session_id
                if folder.resolve() == folder:      # a store in the workspace can have come with the repository, and a link leads anywhere
                    shutil.rmtree(folder, ignore_errors=True)
            s._lock.unlink()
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
        """What a list shows of each session, the newest first. updated: when something was last said in it. left: koda was closed in the middle of its last turn. A damaged file is passed over."""
        out, folder = [], store_of(Path(ws_root).resolve()) / "sessions"
        for id in cls.list_ids(ws_root):
            try:
                try:
                    data = json.loads((folder / f"{id}.json").read_text(encoding="utf-8"))
                    ended = data["turns"] and "answer" in data["turns"][-1]
                except (FileNotFoundError, ValueError):
                    ended = False
                if ended:
                    row, left = cls._summary(id, data), cls._left(data["turns"])
                else:           # only the log says what has become of it. It takes longer to read
                    row, left = (s := cls.load(ws_root, id)).summary(), s.left
                if row["turns"]:
                    out.append({**row, "left": left})
            except _DAMAGED:
                continue
        return sorted(out, key=lambda s: s["updated"], reverse=True)
