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


# What a record gives up, one after the other, until it is short enough. Everything stays within reach of recall().
FULL, NO_THOUGHTS, OLD_WORK_COUNTED, OLD_ANSWERS_ONLY, LONG_TEXTS_CUT, OLDEST_TURNS_GONE = range(6)
_ANSWER, _TEXT, _LINES = 600, 1500, 150     # characters of an old answer, characters of an old request, newest calls of the running request that keep a line of their own


def _results(entries: list[Entry]) -> dict[tuple[int, str], Entry]:
    """{(reply, call id): result}. Ids can start again with every reply, so a result belongs to the reply in front of it."""
    out, at = {}, -1
    for e in entries:
        if e.kind == "ai":
            at = e.n
        elif e.kind == "tool":
            out[at, e.data["call"]] = e
    return out


def _counted(replies: list[Entry], results: dict) -> str:
    """The calls of a finished request in one line: what was changed, what was run last, how much was looked at."""
    calls = [(e, c) for e in replies for c in e.data.get("calls") or []]
    if not calls:
        return ""
    edited = dict.fromkeys(_argument(c) for _, c in calls if c["name"] in EDIT_TOOLS)
    ran = [(e, c) for e, c in calls if c["name"] == "run_command"]
    parts = [f"고친 파일: {_flat(', '.join(edited), 300)}"] if edited else []
    if ran:
        e, c = ran[-1]
        r = results.get((e.n, c["id"]))
        parts.append(f"명령 {len(ran)}번, 마지막은 {_argument(c)}" + (f" → {_outcome(c, text_of(r.data['content']))}" if r else ""))
    if rest := len(calls) - len(ran) - sum(c["name"] in EDIT_TOOLS for _, c in calls):
        parts.append(f"그 밖의 도구 {rest}번")
    return f"[{replies[0].n}~{replies[-1].n}] (도구) " + " · ".join(parts)


def _request(e: Entry, detail: int) -> str:
    text = e.data["text"]
    if detail >= LONG_TEXTS_CUT and len(text) > _TEXT:
        text = f"{text[:_TEXT - 300]}\n…(koda: {len(text)}자 중 앞뒤만 남겼다. 전문은 recall(step={e.n}))…\n{text[-300:]}"
    return f"[{e.n}] 사용자: {text}"


def _finished(turn: list[Entry], results: dict, detail: int) -> list[str]:
    """A request that is done, with its work counted instead of listed."""
    out = [_request(e, detail) if e.kind == "user" else f"[{e.n}] {_flat(e.data['text'], 600)}" for e in turn if e.kind == "user" or e.kind == "note" and e.data["note"] in _KEPT_NOTES]
    replies = [e for e in turn if e.kind == "ai"]
    if work := _counted(replies, results):
        out.append(work)
    said = [(e, text) for e in replies if (text := text_of(e.data.get("content") or "").strip())]
    if detail >= OLD_ANSWERS_ONLY:
        out += [f"[{e.n}] koda: {text[:_ANSWER]}" + (f"…(전문은 recall(step={e.n}))" if len(text) > _ANSWER else "") for e, text in said[-1:]]
    else:
        out += [f"[{e.n}] koda: {text}" for e, text in said]
    return out


def _listed(turn: list[Entry], results: dict, detail: int, running: bool) -> list[str]:
    """One item per thing that happened. With thoughts: also the reason of a step that came without a word."""
    calls = sum(len(e.data.get("calls") or []) for e in turn if e.kind == "ai")
    skip = calls - _LINES if detail >= LONG_TEXTS_CUT else 0
    out = [f"(이 요청의 앞선 도구 호출 {skip}번은 뺐다. recall(query=...) 로 찾을 수 있다)"] if skip > 0 else []
    for e in turn:
        d = e.data
        if e.kind == "user":
            out.append(f"[{e.n}] 사용자: {d['text']}" if running else _request(e, detail))
        elif e.kind == "note" and d["note"] in _KEPT_NOTES:
            out.append(f"[{e.n}] {_flat(d['text'], 600)}")
        elif e.kind == "ai":
            said = text_of(d.get("content") or "").strip()
            if said:
                out.append(f"[{e.n}] koda: {said}")
            elif detail < NO_THOUGHTS and d.get("calls") and (why := _why(d.get("thinking") or "")):
                out.append(f"[{e.n}] (생각) {why}")
            for c in d.get("calls") or []:
                skip -= 1
                if skip < 0:
                    r = results.get((e.n, c["id"]))
                    out.append(f"[{r.n if r else e.n}] {c['name']}({_argument(c)}) → {_outcome(c, text_of(r.data['content'])) if r else '결과 없음'}")
    return out


def lines(entries: list[Entry], detail: int = FULL, current: int = -1) -> list[list[str]]:
    """The items of each request, each with the number recall() takes. current: entry of the running request."""
    results, turns = _results(entries), [[]]
    for e in entries:
        if e.kind == "user" and any(x.kind != "note" for x in turns[-1]) and not (0 <= current < e.n):       # words sent while the agent was at work belong to the running request
            turns.append([])
        turns[-1].append(e)
    out = []
    for turn in turns:
        running = any(e.n == current for e in turn)
        out.append(_listed(turn, results, detail, running) if running or detail < OLD_WORK_COUNTED else _finished(turn, results, detail))
    return out


def compose(transcript: Transcript, first: int, current: int, extra: str = "", fits=lambda text: True) -> str:
    """The text that stands for everything before entry `first`. current: entry of the running request, or a position after the end when none runs. fits: whether a text is short enough. The record gives up what matters least until it is."""
    gone = transcript.entries[:first]
    text = ""
    for detail in range(FULL, OLDEST_TURNS_GONE):
        turns = lines(gone, detail, current)
        text = _finish(gone, turns, current, extra)
        if fits(text):
            return text
    while len(turns) > 3 and not fits(text):        # what was agreed at the very beginning stays, and so does what is newest
        left = max(3, len(turns) * 3 // 4)
        turns = [turns[0], *turns[len(turns) - left + 1:]]
        text = _finish(gone, [turns[0], ["(그 뒤의 오래된 요청들은 길이 때문에 뺐다. recall(query=...) 로 찾을 수 있다)"], *turns[1:]], current, extra)
    return text


def _finish(gone: list[Entry], turns: list[list[str]], current: int, extra: str) -> str:
    text = load_prompt("record_head") + "\n\n" + "\n".join(line for turn in turns for line in turn)
    if request := next((e for e in gone if e.n == current), None):
        words = request.data["text"]
        text += f"\n\n(koda: 기록은 여기까지다. 지금 하고 있는 요청은 [{current}] 이고 아직 끝나지 않았다. 처음부터 다시 하지 말고 이어서 하라."
        text += f" 요청 원문:)\n\n{words}" if len(words) <= _REPEATED else f" 요청이 길어 다시 싣지 않았다. 위 [{current}] 을 보라.)"
    return f"{text}\n\n{extra}".strip()
