"""The tool calls of a reply. Each takes the same way (limits, arguments, permission, the tool, its output) and gets exactly one result."""
from __future__ import annotations

import asyncio
import base64
import json
import os
import re
import time
from contextlib import nullcontext, suppress
from itertools import groupby

from langchain_core.messages import ToolMessage
from langchain_core.tools import ToolException
from pydantic import ValidationError

from ..approvals import Changed, acts_on_a_server, command_text, is_read_only, looks_into_home
from ..artifacts import ROOM, Drawn, Kept
from ..config import DEFAULT_CONTEXT_BUDGET, MAX_TOOL_OUTPUT
from ..credentials import MASK, redact
from ..denygate import check_command
from ..diffs import shortened
from ..facts import fact, joined, said
from ..mcp import ServerGone
from ..notes import AGREED, CALL
from ..proc import exit_code
from ..prompts import note_text
from ..textfile import both_ends, printable
from ..threads import in_thread
from ..tools.ask import reply
from ..tools.edit import Written
from ..toolnames import EDIT_TOOLS, OWN_TOOLS, SAFE_TOOLS, SHELL_TOOLS, SIDE_BY_SIDE
from ..tools.filesystem import CUT_MARKS
from ..tools.sandbox import can_seal
from ..transcript import _sendable
from ..words import phrase
from .toollog import McpWrite, ToolLog, short


def tool_error(call: dict, text: str, fate: str = "never") -> ToolMessage:
    """fate: that of the call. Most errors stand in place of one that never ran, see Transcript.tool."""
    return ToolMessage(content=text, tool_call_id=call.get("id") or "", name=call.get("name"), status="error", additional_kwargs={"fate": fate} if fate else {})


# --- permission ---

