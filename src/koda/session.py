from __future__ import annotations

import fcntl
import json
import os
import re
import shutil
import threading
import time
import uuid
from contextlib import contextmanager
from pathlib import Path

from langchain_core.messages import AIMessage

from . import trust
from .config import mark, store_of
from .proc import Jobs, survivors
from .seen import Seen
from .textfile import tame
from .tools import SAFE_TOOLS
from .transcript import Transcript


def _older(root: Path) -> Path:
    """Where a koda before this one kept its sessions. They can still be opened and go on in the new place, once the user has said that they are theirs."""
    return root / ".koda" / "sessions"


def _is_theirs(root: Path) -> bool:
    return _older(root).is_dir() and bool(trust.answer(root))


def _files(ws_root: str | Path) -> list[Path]:
    root = Path(ws_root).resolve()
    places = [(store_of(root) / "sessions", (".json", ".jsonl")), *([(_older(root), (".json",))] if _is_theirs(root) else [])]
    return [p for d, kinds in places if d.is_dir() for p in d.glob("*.json*") if p.suffix in kinds]


_SURROGATE = re.compile("[\ud800-\udfff]")
_DAMAGED = (OSError, ValueError, AttributeError, TypeError, KeyError)       # what reading a session file can raise that is not one: [], null, half a file
_DOUBT = {"fail": "실패, 위 내용은 확인되지 않았다", "unverified": "확인하지 못함"}


def _taken(lock) -> bool:
    """Whether the lock is now ours. It goes when the file is closed, also when koda is killed."""
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except (BlockingIOError, PermissionError):
        return False
    except OSError:         # a disk without locks, such as an NFS without lockd
        pass
    return True


def _in_use(lock: Path) -> bool:
    try:
        with open(lock, "r+") as f:
            return not _taken(f)
    except OSError:         # nobody has ever been at work, or it is not the user's
        return False


def _first_turn_cut_off(log: Path) -> dict:
    """What a list shows of a session that was killed before its first turn was stored."""
    with open(log, encoding="utf-8", errors="replace") as f:
        first = next((d for line in f if (d := json.loads(line)).get("kind") == "user"), None)
    return {"turns": [{"task": first["text"]}], "updated_at": log.stat().st_mtime} if first else {}


def _book(root: Path) -> Path:
    return store_of(root) / "running"


class SessionBusy(RuntimeError):
    """Another koda is at work in this session."""


