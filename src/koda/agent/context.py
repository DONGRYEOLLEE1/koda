"""The context window: how full it is, what makes room when it is full, and how long a reply may be.

A prompt that only grows at its end costs nothing to repeat, because the server has the rest in its cache. So nothing is touched until the window is
nearly full, and then so much goes at once that it lasts for many steps.
"""
from __future__ import annotations

import json
from contextlib import contextmanager

from langchain_core.messages import HumanMessage, SystemMessage
from langchain_core.utils.function_calling import convert_to_openai_tool

from ..config import MAX_OUTPUT_TOKENS
from ..transcript import ENDS, Entry, Transcript, ends, shown, text_of

RESERVE = 26_000        # tokens kept free for a reply and what its calls bring, at most a third of the window
KEEP = 24_000           # tokens of the newest steps that a cut leaves word for word, at most a quarter of the space
MEMO = 4_000            # tokens the agent may write down before a cut, at most a quarter of the space
_LEAST_REPLY = 1_024    # tokens a reply is asked for however full the window is
_MARGIN = 512           # tokens by which an estimate may be too low


def text_tokens(text: str) -> int:
    """An estimate: four bytes are a token. A Korean, Chinese or Japanese letter has three, so it holds for them as well. Context.size() puts it right."""
    return len(text.encode("utf-8", "replace")) // 4 + 1


def first_tokens(text: str, tokens: int) -> str:
    """The beginning of a text, as text_tokens() counts."""
    return text.encode("utf-8", "replace")[:4 * tokens].decode("utf-8", "ignore")


def count_tokens(messages) -> int:
    total = 0
    for m in messages:
        total += text_tokens(text_of(m.content)) + text_tokens((getattr(m, "additional_kwargs", None) or {}).get("reasoning_content") or "")
        for c in getattr(m, "tool_calls", None) or []:
            total += text_tokens(c["name"] + json.dumps(c["args"], ensure_ascii=False))
    return total


def thought_tokens(reply, ratio: float) -> int:
    """Tokens of the thought in a reply. llama.cpp does not count them apart, so there they are what the rest of the reply leaves of the whole.
    That rest is an estimate, see Context.ratio, and counts a fifth less: a thought that went up to its limit should not look shorter. Behind a long answer
    that says too little, and such an answer has not come too early either, so 0 stands for its thought."""
    usage, extra = reply.usage_metadata or {}, reply.additional_kwargs
    counted = (usage.get("output_token_details") or {}).get("reasoning")
    if counted is not None or not extra.get("reasoning_content"):
        return counted or 0
    rest = count_tokens([reply.model_copy(update={"additional_kwargs": {}})])
    return 0 if rest > 1000 else max(0, usage.get("output_tokens", 0) - int(0.8 * ratio * rest))


def schema_tokens(tools) -> int:
    """What the tool schemas take of every prompt. Measured, because a few MCP servers can add tens of thousands."""
    return count_tokens([HumanMessage(json.dumps([convert_to_openai_tool(t) for t in tools], ensure_ascii=False))]) if tools else 0


def share(sizes: list[int], room: int) -> int:
    """The most each of them may have, so that all of them fit: the small ones stay whole, and the large ones are cut to one size."""
    left = sorted(sizes)
    while left and left[0] <= room // len(left):
        room -= left.pop(0)
    return room // len(left) if left else max(sizes, default=0)


