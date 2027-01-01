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
from .undo import undo_mark

_FINDINGS = ("job", "over", "crew", "verify", "doubt", "memo")      # notes that hold a result, or what the agent has written down
_HITS = 8
_AROUND = 160       # characters in front of a hit, and as many from there on


def _says(entry, results: dict[str, int] | None = None) -> tuple[str, str]:
    """(what the entry is, its text) for a reader. results: {id of a call: the step with its result}, which whoever finds the call is after."""
    d = entry.data
    if entry.kind == "user":
        return "User", d["text"]
    if entry.kind == "tool":
        return f"{d.get('name') or 'tool'} result", text_of(d["content"])
    if entry.kind == "ai":
        calls = "\n".join(f"{c['name']}({', '.join(f'{k}={_plain(v)}' for k, v in (c['args'] or {}).items())})"
                          + (f" → result [{results[c['id']]}]" if c["id"] in (results or {}) else "") for c in d.get("calls") or [])
        return "Call" if calls else "Answer", "\n".join(filter(None, [text_of(d.get("content") or ""), calls]))
    if entry.kind == "note":
        return "Note by koda", d["text"]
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
                    text = "\n".join(filter(None, [f"Request: {t.get('task', '')}", f"Answer: {t.get('answer', '')}", f"({again(t['ended'])})" if t.get("ended") else "", f"Done: {t['record']}" if t.get("record") else ""]))
                    if fit := _find(text, words):
                        doubt = " · verification failed" if t.get("verdict") == "fail" else ""
                        hits.append((fit, f"[{day} · {data.get('title') or p.stem}{doubt}{undo_mark(t)}] {_snippet(text, words)}"))
        return _best(hits)

    @tool
    def recall(query: str = "", step: int = -1, past_sessions: bool = False) -> str:
        """Searches the earlier part of this conversation. It can also find tool results, code and error messages that you no longer see, because a summary has replaced them for length.
        Do not look for workspace files here, use `search_text`. The files may have changed since.

        Args:
            query: The text to look for. With several words it finds the steps that have all of them. The results come with step numbers
            step: A step number. Shows the full text of that step
            past_sessions: When true, it looks in the requests and answers of earlier sessions in this workspace instead of this conversation
        """
        if step >= 0:
            if step >= len(transcript.entries) or not _says(transcript.entries[step])[0]:
                raise ToolException(f"There is no step {step}. Search with query first.")
            what, text = says(transcript.entries[step])
            return f"[{step}] {what}\n{text}"
        words = _folded(query).split()
        if not words:
            raise ToolException("Give either query or step.")
        places = [("the earlier sessions", before), ("this conversation", here)]
        (asked, look), (other, look_there) = places if past_sessions else reversed(places)
        found = ""
        if not (hits := look(words)) and (hits := look_there(words)):       # told only that it is not there, a model takes it for nowhere
            found = f"'{query}' is not in {asked} but in {other}.\n"
        if not hits:
            return f"'{query}' is not in this conversation{' and not in the earlier sessions either' if sessions() else ''}."
        more = f"\n(the latest {_HITS} of {len(hits)}. Add words to narrow it down)" if len(hits) > _HITS else ""
        return found + redact("\n".join(hits[:_HITS]))[0] + more

    return [recall]
