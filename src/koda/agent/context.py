"""The context window: how full it is, what makes room when it is full, and how long a reply may be.

A prompt that only grows at its end costs nothing to repeat, because the server has the rest in its cache. So nothing is touched while the agent is at work until the window is nearly full, and then deep enough to last: first old tool results are shortened, the older the more, and when that no longer helps, a record takes the place of everything but the newest steps (record.py). Between two requests the thoughts behind finished work go: they were a third of a full window in recorded sessions, and nobody comes back to them.
"""
from __future__ import annotations

import json
import re
from functools import lru_cache

from langchain_core.messages import HumanMessage, SystemMessage

from ..config import MAX_OUTPUT_TOKENS, OUTPUT_ROOM
from ..notes import note
from ..transcript import Transcript, shortened, text_of

_RECENT, _RECENT_MAX = 0.2, 16_000         # what stays word for word, as a share of the space and in tokens
_RECORD, _RECORD_SMALL, _RECORD_LEAST = 0.25, 0.4, 8000     # share of the space a record may take, and the larger share it may have until it reaches that many tokens. The smaller it is, the longer until the next cut
_STEP, _STEP_MAX = 0.15, 18_000            # kept free for the next step: one reply and its results took up to 17,963 tokens in recorded runs
_ENOUGH = 0.55              # below this share of the limit, shortening old results was enough
_TIDY_FROM, _TIDY_GAIN = 0.4, 0.15          # shares of the limit: how full it is before anything goes between two requests, and what that has to bring to be worth reading the rest again
_BY_AGE = ((4, 4096), (12, 2048), (28, 1024), (60, 512), (10**9, 256))         # (results newer than the n-th before the kept steps, characters they keep)
_SHORTEST = 256
_AT_ONCE = (12_000, 8000, 6000, 4096, 3000, 2048, 1024, 512, 256)       # characters per result of a step that is too large as a whole
_MARGIN = 512
_FALLBACK_SCHEMA = 4000     # only when the size of the tool schemas cannot be measured
_CJK = re.compile("[぀-鿿가-힣豈-﫿]")
_DIGIT = re.compile("[0-9]")
_MARK = re.compile(r"([^\w\s])\1*", re.A)       # a run of one mark, such as a line of dashes, is about one token


@lru_cache(maxsize=2048)
def text_tokens(text: str) -> int:
    """An estimate, within a quarter of the real number for code, prose, logs and tables with the tokenizer of Qwen4. Four characters per token, the usual rule, is a third too low for Korean and a quarter of the truth for numbers."""
    if not text:
        return 0
    cjk, digits = len(_CJK.findall(text)), len(_DIGIT.findall(text))
    runs = [m.end() - m.start() for m in _MARK.finditer(text)]       # every CJK character is one of them too
    rest = len(text) - digits - sum(runs)
    return int(0.7 * cjk + 1.05 * digits + 0.9 * max(0, len(runs) - cjk) + 0.18 * rest + 0.015 * (sum(runs) - len(runs))) + 1


