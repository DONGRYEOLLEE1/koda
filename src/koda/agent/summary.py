"""What stands in the place of the beginning of a conversation that no longer fits: the words of the user, what koda has seen each request do, and the
newest memo of the agent. The log keeps everything else, and recall() finds it."""
from __future__ import annotations

from ..prompts import note_text
from ..transcript import Entry, Transcript, ends
from .context import text_tokens

_KEPT = ("doubt", "stopped", "undone", "over")      # notes on how a request has ended, and on what has happened behind it


def _memos(transcript: Transcript, first: int) -> list[str]:
    """The newest memo, unless the agent still sees it behind entry `first`. One that the output limit has cut stands beside the one before it."""
    memos = [e for e in transcript.entries if e.kind == "note" and e.data["note"] == "memo"]
    return [e.data["text"] for e in memos[-2 if memos and memos[-1].data.get("cut") else -1:] if e.n < first]


def _request(steps: list[Entry], did: str, kinds: tuple[str, ...], whole: bool) -> str:
    """One request: the words of the user, whole or by their two ends, what it has done, and the notes of these kinds."""
    said = [f"[{e.n}] 사용자: {e.data['text'] if whole else ends(e.data['text'], e.n)}" for e in steps if e.kind == "user"]
    told = [f"[{e.n}] {ends(e.data['text'], e.n)}" for e in steps if e.kind == "note" and e.data["note"] in kinds]
    return "\n".join([*said, *([f"한 일: {did}"] if did else []), *told])


def compose(transcript: Transcript, first: int, current: int, did: dict[int, str], facts: str, room: int) -> str:
    """The text for everything in front of entry `first`. current: entry of the running request, or one behind the end when none runs.
    did: a line on each request, by its entry. room: tokens it may take, and as many again for the words of the running request.
    Where that is not enough, long texts keep their two ends, and the oldest requests are left out."""
    head, tail = note_text("summary"), [*_memos(transcript, first), facts]
    if current < first:
        tail.insert(-1, note_text("running", step=current, did=did.get(current) or "모름"))
    left, kept = room - text_tokens("".join([head, *tail])), []
    starts = [n for n, *_ in transcript.requests(first)]
    for n, end in reversed([*zip(starts, [*starts[1:], first])]):
        steps, runs = transcript.entries[n:end], n == current
        # The line of the running one is in the tail, and what the agent was sent back for still holds.
        line, kinds = ("", (*_KEPT, "verify")) if runs else (did.get(n, ""), _KEPT)
        text = _request(steps, line, kinds, whole=True)
        if text_tokens(text) > (left + room if runs else left / 2):         # the older ones want some of it as well
            text = _request(steps, line, kinds, whole=False)
        if kept and text_tokens(text) > left:
            break
        kept.insert(0, text)
        left = min(left, left + room * runs - text_tokens(text))
    out = [note_text("left_out", count=len(starts) - len(kept))] if len(kept) < len(starts) else []
    return "\n\n".join(filter(None, [head, *out, *kept, *tail]))
