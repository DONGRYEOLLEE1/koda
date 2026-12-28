"""The beginning of a conversation that no longer fits, as a record: what the user and the agent said word for word and in order, each tool call as one line, and a way back to everything that was left out.

No model writes it. In published comparisons, one of them with the model koda is mostly used with, such a record kept more facts and more of what had been agreed than a summary the model wrote itself. It costs no waiting, does not drift from one time to the next, and only grows at its end, so most of it stays in a server's cache.
"""
from __future__ import annotations

import json
import re

from ..notes import MEMOS
from ..prompts import load_prompt
from ..transcript import Entry, Transcript, text_of
from .toollog import EDIT_TOOLS, SHELL_TOOLS

_ARG, _OUTCOME, _WHY = 160, 120, 140
_REPEATED = 6000            # characters up to which the running request stands at the end once more, while there is room
_EXIT = re.compile(r"^exit_code=-?\d+")
_KEPT_NOTES = ("verify", "no_work", "given_up", "job", "over", "doubt", "stopped", "undone")     # what koda told the agent and still matters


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


# What a record gives up, one after the other, until it is short enough: the words of the user last. Everything stays within reach of recall().
FULL, NO_THOUGHTS, OLD_WORK_COUNTED, OLD_ANSWERS_ONLY, NEWEST_WORK, NEWER_WORK, LONG_TEXTS_CUT, LAST_STEPS = range(8)
_ALL = 10**9
_LESS = ((32, _ALL), (16, _ALL), (8, _ALL), (4, _ALL), (2, _ALL), (0, 8000), (0, 4000), (0, 2000), (0, 1000), (0, 200))       # after that: (how many finished requests, the newest, keep more than the words of the user, characters of a memo of the running one that is not the newest)
_ANSWER, _TEXT, _MEMO = 1200, 1500, 200     # characters of an old answer, an old request and an old memo. An answer gets half of it from NEWEST_WORK on
_LINES = {NEWEST_WORK: 150, NEWER_WORK: 60, LONG_TEXTS_CUT: 60, LAST_STEPS: 20}      # calls of the running request that keep a line, and the words beside them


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


def _request(e: Entry, detail: int, limit: int = _TEXT) -> str:
    text = e.data["text"]
    if detail >= LONG_TEXTS_CUT and len(text) > limit:
        text = f"{text[:limit * 4 // 5]}\n…(koda: {len(text)}자 중 앞뒤만 남겼다. 전문은 recall(step={e.n}))…\n{text[-limit // 5:]}"
    return f"[{e.n}] 사용자: {text}"


def _memos(turn: list[Entry]) -> dict[int, bool]:
    """{entry of a memo the agent wrote before a cut: whether it still counts as a whole}. One that was written to replace the others takes their place."""
    out = {}
    for before, e in zip(turn, turn[1:]):
        if e.kind == "ai" and before.kind == "note" and before.data["note"] in MEMOS:
            if before.data["note"] == "merge":
                out = dict.fromkeys(out, False)
            out[e.n] = True
    return out


def _begin(e: Entry, text: str, limit: int) -> str:
    return text if len(text) <= limit else f"{text[:limit]}…(전문은 recall(step={e.n}))"


