"""The context window: how full it is, what makes room when it is full, and how long a reply may be.

A prompt that only grows at its end costs nothing to repeat, because the server has the rest in its cache. So nothing is touched until the window is
nearly full, and then so much goes at once that it lasts for many steps.
"""
from __future__ import annotations

import json

from langchain_core.messages import HumanMessage, SystemMessage
from langchain_core.utils.function_calling import convert_to_openai_tool

from ..config import MAX_OUTPUT_TOKENS
from ..transcript import ENDS, Transcript, shown, text_of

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


def schema_tokens(tools) -> int:
    """What the tool schemas take of every prompt. Measured, because a few MCP servers can add tens of thousands."""
    return count_tokens([HumanMessage(json.dumps([convert_to_openai_tool(t) for t in tools], ensure_ascii=False))]) if tools else 0


def full_from(window: int) -> int:
    """Tokens of a prompt from which on room is made for the next step."""
    return window - min(RESERVE, window // 3)


class Context:
    def __init__(self, transcript: Transcript, system: str, tools, window: int, max_output: int = MAX_OUTPUT_TOKENS):
        """window: prompt and reply together."""
        self.transcript = transcript
        self.window, self.max_output = window, max_output
        self.fixed = count_tokens([SystemMessage(system)]) + schema_tokens(tools)
        self._ratio = 1.0           # tokens the server counts for one that is estimated
        self.request = 0            # entry of the running request

    # --- size ---

    def size(self) -> int:
        """Tokens of the next prompt: an estimate, put right by how far off it was for the newest prompt that the server has counted."""
        estimate, steps = self.fixed + count_tokens(self.transcript.view()), self.transcript.steps()
        for i in range(len(steps) - 1, -1, -1):
            if steps[i].n <= self.transcript.changed_at:
                break
            if counted := (steps[i].data.get("usage") or {}).get("input_tokens"):
                self._ratio = counted / max(1, estimate - count_tokens([e.message for e in steps[i:]]))
                break
        return int(estimate * self._ratio)

    @property
    def limit(self) -> int:
        return full_from(self.window)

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
        """Tokens the agent may write down before a cut."""
        return max(_LEAST_REPLY, min(MEMO, self.space // 4, self.reply_limit() or MEMO))

    # --- making room ---

    def recent(self, keep: int = KEEP) -> int:
        """Position of the first step that stays word for word. Never less than the newest step of the running request, and never a result without its
        call."""
        steps, limits = self.transcript.steps(), self.transcript.limits
        budget, last = min(keep, self.space // 4), steps[-1].n if steps else 0
        calls = (e.n for e in reversed(steps) if e.kind == "ai" and e.data["calls"] and e.n >= self.request)
        newest = next(calls, min(self.request, last))       # a call of an older request would hold everything since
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

    def squeeze(self) -> bool:
        """Files read at once can be more than the window on their own. Each result then has its share of the room, and the small ones stay whole."""
        if (over := self.size() - self.limit) <= 0:
            return False
        limits = self.transcript.limits
        texts = {e.n: text_of(shown(e, limits).content) for e in self.transcript.steps() if e.kind == "tool"}
        sizes = {n: text_tokens(text) for n, text in texts.items()}
        share = max(0, sum(sizes.values()) - over / self._ratio) / max(1, len(sizes))
        cut = {n: int(len(texts[n]) * share / size) for n, size in sizes.items() if size > share}
        if cut:
            self.transcript.add("short", limits=limits | cut)
        return bool(cut)

    # --- the reply ---

    def reply_limit(self, short: bool = False) -> int | None:
        """Tokens the next reply may have, None for the model's own limit. Many servers refuse a request whose prompt and reply do not fit together.
        short: one has, so the reply gets half of what is kept free."""
        free = self.window - self.size() - _MARGIN
        if short:
            free = min(free, (self.window - self.limit) // 2)
        if free >= self.max_output:
            return None
        return max(_LEAST_REPLY, min(free, self.max_output))
