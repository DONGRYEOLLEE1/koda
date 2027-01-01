"""The agent: one model, one set of tools and one conversation, from a request to an answer that may stand.

A round asks the model for a reply and runs the tools it calls. A reply without a call is a stop, and whether that was a good place to stop is decided
in settle() and nowhere else: the checks look at the result in order, and the first that objects adds a note to the same conversation, where the agent
goes on with everything it has read, changed and run.
"""
from __future__ import annotations

import asyncio
import time
from itertools import chain, repeat
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field

from langchain_core.messages import SystemMessage, ToolMessage

from ..config import RETRY_S
from ..facts import fact, stored
from ..llm import asked_to_wait, ends_well, how_lost, is_overflow, is_transient, model_key, remember_window, thinking_for
from ..notes import ASIDE, note
from ..prompts import note_text
from ..seen import pending_reads
from ..toolnames import EDIT_TOOLS
from ..transcript import SUMMARY, Entry, Transcript, text_of
from ..words import said
from .calls import Calls
from .context import Context, count_tokens, first_tokens, thought_tokens
from .replies import broken_off, filtered, receive, sort_out, was_cut, went_round
from .summary import compose

_WAITS_S = (2, 4, 8, 16, 30)    # seconds before each next try of a call that a lost server did not answer. The last one holds from then on
_BAD_IN_A_ROW = 3               # replies nobody can use, before the run ends
_REFUSED = 3                    # refusals of one prompt for its length, before the user gets to read the last one
_NAMED = 8                      # files of which the agent hears that it reads them again


@dataclass
class Stop:
    """Where the agent stopped. answer is what the user gets; empty_reason says why there is none. taken_back: koda has sent the agent on from this
    answer and told the screen that it does not count."""

    answer: str = ""
    finish: str = "unknown"
    taken_back: bool = False
    reasoning_tokens: int = 0

    @property
    def empty(self) -> bool:
        return not self.answer.strip()

    @property
    def empty_reason(self) -> str:
        if not self.empty:
            return ""
        if self.finish == "length":
            return "length_truncation"
        return "unknown" if self.finish == "unknown" else "no_content"


@dataclass(frozen=True)
class Check:
    name: str
    run: Callable[[Stop], Awaitable[str]]       # the note for the model, or "" when the answer may stand
    times: int = 1                              # how often it may object


@dataclass
class Tokens:
    """What a conversation has cost until now, the replies that write a memo included."""

    input: int = 0          # what the server had to read
    cached: int = 0         # what it still knew
    output: int = 0

    def count(self, usage: dict | None) -> None:
        if usage:
            known = (usage.get("input_token_details") or {}).get("cache_read") or 0
            self.input, self.cached, self.output = self.input + usage["input_tokens"] - known, self.cached + known, self.output + usage["output_tokens"]


@dataclass
class Turn:
    """One request of the user, with everything that belongs to it alone."""

    task: str
    added: list[str] = field(default_factory=list)          # what the user has said during the work
    start: int = 0                                          # entry of the request in the transcript
    objections: list[str] = field(default_factory=list)     # checks that sent the agent back
    verdict: str | None = None
    verify_detail: str = ""

    @property
    def words(self) -> str:
        return "\n\n".join([self.task, *self.added])


