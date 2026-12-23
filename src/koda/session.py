from __future__ import annotations

import fcntl
import json
import re
import shutil
import time
import uuid
from contextlib import contextmanager
from pathlib import Path

from langchain_core.messages import AIMessage

from .config import store_of
from .proc import Jobs
from .seen import Seen
from .tools import SAFE_TOOLS
from .transcript import Transcript


def _older(root: Path) -> Path:
    """Where a koda before this one kept its sessions. They can still be opened and go on in the new place."""
    return root / ".koda" / "sessions"


def _files(ws_root: str | Path) -> list[Path]:
    root = Path(ws_root).resolve()
    return [p for d, kinds in ((store_of(root) / "sessions", (".json", ".jsonl")), (_older(root), (".json",))) if d.is_dir() for p in d.glob("*.json*") if p.suffix in kinds]


_SURROGATE = re.compile("[\ud800-\udfff]")
_DAMAGED = (OSError, ValueError, AttributeError, TypeError, KeyError)       # what reading a session file can raise that is not one: [], null, half a file
_DOUBT = {"fail": "실패, 위 내용은 확인되지 않았다", "unverified": "확인하지 못함"}


def _taken(lock) -> bool:
    """Whether the lock is now ours. It goes when the file is closed, also when koda is killed."""
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        return False
    return True


def _first_turn_cut_off(log: Path) -> dict:
    """What a list shows of a session that was killed before its first turn was stored."""
    with open(log, encoding="utf-8", errors="replace") as f:
        first = next((d for line in f if (d := json.loads(line)).get("kind") == "user"), None)
    return {"turns": [{"task": first["text"]}], "updated_at": log.stat().st_mtime} if first else {}


class SessionBusy(RuntimeError):
    """Another koda is at work in this session."""


