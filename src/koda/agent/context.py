"""The context window: how full it is, what makes room when it is full, and how long a reply may be.

A prompt that only grows at its end costs nothing to repeat, because the server has the rest in its cache. So nothing is touched until the window is nearly full, and then deep enough to last: first old tool results are shortened, the older the more, and when that no longer helps, a record takes the place of everything but the newest steps (record.py).
"""
from __future__ import annotations

import json
import re

from langchain_core.messages import HumanMessage, SystemMessage
from langchain_core.messages.utils import count_tokens_approximately

from ..config import MAX_OUTPUT_TOKENS, OUTPUT_ROOM
from ..transcript import Transcript, shortened, text_of

_RECENT, _RECENT_MAX = 0.15, 16_000        # what stays word for word, as a share of the window and in tokens
_STEP, _STEP_MAX = 0.15, 18_000            # kept free for the next step: one reply and its results took up to 17,963 tokens in recorded runs
_ENOUGH = 0.55              # below this share of the limit, shortening old results was enough
_BY_AGE = ((4, 4096), (12, 2048), (28, 1024), (60, 512), (10**9, 256))         # (results newer than the n-th before the kept steps, characters they keep)
_SHORTEST = 256
_MARGIN = 512
_FALLBACK_SCHEMA = 4000     # only when the size of the tool schemas cannot be measured
# A character loop in Python takes 0.2 s for a history of a million characters, the pattern 0.05 s.
_CJK_RE = re.compile("[぀-鿿가-힣豈-﫿]")


def count_tokens(messages) -> int:
    """An estimate. count_tokens_approximately is about half of the truth for Korean, Chinese and Japanese, and does not count thinking."""
    thinking = [(getattr(m, "additional_kwargs", None) or {}).get("reasoning_content") or "" for m in messages]
    cjk = sum(len(_CJK_RE.findall(text_of(m.content) + t)) for m, t in zip(messages, thinking))
    return count_tokens_approximately(messages) + sum(map(len, thinking)) // 4 + cjk // 3


def schema_tokens(tools) -> int:
    """What the tool schemas take of every prompt. Measured, because a few MCP servers can add tens of thousands."""
    if not tools:
        return 0
    try:
        from langchain_core.utils.function_calling import convert_to_openai_tool
        return count_tokens([HumanMessage(json.dumps([convert_to_openai_tool(t) for t in tools], ensure_ascii=False))])
    except Exception:
        return _FALLBACK_SCHEMA


class Context:
    def __init__(self, transcript: Transcript, system: str, tools, window: int, max_output: int = MAX_OUTPUT_TOKENS, room: int = OUTPUT_ROOM):
        """window: prompt and reply together. room: what is always left for the reply."""
        self.transcript = transcript
        self.window, self.room, self.max_output = window, min(room, window // 4), max_output
        self.fixed = count_tokens([SystemMessage(system)]) + schema_tokens(tools)
        self._ratio = 1.0           # how much more the server counts than the estimate
        self._capped = False        # the model refused a longer reply once

    # --- size ---

    def size(self) -> tuple[int, bool]:
        """(tokens of the next prompt, whether a server's count is behind it)"""
        steps = self.transcript.steps()
        for i in range(len(steps) - 1, -1, -1):
            e = steps[i]
            if e.n <= self.transcript.changed_at:
                break
            usage = e.data.get("usage") if e.kind == "ai" else None
            if usage and usage.get("input_tokens"):
                counted = usage["input_tokens"] + (usage.get("output_tokens") or 0)
                later = count_tokens([s.message for s in steps[i + 1:]])
                self._ratio = max(1.0, counted / max(1, self._estimate() - later))
                return counted + int(later * min(self._ratio, 1.3)), True
        return int(self._estimate() * self._ratio), self._ratio > 1.0

    def _estimate(self) -> int:
        return self.fixed + count_tokens(self.transcript.view())

    @property
    def limit(self) -> int:
        """The size from which a prompt is made smaller. Nobody waits until nothing fits any more: the next step has to fit as well."""
        return max(2000, self.window - self.room - min(_STEP_MAX, int(self.window * _STEP)))

    @property
    def full(self) -> bool:
        return self.size()[0] > self.limit

    # --- making room ---

    def recent(self, budget: int = 0) -> int:
        """Position of the first step that stays word for word: a share of the window or the given number of tokens, never less than the newest step, and never a result without its call."""
        steps = self.transcript.steps()
        budget = budget or min(_RECENT_MAX, int(self.window * _RECENT))
        last_call = next((e.n for e in reversed(steps) if e.kind == "ai" and e.data["calls"]), steps[-1].n if steps else 0)
        first, used = last_call, 0
        for e in reversed(steps):
            used += int(count_tokens([e.message]) * self._ratio)
            if used > budget and e.n < last_call:
                break
            if e.kind != "tool":
                first = min(first, e.n)
        return first

    def old(self, first: int) -> bool:
        """Whether anything the model still sees lies before entry `first`."""
        return any(e.n < first for e in self.transcript.steps())

    def shorten(self) -> bool:
        """Old results shortened by age, a little at first and more if it has to be. False when even that would not make enough room, or not enough to be worth reading the conversation again."""
        first, old = self.recent(), self.transcript.limits
        steps = [e for e in self.transcript.steps() if e.n < first]
        if not any(e.kind == "tool" and e.n not in old for e in steps):
            return False
        now = self.fixed + count_tokens(self.transcript.view())
        shown = {e.n: count_tokens([shortened(e.message, old[e.n], e.n) if e.n in old else e.message]) for e in steps}
        for divisor in (1, 2, 4, 8):
            limits, age = {}, 0
            for e in reversed(steps):
                if e.kind == "tool":
                    limits[e.n] = min(old.get(e.n, _BY_AGE[0][1]), max(_SHORTEST, next(c for a, c in _BY_AGE if age < a) // divisor))
                    age += 1
                elif e.kind == "ai":
                    limits[e.n] = 0
            size = now + sum(count_tokens([shortened(e.message, limits[e.n], e.n)]) - shown[e.n] for e in steps if e.n in limits)
            if size * self._ratio <= self.limit * _ENOUGH:
                self.transcript.add("short", limits=limits)
                return True
        return False

    def replace(self, text: str, first: int) -> None:
        """Everything before entry `first` is from now on what the text says."""
        self.transcript.add("record", text=text, keep=first)

    # --- the reply ---

    def reply_limit(self, overflowed: bool = False) -> int | None:
        """Tokens the next reply may have, None for the model's own limit. Many servers refuse a request whose prompt and reply together do not fit, and an estimate can be a quarter too low."""
        used, counted = self.size()
        free = max(self.window - int(used * (1.03 if counted else 1.3)) - _MARGIN, min(self.room, self.window - used - _MARGIN))
        if overflowed:
            free = min(free, self.room)
        if free >= self.max_output and not self._capped:
            return None
        return max(1024, min(free, self.max_output))

    def cap_reply(self, tokens: int) -> None:
        """The model writes less per reply than koda asked for."""
        self.max_output, self._capped = tokens, True

    def smaller(self) -> None:
        """The server refused a prompt that should have fitted, so the window is smaller than believed. Only the size that was refused is a safe measure."""
        self.window = max(4000, int(min(self.window, self.size()[0] + self.room) * 0.8))
        self.room = min(self.room, self.window // 4)