class Session:
    """A conversation in a workspace, kept in koda's own store (config.store_of). <id>.jsonl is the transcript, written as it happens; <id>.json holds what lists and screens need: title, times, and each turn's request, answer and way back."""

    def __init__(self, ws_root: str | Path, session_id: str | None = None):
        self.root = Path(ws_root).resolve()
        self.id = session_id or uuid.uuid4().hex[:8]
        self.path = store_of(self.root) / "sessions" / f"{self.id}.json"
        self.transcript = Transcript(self.path.with_suffix(".jsonl"))
        self.jobs = Jobs(_book(self.root))      # commands that go on in the background, for as long as koda runs
        self.seen = Seen()              # and what the agent has read of the files
        self.moving = threading.Lock()  # held while an undo puts files back
        self.turns: list[dict] = []     # [{"at","task","answer","verdict","record","undo","request"}], request: its entry in the log
        self.reviewed = 0               # turns that have been looked through for things to remember
        self.title = ""                 # LLM 이 지은 세션 제목. langfuse trace 이름·세션 패널에 쓴다
        self.title_tries = 0            # 제목 생성 시도 횟수 (세션당 최대 2회)
        self.title_manual = False       # /rename 수동 제목. 다른 제목이 덮지 않는다
        self.created_at = time.time()
        self.updated_at = 0.0           # 마지막 답변을 받은 시각. 세션 목록의 시간 표시·정렬 기준이다
        self.branch = ""                # 이 세션이 작업한 git 브랜치 (턴마다 갱신, 저장소가 아니면 빈 값)
        self.base_commit = ""           # 세션 시작 시점의 HEAD. 이 세션이 만든 변경의 기준점이다
        self._stamp = 0                 # of the .json as this process last read or wrote it
        self._held = False              # this process is at work in the session

    @contextmanager
    def working(self):
        """Holds the session for one turn, until it is stored. Two windows can have the same one open: the second waits its turn with an error, and what the other has added meanwhile is read first."""
        if self._held:          # by whoever plays this turn
            yield
            return
        self._lock.parent.mkdir(parents=True, exist_ok=True)
        with open(self._lock, "w") as f:
            ours = _taken(f) or time.sleep(0.05) or _taken(f)       # who only asks whether somebody is at work holds it for a moment too
            if not ours or self._left != self._lock and _in_use(self._left):
                raise SessionBusy(f"세션 {self.id} 은(는) 다른 koda 창에서 작업 중입니다. 그쪽이 끝난 뒤에 다시 보내거나 새 세션에서 하세요")
            if self.transcript.outdated or not self.transcript.path.is_file() and self._left.with_suffix(".jsonl").is_file():
                self.__dict__.update({k: v for k, v in vars(Session.load(self.root, self.id, held=True)).items() if k not in ("jobs", "seen", "moving", "_held")})
            self._held = True
            try:
                if (start := self.transcript.unfinished) >= 0:      # mend() ends that turn in the log, so what stands here for it has to be on disk first
                    self.turns[:] = [t for t in self.turns if t.get("cut_off") != start]
                    self._show_cut_off(held=True)
                    self.save()
                    steps = [e for e in self.transcript.entries[start:] if e.kind in ("ai", "tool")]
                    if self._stored(start) and steps and steps[-1].kind == "ai" and not steps[-1].data["calls"]:
                        self.transcript.end()
                    else:       # also one that is stored, but broke off where the log could take no more
                        self.transcript.mend()
                yield
            finally:
                self._held = False

    @property
    def history(self) -> list[dict]:
        """What was said, for the screen: [{"role": "user"|"assistant", "content": str}]."""
        out = []
        for t in self.turns:
            out.append({"role": "user", "content": t["task"]})
            doubt = _DOUBT.get(t.get("verdict") or "")
            out.append({"role": "assistant", "content": f"{t.get('answer', '')}\n\n(koda 검증: {doubt})" if doubt else t.get("answer", "")})
        return out

    def add_turn(self, task: str, answer: str, verdict: str | None = None, record: str = "", undo: dict | None = None) -> None:
        """record: what koda saw the turn do. undo: what taking its edits back needs (session_turn)."""
        self.updated_at = time.time()
        self.turns.append({"at": self.updated_at, "task": task, "answer": answer, "verdict": verdict, "record": record, "undo": undo, "request": self.transcript.unfinished})

    def _take_over(self) -> None:
        """Another window has saved this session since: its turns come first, then the ones only this window has. A turn that was taken back stays taken back."""
        try:
            theirs = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        have = {t.get("at"): t for t in self.turns}
        turns = theirs.get("turns", [])
        for t in turns:
            own = have.get(t.get("at")) or {}
            newer = own.get("undone") and not t.get("undone") or {*own.get("undone_by", ())} - {*t.get("undone_by", ())}
            t.update({mark: True for mark in ("undone", "skipped") if own.get(mark)})
            if "kept" in own and (newer or "kept" not in t):
                t["kept"] = own["kept"]
            if own.get("undone_by"):
                t["undone_by"] = sorted({*t.get("undone_by", ()), *own["undone_by"]})
        known = {(t.get("at"), t.get("cut_off")) for t in turns}
        self.turns[:] = [*turns, *(t for t in self.turns if (t.get("at"), t.get("cut_off")) not in known and (self._held or "cut_off" not in t))]       # for a window that only looks on, what was cut off may be finished by now
        self.reviewed = max(self.reviewed, theirs.get("reviewed", 0))
        if not self.title or theirs.get("title_manual") and not self.title_manual:
            self.title, self.title_manual = theirs.get("title", ""), theirs.get("title_manual", False)
        self.updated_at = max(self.updated_at, theirs.get("updated_at") or 0.0)

    def save(self) -> Path:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        if self.path.is_file() and self.path.stat().st_mtime_ns != self._stamp:
            self._take_over()
        elsewhere = not self._held and self._busy()         # what stands here for the turn of the other window is not to be kept
        data = json.dumps(
            {"id": self.id, "title": self.title, "title_tries": self.title_tries,
             "title_manual": self.title_manual, "created_at": self.created_at,
             "updated_at": self.updated_at, "branch": self.branch, "base_commit": self.base_commit, "reviewed": self.reviewed, "seen": self.seen.kept(),
             "turns": [t for t in self.turns if not (elsewhere and "cut_off" in t)]},
            ensure_ascii=False, indent=1,
        )
        tmp = self.path.with_suffix(".tmp")
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(_SURROGATE.sub(lambda m: f"\\u{ord(m[0]):04x}", data))      # half a character, as from a file name of another system, is valid in JSON only when it is written out
            f.flush()
            os.fsync(f.fileno())        # or the name could point at an empty file after a power cut
        tmp.replace(self.path)  # 원자적 교체
        self.transcript.keep()
        mark(self.root)
        self._stamp = self.path.stat().st_mtime_ns
        return self.path

    @classmethod
    def load(cls, ws_root: str | Path, session_id: str, held: bool = False) -> "Session":
        """FileNotFoundError when there is no such session. A session whose first turn was cut off has a transcript only. held: this process is at work in it."""
        s = cls(ws_root, session_id)
        log, meta = s.path.with_suffix(".jsonl"), s.path
        if not meta.is_file() and _is_theirs(s.root):
            meta = _older(s.root) / meta.name
        if not meta.is_file() and log.is_file():
            s.transcript = Transcript.load(log)
            s.created_at = s.transcript.entries[0].at if s.transcript.entries else log.stat().st_mtime
            s._show_cut_off(held)
            return s
        s._stamp = meta.stat().st_mtime_ns if meta == s.path else 0
        try:
            data = json.loads(meta.read_text(encoding="utf-8"))
        except ValueError:          # half a file. The conversation itself is in the log
            if not log.is_file():
                raise
            data = {}
        s.turns = data.get("turns", [])
        s.title = tame(data.get("title", ""))
        s.title_tries = data.get("title_tries", 0)
        s.title_manual = data.get("title_manual", False)
        s.created_at = data.get("created_at") or meta.stat().st_mtime
        s.updated_at = data.get("updated_at") or (meta.stat().st_mtime if s.turns else 0.0)
        s.branch = data.get("branch", "")
        s.base_commit = data.get("base_commit", "")
        s.reviewed = data.get("reviewed", len(s.turns))     # an older koda looked through every turn at once
        if log.is_file():
            s.transcript = Transcript.load(log)
        elif (left := _older(s.root) / log.name).is_file() and _is_theirs(s.root):      # by a koda that could not write into its home folder, as in a container
            s.transcript.entries = Transcript.load(left).entries
            for e in s.transcript.entries:
                if e.kind in ("head", "facts"):     # the system prompt is written anew, because this one can have come with the repository. Its place stays: entries point at others by number
                    e.kind, e.data = "gone", {}
        if s.transcript.entries:        # without them the agent knows nothing of the files either
            s.seen = Seen(data.get("seen"))
        if data.get("history"):
            s._from_history(data["history"])
        s._show_cut_off(held)
        return s

    @classmethod
    def files(cls, ws_root: str | Path) -> list[Path]:
        """The stored sessions of a folder, each once: one of an older koda that has gone on lies in both places."""
        return list({p.stem: p for p in reversed(_files(ws_root)) if p.suffix == ".json"}.values())

    @property
    def _lock(self) -> Path:
        return self.path.with_suffix(".lock")

    @property
    def _left(self) -> Path:
        """The lock of a koda that has the session in the workspace, because it cannot write into its home folder, as in a container."""
        return _older(self.root) / self._lock.name

    def _busy(self) -> bool:
        """Whether some koda is at work in this session."""
        return _in_use(self._lock) or _in_use(self._left)

    @property
    def elsewhere(self) -> str:
        """The copy with which an older koda has gone on since this one took the session over, else "". What was said there is not here."""
        copy, here = _older(self.root) / self.path.name, {t["at"] for t in self.turns if t.get("at")}
        try:
            data = json.loads(copy.read_text(encoding="utf-8")) if here and _is_theirs(self.root) else {}
            there = {at for t in data.get("turns", []) if (at := t.get("at"))}          # an older one does not note when a turn was, a koda in a container does
            return str(copy) if (there - here if there else data.get("updated_at", 0) > min(here, default=0)) else ""
        except _DAMAGED:
            return ""

    def _stored(self, start: int) -> bool:
        """Whether the turn that began at this entry is here with its end, which the log does not have when it could not be saved at once."""
        return any(t.get("request") == start and t["at"] >= self.transcript.entries[start].at for t in self.turns)      # a log that was deleted counts its entries anew

    def _show_cut_off(self, held: bool) -> None:
        """A turn is stored when it ends, so one that was cut off is only in the transcript. What stood on the screen of its answer stays, as in SessionTurn.interrupted()."""
        log, start = self.transcript, self.transcript.unfinished
        if start < 0 or self._stored(start) or any(t.get("cut_off") == start for t in self.turns):
            return
        steps = [c["name"] for e in log.entries[start:] if e.kind == "ai" for c in e.data.get("calls") or []]
        changed, verdict = any(name not in SAFE_TOOLS or name == "delegate" for name in steps), None
        if not held and self._busy():
            answer = "(다른 koda 창에서 작업 중이다.)"
        elif log.answer:        # it came, and only its check was missing
            answer, verdict = "\n\n".join(filter(None, [log.answered, log.answer])), "unverified" if changed else None
        else:
            refused = log.rejected
            said = [log.answered_before(refused.n), log.answer_in(start, refused.n + 1).strip()] if refused else [log.answered]
            when = "그 뒤의 일을 하던 도중에" if any(said) else f"도구를 {len(steps)}번 쓴 뒤 답이 나오기 전에" if steps else "답이 나오기 전에"
            answer, verdict = "\n\n".join(filter(None, [*said, f"({when} koda 가 꺼졌다. '계속해줘'라고 하면 이어서 한다.)"])), "fail" if refused else None
        self.turns.append({"task": log.asked, "answer": answer, "verdict": verdict, "record": "", "cut_off": start, "undo": self._way_back(start) if changed else None})
        self.updated_at = log.entries[-1].at or self.updated_at

    def _way_back(self, start: int) -> dict:
        """What /undo needs for a turn that koda did not survive. Whoever goes on with the session makes the record at once, before anything else changes the files. Who only looks makes it when it is asked for."""
        way = {"why": "도중에 koda 가 꺼진 턴이라 되돌릴 기록이 없다"}
        if snapshot := next((e.data for e in self.transcript.entries[start:] if e.kind == "snapshot"), None):
            way["lost"] = snapshot
            if self._held:
                from .session_turn import rescue        # which builds on this module
                rescue(self.root, way)
        return way

    def _from_history(self, history: list[dict]) -> None:
        """A session of an older koda, which kept only questions and answers. Nothing is written until it goes on."""
        pairs = [(q["content"], a["content"]) for q, a in zip(history[::2], history[1::2])]
        if not self.transcript.entries:
            old = Transcript()
            for question, answer in pairs:
                old.user(question)
                old.ai(AIMessage(answer))
                old.end()
            self.transcript.entries = old.entries
        asked = [t["task"] for t in self.turns]
        if asked[-len(pairs):] == [q for q, _ in pairs]:
            for t, (_, answer) in zip(self.turns[-len(pairs):], pairs):
                t["answer"] = answer
        else:       # the older turns were replaced by a summary
            self.turns = [{"task": q, "answer": a, "verdict": None, "record": "", "undo": None} for q, a in pairs]

    @classmethod
    def delete(cls, ws_root: str | Path, session_id: str) -> bool:
        """저장된 세션 파일을 삭제한다. 있었으면 True. SessionBusy: another koda is at work in it."""
        s = cls(ws_root, session_id)
        if s._busy():
            raise SessionBusy(f"세션 {session_id} 은(는) 다른 koda 창에서 작업 중이라 지우지 않았습니다")
        files = [p for d in (s.path.parent, _older(s.root)) for p in (d / f"{session_id}.json", d / f"{session_id}.jsonl") if p.is_file()]
        for p in [*files, s._lock, s._left]:
            p.unlink(missing_ok=True)
        for store in (store_of(s.root).resolve(), _older(s.root).parent):
            outputs = store / "artifacts" / session_id
            if outputs.resolve() == outputs:        # what lies in the workspace can have come with the repository, and a link or a name like .. leads anywhere
                shutil.rmtree(outputs, ignore_errors=True)
        return bool(files)

    @classmethod
    def newest(cls, ws_root: str | Path) -> str:
        """The id of the session that was worked in last, or ""."""
        files = _files(ws_root)
        return max(files, key=lambda p: p.stat().st_mtime_ns).stem if files else ""

    @classmethod
    def unfinished(cls, ws_root: str | Path) -> str:
        """How the newest session is called when koda was killed in the middle of its last turn, else ""."""
        if not (session_id := cls.newest(ws_root)):
            return ""
        try:
            s = cls.load(ws_root, session_id)
        except _DAMAGED:
            return ""
        if s._busy() or s.transcript.answer:
            return ""
        return (s.title or " ".join(s.transcript.entries[start].data["text"].split())[:40]) if (start := s.transcript.unfinished) >= 0 and not s._stored(start) else ""

    @staticmethod
    def left_running(ws_root: str | Path) -> str:
        """What the last koda has started here and could not end, because it was killed itself. For the user, else ""."""
        root, lines = Path(ws_root).resolve(), []
        for group, text, ports in survivors(_book(root), root):
            at = f" (포트 {', '.join(sorted(ports))})" if ports else ""
            lines.append(f"\n  {' '.join(tame(text).split())[:80]}{at}  끄려면: kill -- -{group}")
        return "지난번 koda 가 강제로 꺼지면서 끄지 못한 명령이 아직 돌고 있습니다." + "".join(lines) if lines else ""

    @classmethod
    def list_ids(cls, ws_root: str | Path) -> list[str]:
        return sorted({p.stem for p in _files(ws_root)})

    @classmethod
    def summaries(cls, ws_root: str | Path) -> list[dict]:
        """세션 목록용 요약 [{id, title, turns, first_task, branch, answered, updated}], 마지막 답변순. answered 는 마지막 답변 시각(없으면 0), updated 는 정렬 기준이다. 깨진 파일은 건너뛴다."""
        files = {}
        for p in _files(ws_root):       # koda's own store comes first, and the .json before the log
            if p.stem not in files or files[p.stem].suffix == ".jsonl" and p.suffix == ".json":
                files[p.stem] = p
        out = []
        for p in files.values():
            try:
                try:
                    data = json.loads(p.read_text(encoding="utf-8")) if p.suffix == ".json" else _first_turn_cut_off(p)
                except ValueError:
                    data = _first_turn_cut_off(p.with_suffix(".jsonl"))
                mtime, turns = p.stat().st_mtime, data.get("turns") or []
                answered = data.get("updated_at") or (mtime if turns else 0.0)   # 구버전 파일은 mtime 으로 대신한다
                out.append({"id": p.stem, "title": data.get("title", ""), "turns": len(turns),
                            "first_task": (turns[0].get("task") if turns else "") or "",
                            "branch": data.get("branch", ""),
                            "answered": answered, "updated": answered or data.get("created_at") or mtime})
            except _DAMAGED:
                continue
        return sorted(out, key=lambda s: s["updated"], reverse=True)