def count_tokens(messages) -> int:
    total = 0
    for m in messages:
        total += 4 + text_tokens(text_of(m.content)) + text_tokens((getattr(m, "additional_kwargs", None) or {}).get("reasoning_content") or "")
        for c in getattr(m, "tool_calls", None) or []:
            total += 10 + text_tokens(c["name"] + json.dumps(c["args"], ensure_ascii=False))
    return total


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
        self._ratio, self._known = 1.0, False       # how much the server counts for what is estimated, once it has counted
        self._capped = False        # the model refused a longer reply once
        self.request = 0            # entry of the running request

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
                self._ratio = min(2.0, max(0.6, counted / max(1, self._estimate() - later)))
                self._known = True
                return counted + int(later * max(1.0, self._ratio)), True
        return int(self._estimate() * self._ratio), self._known

    def _estimate(self) -> int:
        return self.fixed + count_tokens(self.transcript.view())

    @property
    def limit(self) -> int:
        """The size from which a prompt is made smaller. Nobody waits until nothing fits any more: the next step has to fit as well."""
        return max(2000, self.window - self.room - min(_STEP_MAX, int(self.window * _STEP)))

    @property
    def full(self) -> bool:
        return self.size()[0] > self.limit

    @property
    def space(self) -> int:
        """What the conversation may take before it is cut: the limit without the system prompt and the tools, which are half of a small window."""
        return max(1000, self.limit - int(self.fixed * self._ratio))

    @property
    def record_room(self) -> int:
        return int(max(self.space * _RECORD, min(self.space * _RECORD_SMALL, _RECORD_LEAST)))

    def fits_record(self, text: str, asked: str = "") -> bool:
        """asked: the words of the request that is worked on, which a record cannot give up. They get room of their own, as long as both together stay below half of the space."""
        size, own = (count_tokens([note("record", t)]) * self._ratio for t in (text, asked))
        return size <= (min(self.record_room + own, self.space / 2) if own < self.space / 2 else self.record_room)

    # --- making room ---

    def recent(self, budget: int = 0) -> int:
        """Position of the first step that stays word for word: a share of the space or the given number of tokens, never less than the newest step of the running request, and never a result without its call."""
        steps = self.transcript.steps()
        budget = budget or min(_RECENT_MAX, int(self.space * _RECENT))
        last = steps[-1].n if steps else 0
        newest = next((e.n for e in reversed(steps) if e.kind == "ai" and e.data["calls"] and e.n >= self.request), min(self.request, last))        # the last step of an older request would hold everything since
        first, used = newest, 0
        for e in reversed(steps):
            used += int(count_tokens([e.message]) * self._ratio)
            if used > budget and e.n < newest:
                break
            if e.kind != "tool":
                first = min(first, e.n)
        return first

    def old(self, first: int) -> bool:
        """Whether anything the model still sees lies before entry `first`."""
        return any(e.n < first for e in self.transcript.steps())

    def tidy(self) -> bool:
        """Before a new request: the thoughts of the finished ones go, and when that is not enough, their results are shortened by age."""
        now, old = self.size()[0], self.transcript.limits
        if now < self.limit * _TIDY_FROM:
            return False
        steps = self.transcript.steps()
        saves = lambda limits: sum(count_tokens([e.message]) - count_tokens([shortened(e.message, limits[e.n], e.n)]) for e in steps if e.n in limits and old.get(e.n) != limits[e.n]) * self._ratio
        limits = {**old, **{e.n: 0 for e in steps if e.kind == "ai"}}
        if now - saves(limits) > self.limit * _ENOUGH:
            for age, e in enumerate(e for e in reversed(steps) if e.kind == "tool"):
                limits[e.n] = min(old.get(e.n, _BY_AGE[0][1]), next(c for a, c in _BY_AGE if age < a))
        if saves(limits) < self.limit * _TIDY_GAIN:
            return False
        self.transcript.add("short", limits=limits)
        return True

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
                self.transcript.add("short", limits={**{n: c for n, c in old.items() if n >= first}, **limits})
                return True
        return False

    def squeeze(self) -> bool:
        """Many files read at once can be more than the window on their own. Their results are shortened alike, as little as it takes."""
        fits = self.window - self.room - _MARGIN
        if self.size()[0] <= fits:
            return False
        first, old = self.recent(), self.transcript.limits
        results = [e for e in self.transcript.steps() if e.n >= first and e.kind == "tool"]
        now, limits = self._estimate(), {}
        for limit in _AT_ONCE:
            limits = {e.n: min(limit, old.get(e.n, limit)) for e in results if len(text_of(e.message.content)) > limit}
            shown = {e.n: count_tokens([shortened(e.message, old[e.n], e.n) if e.n in old else e.message]) for e in results}
            size = now + sum(count_tokens([shortened(e.message, limits[e.n], e.n)]) - shown[e.n] for e in results if e.n in limits)
            if size * max(1.0, self._ratio) <= fits:
                break
        if limits:
            self.transcript.add("short", limits={**old, **limits})
        return bool(limits)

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

    def smaller(self, window: int = 0) -> None:
        """The server refused a prompt that should have fitted, so the window is smaller than believed. When the server did not name it, only the size that was refused is a safe measure."""
        self.window = window or max(4000, int(min(self.window, self.size()[0] + self.room) * 0.8))
        self.room = min(self.room, self.window // 4)