def _finished(turn: list[Entry], results: dict, detail: int, new: bool) -> list[str]:
    """A request that is done, with its work counted instead of listed. When it is not new, only what the user said, and of a long text less."""
    out = [_request(e, detail, _TEXT if new else _TEXT // 3) if e.kind == "user" else f"[{e.n}] {_flat(e.data['text'], 600)}" for e in turn if e.kind == "user" or e.kind == "note" and e.data["note"] in _KEPT_NOTES]
    if not new:
        return out
    replies = [e for e in turn if e.kind == "ai"]
    if work := _counted(replies, results):
        out.append(work)
    said, memos = [(e, text) for e in replies if (text := text_of(e.data.get("content") or "").strip())], _memos(turn)
    if detail < OLD_ANSWERS_ONLY:
        return out + [f"[{e.n}] koda: {text}" for e, text in said]
    if detail < NEWEST_WORK:
        out += [f"[{e.n}] koda(메모): {_begin(e, text, _MEMO)}" for e, text in said[:-1] if e.n in memos]
    return out + [f"[{e.n}] koda: {_begin(e, text, _ANSWER if detail < NEWEST_WORK else _ANSWER // 2)}" for e, text in said[-1:]]


def _listed(turn: list[Entry], results: dict, detail: int, memo: int, whole: bool) -> list[str]:
    """One item per thing that happened. With thoughts: also the reason of a step that came without a word. memo: characters of a memo that is not the newest. whole: the words of the user stay as they are."""
    calls, memos = sum(len(e.data.get("calls") or []) for e in turn if e.kind == "ai"), _memos(turn)
    skip = calls - _LINES.get(min(detail, LAST_STEPS), calls)
    newest = max((e.n for e in turn if e.kind == "ai" and not e.data.get("calls")), default=-1)
    out = [f"(이 요청의 앞선 도구 호출 {skip}번은 뺐다. recall(query=...) 로 찾을 수 있다)"] if skip > 0 else []
    for e in turn:
        d = e.data
        if e.kind == "user":
            out.append(f"[{e.n}] 사용자: {d['text']}" if whole else _request(e, detail))
        elif e.kind == "note" and d["note"] in _KEPT_NOTES:
            out.append(f"[{e.n}] {_flat(d['text'], 600)}")
        elif e.kind == "ai":
            said = text_of(d.get("content") or "").strip()
            if not memos.get(e.n, True) or not d.get("calls") and e.n != newest:
                said = _begin(e, said, memo if memos.get(e.n, True) else _MEMO)
            elif skip > 0 and skip >= len(d.get("calls") or [1] * calls):       # goes with its calls
                said = ""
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


def _split(entries: list[Entry], current: int, begun: int) -> tuple[list[list[Entry]], int]:
    """(the entries of each request, number of the first that is not done)"""
    turns = [[]]
    for e in entries:
        if e.kind == "user" and any(x.kind in ("user", "ai", "tool") for x in turns[-1]) and not (0 <= current < e.n):       # words sent while the agent was at work belong to the running request
            turns.append([])
        turns[-1].append(e)
    return turns, next((i for i, turn in enumerate(turns) if any(e.n == begun for e in turn)), len(turns))


def lines(entries: list[Entry], detail: int = FULL, current: int = -1, begun: int = -1, whole: bool = True) -> list[list[str]]:
    """The items of each request, each with the number recall() takes. current: entry of the running request. begun: entry of the one it goes on with, see Transcript.begun(). whole: also what the user said there stays as it is."""
    results, (turns, first) = _results(entries), _split(entries, current, begun if begun >= 0 else current)
    new, memo = _LESS[detail - LAST_STEPS - 1] if detail > LAST_STEPS else (_ALL, _ALL)
    return [_listed(turn, results, detail, memo, i >= first and (whole or any(e.n == current for e in turn))) if i >= first or detail < OLD_WORK_COUNTED
            else _finished(turn, results, detail, i >= first - new) for i, turn in enumerate(turns)]


def compose(transcript: Transcript, first: int, current: int, extra: str = "", fits=lambda text: True) -> str:
    """The text that stands for everything before entry `first`. current: entry of the running request, or a position after the end when none runs. fits: whether a text is short enough. The record gives up what matters least until it is."""
    gone, begun = transcript.entries[:first], transcript.begun(current)
    whole = fits("\n".join(e.data["text"] for e in gone if e.kind == "user" and e.n >= begun))        # not a paste that was too long for the window
    text = ""
    for detail in range(FULL, LAST_STEPS + len(_LESS) + 1):
        turns = lines(gone, detail, current, begun, whole)
        text = _finish(gone, turns, current, extra, _REPEATED if detail < NEWEST_WORK else _TEXT)
        if fits(text):
            return text
    asked = _split(gone, current, begun)[1]
    spare = [i for i in range(1, len(turns) - 2) if i != asked]        # what was agreed at the very beginning stays, and so do what is newest and the request that is worked on
    while spare and not fits(text):
        for i in spare[:max(1, len(spare) // 4)]:
            turns[i] = []
        spare = [i for i in spare if turns[i]]
        text = _finish(gone, [turns[0], ["(그 뒤의 오래된 요청들은 길이 때문에 뺐다. recall(query=...) 로 찾을 수 있다)"], *turns[1:]], current, extra, _TEXT)
    return text


def _finish(gone: list[Entry], turns: list[list[str]], current: int, extra: str, repeated: int) -> str:
    text = load_prompt("record_head") + "\n\n" + "\n".join(line for turn in turns for line in turn)
    if request := next((e for e in gone if e.n == current), None):
        words = request.data["text"]
        text += f"\n\n(koda: 기록은 여기까지다. 지금 하고 있는 요청은 [{current}] 이고 아직 끝나지 않았다. 처음부터 다시 하지 말고 이어서 하라."
        text += f" 요청 원문:)\n\n{words}" if len(words) <= repeated else f" 요청이 길어 다시 싣지 않았다. 위 [{current}] 을 보라.)"
    return f"{text}\n\n{extra}".strip()