def full_from(window: int, *, local: bool = False) -> int:
    """Local servers can take a long time to reread the prompt. Limit the next reply to the remaining space before giving up the prefix."""
    reserve = min(RESERVE, window // 3)
    if local:
        reserve = min(reserve, max(8192, window // 5))
    return window - reserve


class Context:
    def __init__(self, transcript: Transcript, system: str, tools, window: int, max_output: int = MAX_OUTPUT_TOKENS, *, meter: str = "", local: bool = False):
        """window: prompt and reply together."""
        self.transcript = transcript
        self.window, self.max_output = window, max_output
        self._schemas = schema_tokens(tools)
        self.set_system(SystemMessage(system))
        self.meter, self.local = meter, local
        self._ratio = transcript.ratio_for(meter)          # tokens the server counts for one that is estimated
        self.request = 0            # entry of the running request

    # --- size ---

    def set_system(self, system: SystemMessage) -> None:
        self.fixed = self._schemas + count_tokens([system])

    @property
    def ratio(self) -> float:
        return round(self._ratio, 3)

    def size(self) -> int:
        """Tokens of the next prompt: an estimate, put right by how far off it was for the newest prompt that the server has counted."""
        estimate, steps = self.fixed + count_tokens(self.transcript.view()), self.transcript.steps()
        changed_at = self.transcript.changed_at
        for i in range(len(steps) - 1, -1, -1):
            if steps[i].n <= changed_at:
                break
            if counted := (steps[i].data.get("usage") or {}).get("input_tokens"):
                if not steps[i].measured_by(self.meter):
                    break
                self._ratio = counted / max(1, estimate - count_tokens([e.message for e in steps[i:]]))
                break
        return int(estimate * self._ratio)

    def measure(self, usage: dict | None) -> None:
        """What the server has counted of the prompt just sent. It holds for a reply that was cut as well, which the log keeps without its usage."""
        if counted := (usage or {}).get("input_tokens"):
            self._ratio = counted / max(1, self.fixed + count_tokens(self.transcript.view()))

    @property
    def limit(self) -> int:
        return full_from(self.window, local=self.local)

    @property
    def full(self) -> bool:
        return self.size() > self.limit

    @property
    def space(self) -> int:
        """What the conversation may take. The system prompt and the tools cannot be cut, and with many MCP servers they are half of the window."""
        return max(0, self.limit - int(self.fixed * self._ratio))

    @property
    def summary_room(self) -> int:
        """Tokens of a summary, as text_tokens() counts them: a quarter of the space, and as much again for the words of the running request."""
        return int(self.space / 4 / self._ratio)

    @property
    def memo_room(self) -> int:
        """Tokens the agent may write down before a cut. At most half of what the reply may have, because it also thinks."""
        return max(_LEAST_REPLY // 2, min(MEMO, self.space // 4, (self.reply_limit() or 2 * MEMO) // 2))

    # --- making room ---

    def recent(self, keep: int = KEEP) -> int:
        """Position of the first step that stays word for word. Never less than the newest step of the running request or one the agent has not answered
        to, and never a result without its call."""
        steps, limits = self.transcript.steps(), self.transcript.limits
        budget, last = min(keep, self.space // 4), steps[-1].n if steps else 0
        calls = (e.n for e in reversed(steps) if e.kind == "ai" and e.data["calls"] and e.n >= self.request)
        newest = next(calls, min(self.request, last))       # a call of an older request would hold everything since
        if self.transcript.unread():                        # but not one that was stopped before the agent had read what came back
            newest = min(newest, self.transcript.last("ai").n)
        first, used = last + 1, 0
        for e in reversed(steps):
            used += int(count_tokens([shown(e, limits)]) * self._ratio)
            if used > budget and first <= newest:
                break
            if e.kind != "tool":
                first = e.n
        return first

    def old(self, first: int) -> int:
        """Tokens of what the model still sees in front of entry `first`."""
        limits = self.transcript.limits
        return count_tokens([shown(e, limits) for e in self.transcript.steps() if e.n < first])

    def shorten(self) -> bool:
        """Old results keep their two ends, and old replies lose their thoughts. False when that would not free half of the space: the server has to read
        everything behind the first change again, so it has to last."""
        limits = self.transcript.limits
        for keep in (KEEP, KEEP // 2):          # after many steps the ends of the old results alone take much of the space
            first = self.recent(keep)
            old = [e for e in self.transcript.steps() if e.n < first and e.kind in ("ai", "tool")]
            cut = {e.n: min(limits.get(e.n, ENDS), ENDS) if e.kind == "tool" else 0 for e in old}
            saved = sum(count_tokens([shown(e, limits)]) - count_tokens([shown(e, cut)]) for e in old)
            if self.size() - saved * self._ratio <= self.limit - self.space // 2:
                self.transcript.add("short", limits=limits | cut)
                return True
        return False

    def burst(self) -> int:
        """Makes room among the results that have just come, when they are much and there is little else. To forget that little would win nothing, and
        it can be what nobody can look up again."""
        new, much = self.transcript.unread(), self.space // 4 / self._ratio
        return self.squeeze(new, enough=True) if count_tokens([e.message for e in new]) > much > self.old(self.recent()) else 0

    def squeeze(self, among: list[Entry] | None = None, enough: bool = False) -> int:
        """Files read at once can be more than the window on their own. The small results stay whole, and of the large ones as many as there is room for,
        because half a file is soon taken for all of it. The others keep their ends, and the agent looks at them again when it is done with these.
        among: these results, all when it is None. enough: nothing is cut when that would not bring the prompt under the limit. Returns how many it has
        cut."""
        if (over := self.size() - self.limit) <= 0:
            return 0
        limits = self.transcript.limits
        texts = {e.n: text_of(shown(e, limits).content) for e in (self.transcript.steps() if among is None else among) if e.kind == "tool"}
        sizes, least = {n: text_tokens(text) for n, text in texts.items()}, {n: text_tokens(ends(text, n)) for n, text in texts.items()}
        room = max(0, sum(sizes.values()) - int((over + _MARGIN) / self._ratio))           # with a place for what koda has to say about it
        if enough and sum(least.values()) > room:
            return 0
        most = share(list(sizes.values()), room)
        cut = [n for n, size in sizes.items() if size > most]
        room -= sum(size for n, size in sizes.items() if size <= most)
        for n in list(cut):
            if sizes[n] + sum(least[other] for other in cut if other != n) <= room:
                room -= sizes[n]
                cut.remove(n)
        if cut:
            self.transcript.add("short", limits=limits | {n: int(len(texts[n]) * room / len(cut) / sizes[n]) for n in cut})
        return len(cut)

    @contextmanager
    def room_for_a_memo(self):
        """Results that have just come wait while the agent writes down what it knew before them, when they leave it no room for that. Together they take
        a quarter of what is kept free then: a token has at least one character."""
        free, new = self.window - self.limit, self.transcript.unread()
        if self.window - self.size() < free // 2 and new:
            self.transcript.held = dict.fromkeys((e.n for e in new), min(ENDS, int(free / 4 / self._ratio / len(new))))
        try:
            yield
        finally:
            self.transcript.held = {}

    # --- the reply ---

    def reply_limit(self, short: bool = False, beside: int = 0) -> int | None:
        """Tokens the next reply may have, None for the model's own limit. Many servers refuse a request whose prompt and reply do not fit together.
        short: one has, so the reply gets half of what is kept free. beside: tokens of what stands in this one prompt beside the conversation."""
        free = self.window - self.size() - int(beside * self._ratio) - _MARGIN
        if short:
            free = min(free, (self.window - self.limit) // 2)
        if free >= self.max_output:
            return None
        return max(_LEAST_REPLY, min(free, self.max_output))