class Loop:
    def __init__(self, model, system: str, transcript: Transcript, context: Context, calls: Calls, on_token, on_phase, callbacks=(),
                 inbox: Callable[[], list[str]] = list, facts: Callable[[], str] = str, did: Callable[[], dict[int, str]] = dict,
                 new_head: Callable[[], str] | None = None, unseen: Callable[[list[str]], None] = lambda files: None, retry_s: float = RETRY_S):
        """inbox: what the user has sent since the last look, while the agent is at work.
        facts, did: what a summary says of the state of things, and of what each request has done, by its entry in the transcript.
        new_head: writes the system prompt anew once the conversation is cut. unseen: hears of files whose text the agent got only by its ends."""
        self.model, self.system = model, SystemMessage(system)
        self.transcript, self.context, self.calls = transcript, context, calls
        self.on_token, self.on_phase = on_token, on_phase
        self.config = {"callbacks": list(callbacks)}
        self._aside = {**self.config, "tags": [ASIDE]}
        self.inbox, self.facts, self.did, self._new_head = inbox, facts, did, new_head
        calls.on_change = lambda id, args: transcript.add("change", call=id, args=args)          # for the next koda, should this one be killed in it
        self.unseen, self.retry_s = unseen, retry_s
        self.turn = Turn("")
        self._extend = False
        self._bad = 0               # replies in a row nobody could use
        self._room = 0              # tokens the last reply was given because the window had no more, 0 for the model's own limit
        self._cleared = 0           # entry at which room was made for a reply that was cut, in this request
        self.tokens = Tokens()
        tools = list(calls.tools.values())
        self._with_tools = model.bind_tools(tools) if tools else model
        # The tools stay in the prompt, or the server would read everything again.
        self._no_calls = model.bind_tools(tools, tool_choice="none") if tools else model

    # --- a request ---

    async def run(self, turn: Turn, checks: list[Check]) -> Stop:
        turn.start = self.context.request = self.transcript.user(turn.task).n
        self.turn, self._cleared = turn, 0
        try:
            return await self.settle([Check("thinking", self._thinking), *checks])
        except BaseException:       # stopped by the user, or the server is gone: the conversation has to stay one that can go on
            self.transcript.close_calls(self.calls.begun)
            self.heard()            # what only a sub-agent has heard until now
            raise

    async def _thinking(self, stop: Stop) -> str:
        """A local server may end a thought at the limit and report a normal stop before the model has taken action. A thought far beyond the limit was
        not ended by it: some servers refuse the limit or pass over it."""
        limit = getattr(self.model, "auto_thinking_budget", 0)
        if limit <= stop.reasoning_tokens < 1.25 * limit and stop.finish == "stop" and not self.calls.limits.over and "thinking" not in self.turn.objections:
            return note_text("thinking_limit")
        return ""

    async def settle(self, checks: list[Check]) -> Stop:
        best: Stop | None = None        # the last answer with text: a continuation that breaks or says nothing must not lose it
        turn = self.turn
        while True:
            try:
                stop = await self.work()
            except Exception as e:
                if best is None:
                    raise
                self.on_phase("note:fell_back")
                if turn.verdict != "fail":      # the answer was sent back for a reason, so it is not shown as if all were well
                    turn.verdict = "unverified"
                    turn.verify_detail = fact("verdict_fell_back", error=type(e).__name__)
                return best
            silent = stop.empty and best is not None and "empty" in turn.objections
            if silent:      # not before it was asked: the older answer can be the one that was refused
                stop.answer, stop.taken_back = best.answer, best.taken_back
            if not stop.empty:
                best = stop
            if stop.finish == "content_filter":
                # A filter notice can contain text, but it cannot confirm completion. Do not ask for the filtered content again.
                turn.verdict, turn.verify_detail = "unverified", fact("verdict_filtered")
                return stop
            for check in checks:
                text, before = await check.run(stop), turn.objections.count(check.name)
                if text and before < check.times and (check.name == "empty" or not self.calls.limits.spent):
                    if check.name == "no_work" and not self.calls.limits.used:          # a claim without any work is nothing to fall back on
                        best = None
                    if check.name != "empty":       # new instructions, so what the agent was stuck in before does not count against it
                        self.calls.limits.forgive()
                    if check.name == "verify":      # the person has read this answer, so they hear why it goes on
                        self.on_phase("edit:" + said(turn.verify_detail).partition("\n")[0])
                        self.transcript.note(check.name, text, why=stored(turn.verify_detail))
                    else:
                        stop.taken_back = True
                        self.on_phase(f"sent_back:{check.name}")
                        self.transcript.note(check.name, text)
                    self._extend = check.name == "thinking"
                    turn.objections.append(check.name)
                    break
            else:
                if silent and turn.verdict is None:
                    turn.verdict, turn.verify_detail = "unverified", fact("verdict_no_second_answer")
                return stop

    # --- until the next stop ---

    async def work(self) -> Stop:
        """Rounds of a reply and its calls. A reply without a call ends them. What the user sends while it is written waits, and begins the next request."""
        limits, told, since = self.calls.limits, False, len(self.transcript.entries)
        while True:
            self.heard()
            over = limits.over
            if over and not told:
                told = True
                self.transcript.note("limit", note_text("limit", why=over))
            reply = await self.reply(answer_only=bool(over))
            if (reads := self.transcript.reads) and not filtered(reply):        # also of a turn that was broken off behind them: this request has shown them
                shortened = self.transcript.limits
                for result in self.transcript.unread():
                    if result.n not in shortened and result.data["ok"] and (accept := reads.get(result.data["call"])):
                        accept()
                reads.clear()
            self._extend = False
            got = sort_out(reply, self.calls.tools)
            if went_round(reply):       # what was dropped goes from the screen too
                self.on_phase("lost:endless")
            if got.keep is not None:
                self.transcript.ai(got.keep, meter=self.context.meter)
            for answer in got.answers:
                self.transcript.tool(answer)
            self._bad = self._bad + 1 if got.bad or over and got.calls else 0       # some servers know no tool_choice
            stuck = self._bad > _BAD_IN_A_ROW
            if got.note and not stuck:
                self.transcript.note("cut", got.note)
            if not stuck and self._cut_short(reply):
                self._cleared = len(self.transcript.entries)
                await self.make_room()
            if got.calls:
                with pending_reads() as self.transcript.reads:
                    await self.calls.run(got.calls, self._ended)
            if stuck or not got.calls and not got.bad:
                finish = (reply.response_metadata or {}).get("finish_reason") or "unknown"
                return Stop(self.transcript.answer_since(since).strip("\n"), finish, reasoning_tokens=thought_tokens(reply, self.context.ratio))

    def _cut_short(self, reply) -> bool:
        """Whether replies keep ending for want of room in the window, and not at a limit of the model's own, and a cut of the conversation would give the next
        one much more. After the first one the model hears that it has to write in smaller parts, and for that it needs what it has read in sight. Only once until
        something is written: whoever has to read again what went out of sight would go round."""
        written, context = (reply.usage_metadata or {}).get("output_tokens") or self._room, self.context
        if self._bad < 2 or not was_cut(reply) or not self._room or written < 0.9 * self._room or context.size() < context.limit - context.space // 2:
            return False
        since = self.transcript.entries[self._cleared:] if self._cleared else None
        return since is None or any(e.kind == "tool" and e.data["ok"] and e.data["name"] in EDIT_TOOLS for e in since)

    def _ended(self, result: ToolMessage) -> None:
        self.transcript.tool(result)
        for path in result.additional_kwargs.get("pictures", ()):
            self.on_phase(f"picture:{path}")

    def heard(self) -> bool:
        """Takes what the user has said meanwhile into the conversation. False when there is nothing."""
        texts = self.inbox()
        if texts:
            self.calls.limits.forgive()
        for text in texts:
            self.turn.added.append(text)
            self.transcript.user(text)
            if about := getattr(text, "about", ""):
                self.transcript.note("whose", about)
        return bool(texts)

    # --- one reply ---

    async def reply(self, answer_only: bool = False):
        """The next reply of the model. A prompt that does not fit is made smaller."""
        if self.context.full:
            await self.make_room()
        model, refused = self._no_calls if answer_only else self._with_tools, 0
        while True:
            try:
                return await self._ask(model, self.transcript.view(), self.context.reply_limit(short=refused > 0))
            except Exception as e:
                refused += 1
                if not is_overflow(e) or refused == _REFUSED:
                    raise
                # Many servers add the reply they were asked for to the prompt, so a shorter one may be all it takes.
                if refused > 1 or self.context.reply_limit(short=True) == self.context.reply_limit():
                    remember_window(self.model, size := self.context.size())         # for the next requests, which make room before they reach it
                    self.context.window = size // 2
                if self.context.full:
                    await self.make_room(memo=False)

    async def _ask(self, model, messages: list, tokens: int | None, aside: bool = False):
        """One reply to these messages. A lost connection or a busy server repeats only this call, until retry_s is over.
        aside: it stands beside the conversation, so nothing of it is shown."""
        options = {"max_completion_tokens": tokens} if tokens else {}
        if not aside:
            self._room = tokens or 0
        if aside or self._extend:       # a memo may get little room, and it must not all go into the thought
            options.update(thinking_for(self.model, tokens or self.context.max_output, longer=not aside))
        key, silent, lost_at = model_key(self.model), False, None
        watch = not aside and self._bad < _BAD_IN_A_ROW         # what goes round at every try is what the user wants, or all there will be

        def shown(text: str) -> None:
            if not aside:
                self.transcript.writing += text
                self.on_token(text)

        for wait in chain(_WAITS_S, repeat(_WAITS_S[-1])):
            if not aside:
                self.transcript.writing = ""
            try:
                stream = model.astream([self.system, *messages], self._aside if aside else self.config, **options)
                reply = await receive(stream, shown, self.on_phase, watch=watch)
                self.tokens.count(reply.usage_metadata)
                if not aside:
                    self.context.measure(reply.usage_metadata)
                if broken_off(reply, ends_well.get(key, True) and not silent):
                    silent = True           # twice in a row it is the way of this server
                    raise ConnectionError("the server broke off in the middle of a reply")
                ends_well[key] = bool((reply.response_metadata or {}).get("finish_reason"))
                return reply
            except Exception as e:
                now, pause, first = time.monotonic(), max(wait, asked_to_wait(e)), lost_at is None
                lost_at = now if first else lost_at
                if not is_transient(e) or now + pause - lost_at > self.retry_s:
                    raise
                if not aside:       # what it has streamed goes from the screen
                    self.on_phase(f"lost:{how_lost(e)}")
                if first:
                    self.on_phase("wait:server")
                await asyncio.sleep(pause)

    # --- room in the window ---

    async def make_room(self, memo: bool = True) -> None:
        """The one way to make room: a memo while the agent still sees everything, then old results by their two ends, and when that does not free
        enough, a summary in the place of all but the newest steps. When it is the newest results that are too much, only they become shorter.
        memo: not when the server has just refused the prompt."""
        context = self.context
        cut = context.burst()
        if not cut and context.old(context.recent()):
            if memo:
                first = context.recent(0)           # only the newest step stays for certain: the memo takes room from the others
                with context.room_for_a_memo():
                    await self.jot(first)
            self.calls.limits.forget()
            if context.shorten():
                self.on_phase("note:shortened")
                return
            self.on_phase("note:summary")
            self.start_over(context.recent())
        if cut or context.squeeze():
            self.calls.limits.forget()
            self.on_phase("note:cut")
            limits = self.transcript.limits
            if half := [e for e in self.transcript.unread() if e.n in limits]:          # of all others the agent has seen the whole
                self.unseen(list(filter(None, map(self._file, half))))
                self.transcript.note("portions", note_text("portions", cut=len(half)))

    async def jot(self, first: int, between: bool = False) -> None:
        """The agent writes down what it still needs of what goes out of sight, which is all in front of entry `first`. What a file has told it, it has
        often only thought, and without a memo it reads the same again. The question stands beside the conversation, which the server has in its cache,
        and only the memo joins it. between: no request is running, so there is nothing to go on with."""
        self.on_phase("wait:memo")
        room, again = self.context.memo_room, self._again()
        question = note("memo_wanted", "\n".join(filter(None, [note_text("memo_wanted", tokens=room), self._leaving(first), again])))
        try:
            reply = await self._ask(self._no_calls, self.transcript.view(question), self.context.reply_limit(beside=count_tokens([question])), aside=True)
        except Exception as e:
            if is_transient(e):         # the server is gone, and the conversation would be cut for nothing
                raise
            return                      # a help, not a condition: the cut has to come either way
        if text := text_of(reply.content).strip():
            memo = first_tokens(text, room)
            self.transcript.note("memo", "\n".join(filter(None, [note_text("memo_between" if between else "memo", memo=memo), again])), cut=was_cut(reply) or memo != text)

    def _leaving(self, first: int) -> str:
        """The files the agent has in sight in front of entry `first`, by their names. Asked only for what it needs, a small model wrote down how it
        would judge them and not one of its findings, and read them all again."""
        limits = self.transcript.limits
        files = dict.fromkeys(self._file(e) for e in self.transcript.steps() if e.kind == "tool" and e.n < first and e.n not in limits)
        files.pop("", None)
        return note_text("leaving", files=", ".join(files)) if files else ""

    def _file(self, result: Entry) -> str:
        """The file whose text a result has brought into sight, "" for any other result. One that was shortened can be looked up by its step."""
        call = self.transcript.call_of(result)
        while result.data.get("ok", True) and call.get("name") == "recall":
            try:
                step = int(call["args"].get("step"))
            except (TypeError, ValueError):
                return ""
            if not 0 <= step < result.n or self.transcript.entries[step].kind != "tool":
                return ""
            call = self.transcript.call_of(result := self.transcript.entries[step])
        return str(call["args"].get("path") or "") if result.data.get("ok", True) and call.get("name") == "read_file" else ""

    def _again(self) -> str:
        """What the agent has to know when the request goes round, "" when it does not. A job that needs more than the window holds is read, cut away
        and read again, for as long as there are calls. Only what it has seen whole counts as read."""
        before, now, came, cut, edited, times = set(), {}, [], {}, False, 1
        for e in self.transcript.entries[self.turn.start:]:
            if e.kind == "tool":
                came.append(e)
            elif e.kind == "short":
                cut = {int(n) for n in e.data["limits"]}
            elif e.kind == "ai":
                now |= dict.fromkeys(self._file(r) for r in came if r.n not in cut)
                came, edited = [], edited or any(c["name"] in EDIT_TOOLS for c in e.data["calls"])
            elif e.kind == "note" and e.data["note"] == "memo":
                before, now, edited, times = before | now.keys(), {}, False, times + 1
        twice = [path for path in now if path and path in before]
        if not twice or edited:
            return ""
        said = [note_text("again", times=times, files=", ".join(twice[:_NAMED]))]
        return "\n".join(said + [note_text("again_share")] * ("delegate" in self.calls.tools))

    def start_over(self, first: int) -> None:
        """A summary in the place of everything in front of entry `first`. The server has to read much of the conversation again now, so this is the
        time for a new system prompt too."""
        if self._new_head:
            self.system = SystemMessage(self._new_head())
            self.context.set_system(self.system)
        text = compose(self.transcript, first, self.turn.start, self.did(), self.facts(), self.context.summary_room)
        self.transcript.add(SUMMARY, text=text, keep=first, ratio=self.context.ratio, meter=self.context.meter)

    async def compact(self) -> None:
        """/compact: a summary at once, of everything in front of the last reply. No request is running. Nothing happens where the memo could be longer."""
        self.turn.start = self.context.request = len(self.transcript.entries)
        last = self.transcript.last("ai")
        if last and self.context.old(last.n) > self.context.memo_room:
            await self.jot(last.n, between=True)
            self.start_over(last.n)
