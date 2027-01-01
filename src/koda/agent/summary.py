"""What stands in the place of the beginning of a conversation that no longer fits: the words of the user, what koda has seen each request do, and the
newest memo of the agent. The log keeps everything else, and recall() finds it."""
from __future__ import annotations

from ..prompts import note_text
from ..transcript import ENDS, Entry, Transcript, ends
from .context import text_tokens

_KEPT = ("doubt", "stopped", "undone", "over", "crew")      # notes on how a request has ended, and on what has happened behind it
_START = 100        # characters that stay of an old request at least. They tell what it was about, and its number leads to the rest
_WHOLE = 10**9


def _memos(transcript: Transcript, first: int) -> list[str]:
    """The newest memo, unless the agent still sees it behind entry `first`. One that the output limit has cut stands beside the one before it."""
    memos = [e for e in transcript.entries if e.kind == "note" and e.data["note"] == "memo"]
    return [e.data["text"] for e in memos[-2 if memos and memos[-1].data.get("cut") else -1:] if e.n < first]


def _words(text: str, step: int, most: int) -> str:
    """A text in so many characters: its two ends, or its beginning where there is no room for them."""
    if len(text) <= most:
        return text
    return ends(text, step, most) if most >= ENDS else f"{text[:most]}…{note_text('beginning', step=step)}"


def _request(steps: list[Entry], did: str, kinds: tuple[str, ...], most: int) -> str:
    """One request: the words of the user in so many characters, what it has done, and the notes of these kinds."""
    said = [f"[{e.n}] User: {_words(e.data['text'], e.n, most)}" for e in steps if e.kind == "user"]
    told = [f"[{e.n}] {_words(e.data['text'], e.n, min(most, ENDS))}" for e in steps if e.kind == "note" and e.data["note"] in kinds]
    return "\n".join([*said, *([f"Done: {did}"] if did else []), *told])


def compose(transcript: Transcript, first: int, current: int, did: dict[int, str], facts: str, room: int) -> str:
    """The text for everything in front of entry `first`. current: entry of the running request, or one behind the end when none runs.
    did: a line on each request, by its entry. room: tokens it may take, and as many again for the words of the running request.
    Where that is not enough, what the requests have done goes first, then all but the beginning of long words, and at last the oldest requests."""
    head, tail = note_text("summary"), [*_memos(transcript, first), facts]
    starts = [n for n, *_ in transcript.requests(first)]
    if current < first:
        tail.insert(-1, note_text("running", step=current, did=did.get(current) or "not known"))
        if current in starts:
            tail.insert(-1, note_text("request_number", number=starts.index(current) + 1))
    left, kept, sizes = max(room // 4, room - text_tokens("".join([head, *tail]))), {}, {}          # a long memo takes no request away
    steps = {n: transcript.entries[n:end] for n, end in zip(starts, [*starts[1:], first])}

    def put(n: int, line: str, most: int, cost: float) -> bool:
        """Takes this much of a request in the place of what stood there, when it costs no more tokens than that."""
        nonlocal left
        text = _request(steps[n], line, _KEPT, most)
        if (more := text_tokens(text) - text_tokens(kept.get(n, ""))) > cost:
            return False
        kept[n], sizes[n], left = text, most, left - more
        return True

    if current in steps:        # what it was sent back for still holds, and the line on what it has done is in the tail
        kept[current] = _request(steps[current], "", (*_KEPT, "verify"), _WHOLE)
        if text_tokens(kept[current]) > left + room:
            kept[current] = _request(steps[current], "", (*_KEPT, "verify"), ENDS)
        left = max(left // 2, min(left, left + room - text_tokens(kept[current])))      # one long paste must not push out all that was said before
    older = [n for n in reversed(starts) if n != current]
    for n in older:
        if not put(n, "", _START, left):
            break
    older = [n for n in older if n in kept]
    for n in older:
        put(n, "", _WHOLE, left / 2) or put(n, "", ENDS, left)          # the older ones want some of it as well
    for n in older:
        put(n, did.get(n, ""), sizes[n], left)
    out = [note_text("left_out", count=len(starts) - len(kept))] if len(kept) < len(starts) else []
    return "\n\n".join(filter(None, [head, *out, *(kept[n] for n in sorted(kept)), *tail]))
