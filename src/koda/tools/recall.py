"""Looking back: steps of this conversation that a record has replaced, and earlier sessions in the same workspace. Plain text search, no model and no index."""
from __future__ import annotations

import json
import unicodedata
from contextlib import suppress
from datetime import datetime

from langchain_core.tools import ToolException, tool

from ..artifacts import redact
from ..facts import again
from ..transcript import Transcript, text_of

_FINDINGS = ("job", "over", "crew", "verify", "doubt", "memo")      # notes that hold a result, or what the agent has written down
_HITS = 8
_AROUND = 160       # characters in front of a hit, and as many from there on


def _says(entry, results: dict[str, int] | None = None) -> tuple[str, str]:
    """(what the entry is, its text) for a reader. results: {id of a call: the step with its result}, which whoever finds the call is after."""
    d = entry.data
    if entry.kind == "user":
        return "사용자", d["text"]
    if entry.kind == "tool":
        return f"{d.get('name') or '도구'} 결과", text_of(d["content"])
    if entry.kind == "ai":
        calls = "\n".join(f"{c['name']}({', '.join(f'{k}={_plain(v)}' for k, v in (c['args'] or {}).items())})"
                          + (f" → 결과 [{results[c['id']]}]" if c["id"] in (results or {}) else "") for c in d.get("calls") or [])
        return "호출" if calls else "답", "\n".join(filter(None, [text_of(d.get("content") or ""), calls]))
    if entry.kind == "note":
        return "koda 의 안내", d["text"]
    return "", ""


def _plain(value) -> str:
    """An argument as it was meant: in JSON every quote of a piece of code would have a backslash in front."""
    if isinstance(value, list):
        return "\n".join(map(_plain, value))
    return "\n".join(f"{k}: {_plain(v)}" for k, v in value.items()) if isinstance(value, dict) else str(value)


def _folded(text: str) -> str:
    """Mac programs write Korean file names in decomposed letters, people do not."""
    return unicodedata.normalize("NFC", text).lower()


def _snippet(text: str, words: list[str]) -> str:
    """The place where the words stand together, or else where the longest of them stands."""
    text = unicodedata.normalize("NFC", text)
    low = text.lower()
    at = next((i for w in (" ".join(words), max(words, key=len)) if (i := low.find(w)) >= 0), 0)
    start, end = max(0, at - _AROUND), at + _AROUND
    return ("…" if start else "") + " ".join(text[start:end].split()) + ("…" if end < len(text) else "")


def _find(text: str, words: list[str]) -> int:
    """2 when the words stand together as they were asked for, 1 when all of them are there, 0 otherwise."""
    low = _folded(text)
    return 2 if " ".join(words) in low else int(all(w in low for w in words))


def _best(hits: list[tuple[int, str]]) -> list[str]:
    return [text for fit in (2, 1) for f, text in hits if f == fit]


def make_recall_tool(transcript: Transcript, sessions=list, own_id: str = "") -> list:
    """sessions: gives the files of all sessions of the workspace."""

    def says(e) -> tuple[str, str]:
        results = {}
        for later in transcript.entries[e.n + 1:] if e.kind == "ai" else []:
            if later.kind == "ai":          # some servers number the calls of every reply from 0
                break
            if later.kind == "tool":
                results[later.data["call"]] = later.n
        return _says(e, results)

    def here(words: list[str]) -> list[str]:
        hits = []
        for e in reversed(transcript.entries):
            what, text = _says(e)
            own = e.data.get("name") == "recall" or any(c["name"] == "recall" for c in e.data.get("calls") or [])
            if what and (e.kind != "note" or e.data["note"] in _FINDINGS) and not own and (fit := _find(text, words)):
                hits.append((fit, f"[{e.n}] {what}: {_snippet(says(e)[1], words)}"))
        return _best(hits)

    def before(words: list[str]) -> list[str]:
        files = sorted((p for p in sessions() if p.stem != own_id), key=lambda p: p.stat().st_mtime, reverse=True)
        hits = []
        for p in files:
            with suppress(OSError, ValueError, TypeError, AttributeError):          # a damaged file costs its own hits
                data = json.loads(p.read_text(encoding="utf-8"))
                day = datetime.fromtimestamp(data.get("updated_at") or p.stat().st_mtime).strftime("%Y-%m-%d")
                for t in reversed(data.get("turns") or []):
                    text = "\n".join(filter(None, [f"요청: {t.get('task', '')}", f"답: {t.get('answer', '')}", f"({again(t['ended'])})" if t.get("ended") else "", f"한 일: {t['record']}" if t.get("record") else ""]))
                    if fit := _find(text, words):
                        doubt = " · 검증 실패" if t.get("verdict") == "fail" else ""
                        hits.append((fit, f"[{day} · {data.get('title') or p.stem}{doubt}] {_snippet(text, words)}"))
        return _best(hits)

    @tool
    def recall(query: str = "", step: int = -1, past_sessions: bool = False) -> str:
        """이 대화의 앞부분에서 찾는다. 길이 때문에 요약으로 바뀌어 더는 보이지 않는 도구 결과, 코드, 오류 문구도 찾을 수 있다.
        워크스페이스 파일은 여기서 찾지 말고 `search_text` 를 써라. 파일은 그 뒤에 바뀌었을 수 있다.

        Args:
            query: 찾을 글자. 여러 단어면 모두 들어 있는 단계를 찾는다. 결과에는 단계 번호가 붙는다
            step: 단계 번호. 그 단계의 전문을 본다
            past_sessions: true 면 이 대화 대신 이 워크스페이스의 지난 세션에서 요청과 답을 찾는다
        """
        if step >= 0:
            if step >= len(transcript.entries) or not _says(transcript.entries[step])[0]:
                raise ToolException(f"단계 {step} 은(는) 없다. query 로 먼저 찾아라.")
            what, text = says(transcript.entries[step])
            return f"[{step}] {what}\n{text}"
        words = _folded(query).split()
        if not words:
            raise ToolException("query 나 step 중 하나를 주어라.")
        places = [("지난 세션", before), ("이 대화", here)]
        (asked, look), (other, look_there) = places if past_sessions else reversed(places)
        found = ""
        if not (hits := look(words)) and (hits := look_there(words)):       # told only that it is not there, a model takes it for nowhere
            found = f"'{query}' 이(가) {asked}에는 없고 {other}에 있다.\n"
        if not hits:
            return f"'{query}' 이(가) 이 대화에{'도 지난 세션에도' if sessions() else ''} 없다."
        more = f"\n(전체 {len(hits)}건 중 최근 {_HITS}건. 단어를 더해 좁혀라)" if len(hits) > _HITS else ""
        return found + redact("\n".join(hits[:_HITS]))[0] + more

    return [recall]
