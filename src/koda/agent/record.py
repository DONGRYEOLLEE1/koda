"""The beginning of a conversation that no longer fits, as a record: what the user and the agent said word for word and in order, each tool call as one line, and a way back to everything that was left out.

No model writes it. In published comparisons, one of them with the model koda is mostly used with, such a record kept more facts and more of what had been agreed than a summary the model wrote itself. It costs no waiting, does not drift from one time to the next, and only grows at its end, so most of it stays in a server's cache.
"""
from __future__ import annotations

import json
import re

from ..prompts import load_prompt
from ..transcript import Entry, Transcript, text_of
from .toollog import EDIT_TOOLS, SHELL_TOOLS

_ARG, _OUTCOME, _WHY = 160, 120, 140
_REPEATED = 6000            # characters up to which the running request stands at the end once more
_EXIT = re.compile(r"^exit_code=-?\d+")
_KEPT_NOTES = ("verify", "no_work", "job", "doubt", "stopped", "undone")     # what koda told the agent and still matters


def _flat(text: str, limit: int) -> str:
    text = " ".join(text.split())
    return text[:limit] + "…" if len(text) > limit else text


def _argument(call: dict) -> str:
    args = call["args"] if isinstance(call["args"], dict) else {}
    if call["name"] in EDIT_TOOLS or call["name"] == "read_file":
        rest = {k: v for k, v in args.items() if k in ("offset", "limit", "start_line", "end_line")}
        return _flat(", ".join([str(args.get("path") or args.get("file_path") or ""), *(f"{k}={v}" for k, v in rest.items())]), _ARG)
    if call["name"] in SHELL_TOOLS:
        return "`" + _flat(str(args.get("command") or args.get("cmd") or ""), _ARG) + "`"
    return _flat(json.dumps(args, ensure_ascii=False)[1:-1], _ARG)


def _outcome(call: dict, text: str) -> str:
    """One look at a result: how a command ended, what an edit did, or how the text begins."""
    if m := _EXIT.match(text):
        lines = [ln for ln in text[m.end():].splitlines() if ln.strip()]
        return m.group(0) + (f" · {_flat(lines[-1], _OUTCOME)}" if lines else "")       # a test run reports at its end
    if call["name"] == "read_file" and not text.startswith("오류"):
        return f"{len(text.splitlines())}줄 읽음"
    return _flat(next((ln for ln in text.splitlines() if ln.strip()), "(출력 없음)"), _OUTCOME)


def _why(thinking: str) -> str:
    """The last sentence of a thought, which is mostly the decision."""
    last = " ".join(thinking.split())[-400:]
    parts = re.split(r"(?<=[.!?。])\s+", last)
    return _flat(parts[-1] if len(parts[-1]) > 20 or len(parts) < 2 else " ".join(parts[-2:]), _WHY)


def lines(entries: list[Entry], thoughts: bool = True) -> list[str]:
    """One item per thing that happened, each with the number recall() takes. thoughts: with the reason of a step that came without a word."""
    results: dict[int, dict[str, Entry]] = {}
    at = -1
    for e in entries:           # ids can start again with every reply, so a result belongs to the reply in front of it
        if e.kind == "ai":
            at = e.n
        elif e.kind == "tool":
            results.setdefault(at, {})[e.data["call"]] = e
    out = []
    for e in entries:
        d = e.data
        if e.kind == "user":
            out.append(f"[{e.n}] 사용자: {d['text']}")
        elif e.kind == "note" and d["note"] in _KEPT_NOTES:
            out.append(f"[{e.n}] {_flat(d['text'], 600)}")
        elif e.kind == "ai":
            said = text_of(d.get("content") or "").strip()
            if said:
                out.append(f"[{e.n}] koda: {said}")
            elif thoughts and d.get("calls") and (why := _why(d.get("thinking") or "")):
                out.append(f"[{e.n}] (생각) {why}")
            for c in d.get("calls") or []:
                r = results.get(e.n, {}).get(c["id"])
                out.append(f"[{r.n if r else e.n}] {c['name']}({_argument(c)}) → {_outcome(c, text_of(r.data['content'])) if r else '결과 없음'}")
    return out


def compose(transcript: Transcript, first: int, current: int, extra: str = "", thoughts: bool = True) -> str:
    """The text that stands for everything before entry `first`. current: entry of the running request, or a position after the end when none runs."""
    gone = transcript.entries[:first]
    text = load_prompt("record_head") + "\n\n" + "\n".join(lines(gone, thoughts))
    if request := next((e for e in gone if e.n == current), None):
        words = request.data["text"]
        text += f"\n\n(koda: 기록은 여기까지다. 지금 하고 있는 요청은 [{current}] 이고 아직 끝나지 않았다. 처음부터 다시 하지 말고 이어서 하라."
        text += f" 요청 원문:)\n\n{words}" if len(words) <= _REPEATED else f" 요청이 길어 다시 싣지 않았다. 위 [{current}] 을 보라.)"
    return f"{text}\n\n{extra}".strip()