class Gate:
    """Which calls may run. Everything outside SAFE_TOOLS is asked about, and the deny gate looks at a shell command before anybody is asked."""

    def __init__(self, approver, root=None, mcp_auto_approve=(), log=None, about=None, takes_away=None, on_wait=lambda call: None, on_refused=lambda why: None, on_changed=lambda words: None, only_read=()):
        """approver: (tool name, args, what koda has to say about the call, where it has something) -> yes, no, a Changed, or None for other words: see SessionApprover.
        about: {tool: function of its arguments}, what a person is asked where the arguments do not tell, None for a call that changes nothing, a ToolException for one that cannot be done.
        takes_away(call): the files whose uncommitted content a call would throw away along with its own changes.
        on_wait: hears of a call for which a person is asked, and with None that they have answered. on_refused: why a command that they have changed does not run.
        on_changed: what they have made of a command, once that has run. only_read: tools of MCP servers that change nothing, as the server says."""
        self._approver, self._about, self._takes_away = approver, about or {}, takes_away
        self.root, self._log = root, log
        self._auto = getattr(approver, "auto", False)                   # --yolo: nobody is there to be asked
        self.mcp_auto = frozenset(name for name in mcp_auto_approve if name.startswith("mcp__")) - OWN_TOOLS
        self._only_read = self.mcp_auto & frozenset(only_read)
        self._on_wait, self._on_refused, self.on_changed = on_wait, on_refused, on_changed
        self._told: set[str] = set()                                    # files the agent has been warned about
        self._in_words = False      # the user has answered to a call of this reply with something else than yes or no

    def _refuse(self, call: dict, text: str, why: str = "koda") -> ToolMessage:
        if self._log is not None:
            self._log.refuse(call, why)
        if not call.get("changed"):
            return tool_error(call, text, "never" if why == "koda" else "declined")
        refused = tool_error(call, f"{text}\n{note_text('rewritten_in_vain', command=short(command_text(call['args'])))}", "declined")
        refused.additional_kwargs["args"] = call["args"]
        return refused

    def _blocked(self, call: dict) -> ToolMessage | None:
        """No approval, --yolo included, gets past a deny."""
        if call["name"] != "run_command":
            return None
        command = command_text(call["args"])
        if mark := next((m for m in (MASK, *CUT_MARKS) if m in command), ""):
            if call.get("changed"):
                self._on_refused(phrase("approval.masked", mark=mark))
            return self._refuse(call, note_text("mark_in_command", mark=mark))
        tier, reason = check_command(command, self.root) or ("", "")
        if tier == "deny":
            if call.get("changed"):
                self._on_refused(said(reason))
            return self._refuse(call, note_text("denied", reason=reason))
        return self._refuse(call, note_text("needs_a_person", reason=reason)) if tier and self._auto else None

    def asks(self, call: dict) -> bool:
        return call["name"] not in self.mcp_auto and self.may_change(call)

    def mcp_write(self, call: dict) -> McpWrite | None:
        if not call["name"].startswith("mcp__") or not self.may_change(call):
            return None
        if self._log is None:
            self._log = ToolLog(self.root)
        return self._log.mcp_write(call)

    def may_change(self, call: dict) -> bool:
        """Even a preapproved server can change the workspace. Permission cannot recover its previous contents. When the server as well says that a tool
        only reads, it is taken at its word: after a web search /undo would otherwise be about what the person has written meanwhile."""
        name, args = call["name"], call["args"]
        if name == "run_readonly_command":      # without a sandbox it is a shell like the other one
            return not is_read_only(command_text(args), self.root) and (not can_seal() or looks_into_home(command_text(args), self.root))
        if name in self._only_read or name in SAFE_TOOLS and not acts_on_a_server(name, args):
            return False
        return name != "run_command" or bool(args.get("background")) or not is_read_only(command_text(args), self.root)

    def new_reply(self) -> None:
        self._in_words = False

    async def refusal(self, call: dict) -> ToolMessage | None:
        """The answer to a call that may not run, or None. The person can have changed its command before they said yes."""
        if blocked := self._blocked(call):
            return blocked
        if not self.asks(call):
            return None
        lost = await in_thread(self._takes_away, call) if self._takes_away else []
        gone = fact("takes_away", files=", ".join(lost)) if lost else ""
        if self._auto:
            if self._told.issuperset(lost):
                return None
            self._told.update(lost)
            return self._refuse(call, note_text("would_discard", what=gone))
        agreed = None if self._in_words else await self._agreed(call, gone)
        if isinstance(agreed, Changed):
            call["changed"] = call.get("changed") or command_text(call["args"])            # what the agent wanted
            call["args"] = {name: value for name, value in call["args"].items() if name != "description"} | {"command": agreed.command}         # what the agent has said of its own is not said of this one
            return await self.refusal(call)
        if agreed is None:      # what the user has written can be about all that comes after, so the agent reads it first
            self._in_words = True
            return self._refuse(call, note_text("in_words", tool=call["name"]), "in_words")
        return None if agreed else self._refuse(call, note_text("declined", tool=call["name"]), "declined")

    async def _agreed(self, call: dict, gone: str) -> bool | Changed | None:
        """Whether a person says yes, None when they say something else. That may take minutes, and on the event loop the question would also hold up cancelling the turn."""
        try:
            tell = self._about.get(call["name"])
            if (shown := await in_thread(tell, call["args"]) if tell else call["args"]) is None:
                return True
            _, reason = call["name"] in SHELL_TOOLS and check_command(command_text(shown), self.root) or ("", "")
            why = said(joined(". ", filter(None, [gone, reason])))           # the user may not know what a command of git throws away
            if call.get("changed") and not why:
                return True         # they have written it themselves
            if asked := not getattr(self._approver, "allowed", lambda *call: False)(call["name"], shown, why):
                self._on_wait(call)
            answer = await in_thread(self._approver, call["name"], shown, *filter(None, [why]))
            if asked:
                self._on_wait(None)
                call["agreed"] = shown.get("diff")
            return answer
        except asyncio.CancelledError:
            if stop := getattr(self._approver, "cancel", None):
                stop()
            raise


_CHANGED = 1500         # characters that are kept of what somebody has taken out of a command, and of what they have put in


def change_in_words(before: str, after: str) -> str:
    """What the person has made of a command, as something they have said. Of a long one only the lines that differ: a whole script twice would fill the window, and the screen."""
    if len(before) + len(after) < 600 and before.count("\n") + after.count("\n") < 4:
        return reply(f"$ {before}", f"$ {after}")
    old, new = before.splitlines(), after.splitlines()
    first = next((n for n, (a, b) in enumerate(zip(old, new)) if a != b), min(len(old), len(new)))
    same = next((n for n, (a, b) in enumerate(zip(reversed(old[first:]), reversed(new[first:]))) if a != b), min(len(old), len(new)) - first)

    def lines(sign: str, them: list[str]) -> str:
        """The screen shows them as words of the person, so what says that the middle is left out is in their language."""
        text = "\n".join(f"{sign} {line}" for line in them[first:len(them) - same])
        return text if len(text) <= _CHANGED else f"{text[:_CHANGED // 2]}\n{phrase('tool.cut')}\n{text[-_CHANGED // 2:]}"

    return reply(f"$ {short(before)}", "\n".join(filter(None, [lines("-", old), lines("+", new)])))