class Session:
    """A conversation in a workspace, kept in koda's own store (config.store_of). <id>.jsonl is the transcript, written as it happens; <id>.json holds what lists and screens need: title, times, and each turn's request, answer and way back."""

    def __init__(self, ws_root: str | Path, session_id: str | None = None):
        self.root = Path(ws_root).resolve()
        self.id = session_id or uuid.uuid4().hex[:8]
        self.path = store_of(self.root) / "sessions" / f"{self.id}.json"
        self.transcript = Transcript(self.path.with_suffix(".jsonl"))
        self.jobs = Jobs()              # commands that go on in the background, for as long as koda runs
        self.seen = Seen()              # and what the agent has read of the files
        self.turns: list[dict] = []     # [{"at","task","answer","verdict","record","worked","undo","request"}], request: its entry in the log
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
            if not (_taken(f) or time.sleep(0.05) or _taken(f)):        # who only asks whether somebody is at work holds it for a moment too
                raise SessionBusy(f"세션 {self.id} 은(는) 다른 koda 창에서 작업 중입니다. 그쪽이 끝난 뒤에 다시 보내거나 새 세션에서 하세요")
            if self.transcript.outdated:
                self.__dict__.update({k: v for k, v in vars(Session.load(self.root, self.id, held=True)).items() if k not in ("jobs", "seen", "_held")})
            self._held = True
            try:
                if (start := self.transcript.unfinished) >= 0:      # mend() ends that turn in the log, so what stands here for it has to be on disk first
                    self.turns[:] = [t for t in self.turns if t.get("cut_off") != start]
                    self._show_cut_off(held=True)
                    self.save()
                    if self._stored(start):
                        self.transcript.end()
                    else:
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

    def add_turn(self, task: str, answer: str, verdict: str | None = None, record: str = "", undo: dict | None = None, worked: list[str] = ()) -> None:
        """record: what koda saw the turn do. worked: checks that ended well. undo: what taking its edits back needs (session_turn)."""
        self.updated_at = time.time()
        self.turns.append({"at": self.updated_at, "task": task, "answer": answer, "verdict": verdict, "record": record, "worked": list(worked), "undo": undo, "request": self.transcript.unfinished})

    def _take_over(self) -> None:
        """Another window has saved this session since: its turns come first, then the ones only this window has. A turn that was taken back stays taken back."""
        try:
            theirs = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        have = {t.get("at"): t for t in self.turns}
        turns = theirs.get("turns", [])
        for t in turns:
            if (own := have.get(t.get("at"))) and own.get("undone"):
                t["undone"] = True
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
             "updated_at": self.updated_at, "branch": self.branch, "base_commit": self.base_commit, "reviewed": self.reviewed,
             "turns": [t for t in self.turns if not (elsewhere and "cut_off" in t)]},
            ensure_ascii=False, indent=1,
        )
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(_SURROGATE.sub(lambda m: f"\\u{ord(m[0]):04x}", data), encoding="utf-8")      # half a character, as from a file name of another system, is valid in JSON only when it is written out
        tmp.replace(self.path)  # 원자적 교체
        self.transcript.keep()
        self._stamp = self.path.stat().st_mtime_ns
        return self.path

    @classmethod
    def load(cls, ws_root: str | Path, session_id: str, held: bool = False) -> "Session":
        """FileNotFoundError when there is no such session. A session whose first turn was cut off has a transcript only. held: this process is at work in it."""
        s = cls(ws_root, session_id)
        log, meta = s.path.with_suffix(".jsonl"), s.path
        if not meta.is_file():
            meta = _older(s.root) / meta.name
        if not meta.is_file() and log.is_file():
            s.transcript = Transcript.load(log)
            s.created_at = s.transcript.entries[0].at if s.transcript.entries else log.stat().st_mtime
            s._show_cut_off(held)
            return s
        s._stamp = meta.stat().st_mtime_ns if meta == s.path else 0
        data = json.loads(meta.read_text(encoding="utf-8"))
        s.turns = data.get("turns", [])
        s.title = data.get("title", "")
        s.title_tries = data.get("title_tries", 0)
        s.title_manual = data.get("title_manual", False)
        s.created_at = data.get("created_at") or meta.stat().st_mtime
        s.updated_at = data.get("updated_at") or (meta.stat().st_mtime if s.turns else 0.0)
        s.branch = data.get("branch", "")
        s.base_commit = data.get("base_commit", "")
        s.reviewed = data.get("reviewed", len(s.turns))     # an older koda looked through every turn at once
        if log.is_file():
            s.transcript = Transcript.load(log)
        elif (left := _older(s.root) / log.name).is_file():     # by a koda that could not write into its home folder, as in a container
            s.transcript.entries = Transcript.load(left).entries
            for e in s.transcript.entries:
                if e.kind in ("head", "facts"):     # the system prompt is written anew, because this one can have come with the repository. Its place stays: entries point at others by number
                    e.kind, e.data = "gone", {}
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

    def _busy(self) -> bool:
        """Whether some koda is at work in this session."""
        if not self._lock.is_file():
            return False
        with open(self._lock, "r+") as f:
            return not _taken(f)

    def _stored(self, start: int) -> bool:
        """Whether the turn that began at this entry is here with its end, which the log does not have when it could not be saved at once."""
        return any(t.get("request") == start and t["at"] >= self.transcript.entries[start].at for t in self.turns)      # a log that was deleted counts its entries anew

    def _show_cut_off(self, held: bool) -> None:
        """A turn is stored when it ends, so one that was cut off is only in the transcript."""
        start = self.transcript.unfinished
        if start < 0 or self._stored(start) or any(t.get("cut_off") == start for t in self.turns):
            return
        steps = [c["name"] for e in self.transcript.entries[start:] if e.kind == "ai" for c in e.data.get("calls") or []]
        elsewhere, changed = not held and self._busy(), any(name not in SAFE_TOOLS for name in steps)
        said = "" if elsewhere else self.transcript.answer         # it came, and only its check was missing
        answer = "(다른 koda 창에서 작업 중이다.)" if elsewhere else said or f"({f'도구를 {len(steps)}번 쓴 뒤 ' if steps else ''}답이 나오기 전에 koda 가 꺼졌다. '계속해줘'라고 하면 이어서 한다.)"
        self.turns.append({"task": self.transcript.asked, "answer": answer, "verdict": "unverified" if said and changed else None, "record": "", "worked": [], "cut_off": start,
                           "undo": {"why": "도중에 koda 가 꺼진 턴이라 되돌릴 기록이 없다"} if changed else None})
        self.updated_at = self.transcript.entries[-1].at or self.updated_at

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
        for p in [*files, s._lock]:
            p.unlink(missing_ok=True)
        shutil.rmtree(store_of(s.root) / "artifacts" / session_id, ignore_errors=True)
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
                data = json.loads(p.read_text(encoding="utf-8")) if p.suffix == ".json" else _first_turn_cut_off(p)
                mtime, turns = p.stat().st_mtime, data.get("turns") or []
                answered = data.get("updated_at") or (mtime if turns else 0.0)   # 구버전 파일은 mtime 으로 대신한다
                out.append({"id": p.stem, "title": data.get("title", ""), "turns": len(turns),
                            "first_task": (turns[0].get("task") if turns else "") or "",
                            "branch": data.get("branch", ""),
                            "answered": answered, "updated": answered or data.get("created_at") or mtime})
            except _DAMAGED:
                continue
        return sorted(out, key=lambda s: s["updated"], reverse=True)
