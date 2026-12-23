from __future__ import annotations

import fcntl
import json
import time
import uuid
from contextlib import contextmanager
from pathlib import Path

from langchain_core.messages import AIMessage

from .proc import Jobs
from .transcript import Transcript

KODA_DIR = ".koda"
_DOUBT = {"fail": "실패, 위 내용은 확인되지 않았다", "unverified": "확인하지 못함"}


class SessionBusy(RuntimeError):
    """Another koda is at work in this session."""


class Session:
    """A conversation in a workspace. <id>.jsonl is the transcript, written as it happens; <id>.json holds what lists and screens need: title, times, and each turn's request, answer and way back."""

    def __init__(self, ws_root: str | Path, session_id: str | None = None):
        self.root = Path(ws_root).resolve()
        self.id = session_id or uuid.uuid4().hex[:8]
        self.transcript = Transcript(self.path.with_suffix(".jsonl"))
        self.jobs = Jobs()              # commands that go on in the background, for as long as koda runs
        self.turns: list[dict] = []     # [{"task","answer","verdict","record","worked","undo"}]
        self.reviewed = 0               # turns that have been looked through for things to remember
        self.title = ""                 # LLM 이 지은 세션 제목. langfuse trace 이름·세션 패널에 쓴다
        self.title_tries = 0            # 제목 생성 시도 횟수 (세션당 최대 2회)
        self.title_manual = False       # /rename 수동 제목. 다른 제목이 덮지 않는다
        self.created_at = time.time()
        self.updated_at = 0.0           # 마지막 답변을 받은 시각. 세션 목록의 시간 표시·정렬 기준이다
        self.branch = ""                # 이 세션이 작업한 git 브랜치 (턴마다 갱신, 저장소가 아니면 빈 값)
        self.base_commit = ""           # 세션 시작 시점의 HEAD. 이 세션이 만든 변경의 기준점이다

    @property
    def path(self) -> Path:
        return self.root / KODA_DIR / "sessions" / f"{self.id}.json"

    @contextmanager
    def working(self):
        """Holds the session for one turn. Two windows can have the same one open: the second waits its turn with an error, and what the other has added meanwhile is read first."""
        lock = self.path.with_suffix(".lock")
        lock.parent.mkdir(parents=True, exist_ok=True)
        with open(lock, "w") as f:
            try:
                fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                raise SessionBusy(f"세션 {self.id} 은(는) 다른 koda 창에서 작업 중입니다. 그쪽이 끝난 뒤에 다시 보내거나 새 세션에서 하세요") from None
            if self.transcript.outdated:
                self.__dict__.update({k: v for k, v in vars(Session.load(self.root, self.id)).items() if k != "jobs"})
            yield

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
        self.turns.append({"task": task, "answer": answer, "verdict": verdict, "record": record, "worked": list(worked), "undo": undo})
        self.updated_at = time.time()

    def save(self) -> Path:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        data = json.dumps(
            {"id": self.id, "title": self.title, "title_tries": self.title_tries,
             "title_manual": self.title_manual, "created_at": self.created_at,
             "updated_at": self.updated_at, "branch": self.branch, "base_commit": self.base_commit, "reviewed": self.reviewed,
             "turns": self.turns},
            ensure_ascii=False, indent=1,
        )
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(data, encoding="utf-8")
        tmp.replace(self.path)  # 원자적 교체
        return self.path

    @classmethod
    def load(cls, ws_root: str | Path, session_id: str) -> "Session":
        """FileNotFoundError when there is no such session. A session whose first turn was cut off has a transcript only."""
        s = cls(ws_root, session_id)
        log = s.path.with_suffix(".jsonl")
        if not s.path.is_file() and log.is_file():
            s.created_at = log.stat().st_mtime
            s.transcript = Transcript.load(log)
            return s
        data = json.loads(s.path.read_text(encoding="utf-8"))
        s.turns = data.get("turns", [])
        s.title = data.get("title", "")
        s.title_tries = data.get("title_tries", 0)
        s.title_manual = data.get("title_manual", False)
        s.created_at = data.get("created_at") or s.path.stat().st_mtime
        s.updated_at = data.get("updated_at") or (s.path.stat().st_mtime if s.turns else 0.0)
        s.branch = data.get("branch", "")
        s.base_commit = data.get("base_commit", "")
        s.reviewed = data.get("reviewed", len(s.turns))     # an older koda looked through every turn at once
        if log.is_file():
            s.transcript = Transcript.load(log)
        elif data.get("history"):
            s._from_history(data["history"])
        return s

    def _from_history(self, history: list[dict]) -> None:
        """A session of an older koda, which kept only questions and answers."""
        pairs = [(q["content"], a["content"]) for q, a in zip(history[::2], history[1::2])]
        for question, answer in pairs:
            self.transcript.user(question)
            self.transcript.ai(AIMessage(answer))
        asked = [t["task"] for t in self.turns]
        if asked[-len(pairs):] == [q for q, _ in pairs]:
            for t, (_, answer) in zip(self.turns[-len(pairs):], pairs):
                t["answer"] = answer
        else:       # the older turns were replaced by a summary
            self.turns = [{"task": q, "answer": a, "verdict": None, "record": "", "undo": None} for q, a in pairs]

    @classmethod
    def delete(cls, ws_root: str | Path, session_id: str) -> bool:
        """저장된 세션 파일을 삭제한다. 있었으면 True."""
        path = cls(ws_root, session_id).path
        files = [p for p in (path, path.with_suffix(".jsonl")) if p.is_file()]
        for p in [*files, path.with_suffix(".lock")]:
            p.unlink(missing_ok=True)
        return bool(files)

    @classmethod
    def list_ids(cls, ws_root: str | Path) -> list[str]:
        d = Path(ws_root).resolve() / KODA_DIR / "sessions"
        return sorted({p.stem for p in d.glob("*.json*") if p.suffix in (".json", ".jsonl")}) if d.is_dir() else []

    @classmethod
    def summaries(cls, ws_root: str | Path) -> list[dict]:
        """세션 목록용 요약 [{id, title, turns, first_task, branch, answered, updated}], 마지막 답변순. answered 는 마지막 답변 시각(없으면 0), updated 는 정렬 기준이다. 깨진 파일은 건너뛴다."""
        d = Path(ws_root).resolve() / KODA_DIR / "sessions"
        if not d.is_dir():
            return []
        out = []
        for p in d.glob("*.json"):
            try:
                data = json.loads(p.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            turns = data.get("turns") or []
            mtime = p.stat().st_mtime
            answered = data.get("updated_at") or (mtime if turns else 0.0)   # 구버전 파일은 mtime 으로 대신한다
            out.append({"id": p.stem, "title": data.get("title", ""), "turns": len(turns),
                        "first_task": (turns[0].get("task") if turns else "") or "",
                        "branch": data.get("branch", ""),
                        "answered": answered, "updated": answered or data.get("created_at") or mtime})
        return sorted(out, key=lambda s: s["updated"], reverse=True)