# --- limits ---

# Calls in a row that brought nothing new. From then on none that was made before runs again, and after as many more no tool runs at all.
NOTHING_NEW = 10


class Limits:
    """How many calls a request may make, and when it only goes round. Refusing a call does not end that: it can be made again for ever."""

    def __init__(self, most: int):
        self.most, self.used = most, 0
        self._known: dict[str, set[int]] = {}       # each call that was made, and what has come back from it
        self._stale = 0                             # calls since the last one that brought something new

    @property
    def spent(self) -> bool:
        return self.used >= self.most

    @property
    def over(self) -> str:
        """Why no more tools run, "" while they may."""
        if self.spent:
            return f"All tool calls that this request may make are used up (limit: {self.most})"
        return f"{self._stale} tool calls in a row have only repeated what was seen before" if self._stale >= 2 * NOTHING_NEW else ""

    def forgive(self) -> None:
        """New instructions have come. The number of calls stays."""
        self._stale = 0

    def forget(self) -> None:
        """The conversation was cut, and what is gone from it may be looked up again."""
        self._known.clear()
        self._stale = 0

    @staticmethod
    def _key(call: dict) -> str:
        """The same command under another heading is the same."""
        return call["name"] + json.dumps({**call["args"], "description": ""}, sort_keys=True, ensure_ascii=False, default=str)

    def refusal(self, call: dict) -> ToolMessage | None:
        if self.over:
            return tool_error(call, note_text("no_more_calls", why=self.over))
        self.used += 1
        if self._stale >= NOTHING_NEW and self._key(call) in self._known:
            self._stale += 1
            return tool_error(call, note_text("nothing_new", times=NOTHING_NEW))
        return None

    def noted(self, call: dict, result: ToolMessage) -> ToolMessage:
        seen, got = self._known.setdefault(self._key(call), set()), hash(str(result.content))
        self._stale = self._stale + 1 if got in seen else 0
        seen.add(got)
        return result


# --- output ---

_DIFF = 20_000          # characters of a diff that are kept for whoever opens the session again


class Output:
    """What a tool returns, made fit for the conversation: one text, credentials masked, a long one without its middle and with a way back to the whole."""

    def __init__(self, store=None, window: int = DEFAULT_CONTEXT_BUDGET, most: int = MAX_TOOL_OUTPUT):
        """store: keeps the whole. most: characters of a result, in a small window a tenth of it."""
        self._store, self.most = store, min(most, window // 10)

    def _way_back(self, name: str, content: str) -> str:
        try:
            ref = self._store.save(name, content) if self._store else None
        except OSError:
            ref = None
        return "\n" + note_text("output_cut", id=ref["id"], lines=ref["lines"]) if ref else ""

    def _pictures(self, result: ToolMessage) -> list[str]:
        """Files with what a call has drawn or looked at, for the person. A tool of koda's own hands it over, a server puts it among its words, and a sub-agent
        has kept its own."""
        if isinstance(result.artifact, Kept):
            return list(result.artifact)
        found = [result.artifact] if isinstance(result.artifact, Drawn) else [
            (base64.b64decode(b["base64"]), result.name) for b in result.content if isinstance(b, dict) and b.get("type") == "image" and b.get("base64")]
        kept = []
        for data, name in found:
            with suppress(OSError, ValueError):         # a full disk, or no picture after all
                kept.append(str(self._store.picture(data, name)))
        return kept

    def fit(self, result: ToolMessage) -> ToolMessage:
        """MCP tools return a list of blocks. Most models take text only and refuse a request with a picture in it, so a picture is only named."""
        content = result.content
        if self._store:
            with suppress(OSError, ValueError):
                result.additional_kwargs["pictures"] = self._pictures(result)
        if result.name in EDIT_TOOLS and result.artifact:
            diff = result.artifact.diff if isinstance(result.artifact, Written) else result.artifact
            result.additional_kwargs["diff"] = shortened(redact(printable(diff))[0], _DIFF)         # masked before anything is cut, or half of a key would stay
        if not isinstance(content, str):
            content = "\n".join(b if isinstance(b, str) else b.get("text") or note_text("no_picture", kind=b.get("type")) for b in content)
        content = redact(printable(content))[0] or "(no output)"
        if len(content) > self.most:
            content = both_ends(content, self.most) + self._way_back(result.name or "tool", content)
        result.content = content
        return result


# --- how a command is run here ---

_ADDED = 60         # characters that a command may need more to go well. Behind more than that stands other work


def _adds_to(failed: str, command: str) -> bool:
    """Whether a command is the one that has failed with something more, around it or at one place in it."""
    if not 0 < len(command) - len(failed) <= _ADDED:
        return False
    old, new = failed.split(), command.split()
    front, back = (len(os.path.commonprefix(pair)) for pair in ([old, new], [old[::-1], new[::-1]]))
    return f" {failed} " in f" {command} " or front + back >= len(old)         # whole words: `npm t` is no part of `npm test`


class Ways:
    """A command that fails and then goes well with something added, without an edit in between, shows how it is run in this project, whatever it does.
    The agent hears of it at that moment, or every session finds it out anew. Whether it is worth a line in the memory is for the agent to say."""

    def __init__(self, root=None):
        self._root = root
        self._failed: dict[str, int] = {}       # commands that have failed since the last edit, with their exit codes

    def noted(self, call: dict, result: ToolMessage) -> ToolMessage:
        if call["name"] in EDIT_TOOLS and result.status != "error":
            self._failed.clear()            # what goes well now may do so because of it
        elif call["name"] == "run_command" and result.status != "error" and (code := exit_code(call["name"], result.content)) is not None:
            command = re.split(r" (?:2>&1|\|)", " ".join(command_text(call["args"]).split()))[0]         # what only reads its output is no part of it
            if code:
                self._failed[command] = code
            elif failed := next((f for f in self._failed if _adds_to(f, command)), ""):
                code = self._failed.pop(failed)
                if not is_read_only(failed, self._root):
                    result.content += "\n" + note_text("went_well", failed=failed, code=code)
        return result


# --- running ---

def _company(name: str) -> str:
    """Neighbouring calls with the same word run side by side, "" for one that runs alone.
    Sub-agents keep to themselves: one may change the file that is read beside it."""
    return name if name == "delegate" else "looks" if name in SIDE_BY_SIDE else ""


def _wrong(tool, args: dict) -> str:
    """What is wrong with the arguments, "" when the tool can take them.
    The tool of a server brings a JSON schema that may allow more than it lists, and the server checks itself."""
    if not isinstance(tool.args_schema, type):
        return ""
    unknown, problems = [a for a in args if a not in tool.args], []
    try:
        tool.args_schema.model_validate(args)
    except ValidationError as e:
        problems = [f"{'.'.join(map(str, p['loc']))}: {p['msg']}" for p in e.errors()]
    if unknown:
        problems.append(f"no such argument: {', '.join(unknown)}")
    return note_text("wrong_arguments", problems="; ".join(problems), tool=tool.name, names=", ".join(tool.args)) if problems else ""


def _in_vain(tool, why: str):
    """The same tool, but all it does is to say why the call cannot be done. Nobody is asked about that, and it is recorded and shown like any call that fails."""
    def fails(**args):
        raise ToolException(why)
    return tool.model_copy(update={"func": fails, "coroutine": None})


def _watch_write(tool, write: McpWrite):
    """Observe the transport error before LangChain turns it into text. Never change another turn's shared tool."""
    def failed(error):
        if isinstance(error, ServerGone) and error.uncertain:
            write.uncertain = True
            return f"{error}\n{fact('mcp_uncertain', tools=tool.name)}"
        handler = tool.handle_tool_error
        return handler(error) if callable(handler) else handler if isinstance(handler, str) else str(error)

    return tool.model_copy(update={"handle_tool_error": failed})


class Calls:
    def __init__(self, tools: list, gate: Gate, limits: Limits, output: Output, callbacks=(), before_change=None, edits=None):
        """before_change: awaited ahead of every call that can change files.
        edits: a lock. Two agents that change one file at the same moment would each write what the other has not seen."""
        self.tools = {t.name: t for t in tools}
        for t in tools:         # LangChain then makes a result with the status "error" of a ToolException, and every callback gets it
            t.handle_tool_error = t.handle_tool_error or True
        self.gate, self.limits, self.output = gate, limits, output
        self._ways = Ways(gate.root) if "remember" in self.tools else None
        self._config = {"callbacks": list(callbacks)}
        self._before_change, self._edits = before_change, edits or nullcontext()
        self.begun: set[str] = set()        # calls of the last reply that a tool has got, however that has ended
        self.on_change = lambda id, args: None          # hears of a call that begins with what the person has made of its arguments

    async def run(self, calls: list[dict], done) -> None:
        """Runs the calls in the order the model wrote them: neighbouring reads side by side, any other call after all earlier ones and before all later ones,
        so that a test sees the edit in front of it. done(message) takes each result as soon as it may."""
        self.gate.new_reply()
        self.begun.clear()
        # Later calls were planned without the answer. Close each one before the loop takes the user's words from its inbox.
        stop = next((i + 1 for i, call in enumerate(calls) if call["name"] == "ask_user"), len(calls))
        for company, group in groupby(map(self._normal, calls[:stop]), lambda call: _company(call["name"])):
            if company:
                await self._side_by_side([*group], done)
            else:
                for call in group:
                    done(await self.one(call))
        for call in calls[stop:]:
            done(tool_error(call, note_text("after_question")))

    @staticmethod
    def _normal(call: dict) -> dict:
        """Some models send null for what they leave open, and half a surrogate pair no file, command or later request can carry."""
        args = call["args"]
        if call["name"] in OWN_TOOLS:
            args = {name: value for name, value in args.items() if value is not None}
        return {**call, "args": _sendable(args)}

    async def _side_by_side(self, calls: list[dict], done) -> None:
        tasks = [asyncio.ensure_future(self.one(c)) for c in calls]
        try:
            await asyncio.wait(tasks)
        finally:        # also when the turn is cancelled: what is finished counts
            for t in tasks:
                t.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            for t in tasks:
                if not t.cancelled() and t.exception() is None:
                    done(t.result())

    async def one(self, call: dict) -> ToolMessage:
        try:
            return self.limits.refusal(call) or self.limits.noted(call, await self._result(call))
        except Exception as e:
            return tool_error(call, note_text("call_broke", error=f"{type(e).__name__}: {e}"))

    async def _result(self, call: dict) -> ToolMessage:
        tool = self.tools.get(call["name"])
        if tool is None:
            return tool_error(call, note_text("no_such_tool", tool=call["name"], tools=", ".join(self.tools)))
        if wrong := _wrong(tool, call["args"]):     # before a person is asked about a call that cannot run
            return tool_error(call, wrong)
        if write := self.gate.mcp_write(call):
            async with write.lock:
                if write.uncertain:
                    return self.gate._refuse(call, fact("mcp_uncertain", tools=tool.name))
                result = await self._invoke(call, _watch_write(tool, write))
                if write.uncertain:
                    result.additional_kwargs["fate"] = "cut"
                return result
        return await self._invoke(call, tool)

    async def _invoke(self, call: dict, tool) -> ToolMessage:
        try:
            if refused := await self.gate.refusal(call):
                return refused
        except ToolException as e:
            tool = _in_vain(tool, str(e))
        if self._before_change and self.gate.may_change(call):
            await self._before_change()
        ROOM.set(self.output.most)
        CALL.set(call["id"])
        AGREED.set(call.pop("agreed", None))
        try:
            async with self._edits if call["name"] in EDIT_TOOLS else nullcontext():
                self.begun.add(call["id"])
                if call.get("changed"):
                    self.on_change(call["id"], call["args"])
                began = time.monotonic()
                result = await tool.ainvoke({"name": call["name"], "args": call["args"], "id": call["id"], "type": "tool_call"}, self._config)
        except Exception as e:      # the model can react to an error; without this one missing permission ends the whole turn
            result = tool_error(call, f"{type(e).__name__}: {e}", "")
        if not isinstance(result, ToolMessage):
            result = ToolMessage(result if isinstance(result, (str, list)) else str(result), tool_call_id=call["id"], name=call["name"])
        result = self.output.fit(result)
        result.additional_kwargs["took"] = round(time.monotonic() - began, 1)
        if before := call.get("changed"):         # now it is something the person has said. A command they did not let run in the end is none, nor one that koda has kept back
            result.content += "\n" + note_text("rewritten", command=short(command_text(call["args"])))
            result.additional_kwargs["args"] = call["args"]
            self.gate.on_changed(change_in_words(before, command_text(call["args"])))
        return self._ways.noted(call, result) if self._ways else result
