from __future__ import annotations

import asyncio
import hashlib
import json
import os
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path
from textwrap import indent

from langchain_core.callbacks import BaseCallbackHandler

from ..approvals import acts_on_a_server, is_read_only
from ..credentials import redact
from ..checkpoint import Edit
from ..facts import Fact, fact, joined
from ..files import content_id
from ..notes import AT_WORK, SUB_AGENTS
from ..proc import exit_code, was_running
from ..prompts import note_text
from ..textfile import both_ends, printable
from ..toolnames import DELETE_TOOLS, LOOK_TOOLS, OWN_TOOLS, SHELL_TOOLS, TALK_TOOLS
from ..toolnames import EDIT_TOOLS as _EDITS
from ..tools.edit import Written
from ..transcript import text_of
from ..workspace import Workspace

_SHORT = 300        # characters of a call in one line, and of the first line that came back
_LONG = 3000        # characters of a command, and of what came back from a call, that anybody reads of it afterwards

EDIT_TOOLS = _EDITS | DELETE_TOOLS


def arguments(name: str, args) -> str:
    """What a call was made with, as one text: its command, the path it changes, or all of it."""
    args = args if isinstance(args, dict) else {}
    if name in SHELL_TOOLS or name in EDIT_TOOLS:
        return str(args.get("command" if name in SHELL_TOOLS else "path") or "")
    return json.dumps(args, ensure_ascii=False, default=str)[1:-1]


def _text(output) -> str:
    content = getattr(output, "content", output)
    return content if isinstance(content, str) else text_of(content) or str(content)        # tools of servers give a list of blocks


def _shown(text: str) -> str:
    return redact(printable(text))[0]


def short(text: str) -> str:
    """In one line, both ends of it: the check behind a long script stands at its end."""
    text = " ".join(_shown(text).split())
    return text if len(text) <= _SHORT else f"{text[:_SHORT // 2]} … {text[-_SHORT // 2:]}"


def _first_line(text: str) -> str:
    """What a tool says first: a shell the exit code, an edit what it has changed, a failure its reason."""
    return short(next((line for line in text.splitlines() if line.strip()), "(no output)"))


def _came(ok: bool, said: str) -> str:
    """What came of a command, for the record of a turn: its result can go on with what the model has to do next."""
    if ok and (code := exit_code("run_command", said)) is not None:
        return f"exit_code={code}"
    return fact("did_goes_on" if ok and was_running("run_command", said) else "did_not_finish")


def _has_shown(name: str, said: str) -> bool:
    """Whether a command has shown something. A diff that finds a difference and a search that finds nothing end with 1 too, but a single line behind such a
    code is mostly a complaint, as of cat about a file that is not there."""
    code, output = exit_code(name, said), said.partition("\n")[2]
    return code == 0 or code is not None and (output == "(no output)" or "\n" in output.strip())


def _outcome(name: str, ok: bool, output: str) -> str:
    """How a call ended. A shell tool has done its work whatever the command says, so there the exit code stands. Whether it is a failure or what was
    wanted, as of a search that should find nothing, is for the reader to say."""
    if not ok:
        return "failure"
    if (code := exit_code(name, output)) is not None:
        return f"exit code {code}" if code else "success"
    if name in SHELL_TOOLS or was_running(name, output):
        return "no exit code"
    return "success"


_STOPPED = {"koda": "blocked by koda", "declined": "blocked by the user", "in_words": "the user said something else instead of approving"}      # why a call never ran


@dataclass
class McpWrite:
    """One tool and argument set in a turn. Two delegates can propose it at the same time."""

    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    uncertain: bool = False


class ToolLog(BaseCallbackHandler):
    """What has really run in this turn, sub-agents included: the evidence of the verifier, and what a record says of the turn."""

    run_inline = True       # not in a thread: sub-agents side by side write into one log

    def __init__(self, root: str | Path | None = None) -> None:
        """root: the workspace. With it the log also sees what the edit tools do to their files."""
        self.root = Path(root).resolve() if root else None
        self.calls: list[tuple[str, str, bool, str]] = []       # (tool, what it was called with, whether it did its work, what came back) as they ended
        self.refused: list[tuple[str, str, str]] = []        # (tool, argument, one of _STOPPED); these calls never ran
        self.checkpoint: str | None = None      # the workspace before the turn (Checkpoints.take), None while nothing can have changed it
        self.after = ""             # the same as the verifier has seen it, while no call has begun since
        self.ran: list[str] = []        # what else than the edit tools can have changed files: commands, and tools of servers
        self.on_edit = lambda path, edit: None      # hears of each change of an edit tool, so that it can outlive this koda
        self._pending: dict[str, tuple[str, str]] = {}          # calls at work: (tool, what it was called with)
        self._by_file: dict[str, list[Edit]] = {}       # what the edit tools have done, by file and in order. The undo tool counts as one
        self._looks: dict[str, tuple[str, str]] = {}    # edit tools at work: (file, what they have found there)
        self._started: dict[int, int] = {}          # number of a job: how many calls the turn had made when it began
        self._since: dict[int, int] = {}            # position in calls of its result: the same number, -1 for a job of an earlier turn
        self._whose: dict[str, str] = {}            # calls of sub-agents at work: whose, see notes.AT_WORK
        self._by: dict[int, str] = {}               # positions in calls of theirs: whose
        self._returns: dict[int, Fact] = {}         # positions in calls of the undo tool, where files went back, and what it says of that
        self._writes: dict[tuple[str, bytes], McpWrite] = {}

    def mcp_write(self, call: dict) -> McpWrite:
        """A new model reply can give the same operation a different id and key order."""
        args = json.dumps(call["args"], sort_keys=True).encode()
        key = call["name"], hashlib.sha256(args).digest()
        if key not in self._writes:
            self._writes[key] = McpWrite()
        return self._writes[key]

    @property
    def uncertain_writes(self) -> Fact | str:
        tools = dict.fromkeys(name for (name, _), operation in self._writes.items() if operation.uncertain)
        return fact("mcp_uncertain", tools=", ".join(tools)) if tools else ""

    def on_tool_start(self, serialized, input_str, *, run_id=None, inputs=None, **kwargs) -> None:
        name, call, args = (serialized or {}).get("name") or "tool", str(run_id), inputs if isinstance(inputs, dict) else {}
        self.after = ""
        self._pending[call] = name, (said := arguments(name, args))
        self._whose[call] = AT_WORK.get()
        if name in EDIT_TOOLS:
            if self.root and self._in_project(path := self._place(name, said)):
                self._looks[call] = path, content_id(self.root / path)
        elif name == "run_command" and not is_read_only(said, self.root):
            self.ran.append(short(said))
        elif name not in OWN_TOOLS or acts_on_a_server(name, args):
            self.ran.append(f"{name}({short(said)})")

    def _place(self, name: str, path: str) -> str:
        """The file an edit tool will change, relative to the workspace. delete_path takes a link itself, the others what it points to."""
        if self.root is None:
            return path
        p = Workspace(self.root).place(path)
        try:
            p = p.parent.resolve() / p.name if name == "delete_path" else p.resolve()
        except (OSError, ValueError, RuntimeError):
            pass
        return os.path.relpath(p, self.root)

    @staticmethod
    def _in_project(place: str) -> bool:
        """Not a helper script in the temp folder, which changes nothing of the project."""
        return place.split(os.sep)[0] != ".."

    def _done(self, run_id, ok: bool, beside=None) -> None:
        look = self._looks.pop(str(run_id), None)
        if isinstance(beside, Written) and self.root:
            path = os.path.relpath(beside.file, self.root)
            if self._in_project(path):
                self.was_at(path, beside.found, beside.left)
        elif look and (ok or look[1] == "folder" and self._pending[str(run_id)][0] in DELETE_TOOLS):
            # A recursive delete can fail halfway. An atomic edit that fails never owns a concurrent change.
            self.was_at(*look)

    def was_at(self, path: str, found: str, left: str | None = None) -> None:
        """An edit tool, or the undo tool, has been at a file and has found this content there."""
        if left is None:
            left = content_id(self.root / path)
        if left != found:
            self._by_file.setdefault(path, []).append(edit := Edit(found, left))
            with suppress(OSError):         # a full disk costs the way back after a crash, not the turn
                self.on_edit(path, edit)

    @property
    def edits(self) -> dict[str, list[Edit]]:
        """Keep pending calls visible for review. Their unknown result grants no ownership for undo."""
        out = {path: list(calls) for path, calls in self._by_file.items()}
        for path, found in self._looks.values():
            out.setdefault(path, []).append(Edit(found, None))
        return out

    def on_tool_end(self, output, *, run_id=None, **kwargs) -> None:
        """What a tool of koda's own has to tell beside its text stands in the artifact: see run_command, job and undo."""
        text, ok, beside = _text(output), getattr(output, "status", "") != "error", getattr(output, "artifact", None)
        self._done(run_id, ok, beside)
        if entry := self._pending.pop(str(run_id), None):
            (name, args), self._by[len(self.calls)] = entry, self._whose.pop(str(run_id), "")
            if beside and name == "job":
                return self.job_done(*beside)
            if beside and name == "run_command":
                self._started[beside] = len(self.calls)
            if beside and name == "undo":
                self._returns[len(self.calls)], = beside
            self._record(name, args, ok, text)

    def job_done(self, number: int, command: str, text: str) -> None:
        """Takes the end of a command that was started earlier for the result of that command."""
        began = self._since[len(self.calls)] = self._started.get(number, -1)
        if any(at > began for at in self._changes()):       # its place in the list would say that it speaks of the files as the last edit left them
            code, _, output = text.partition("\n")
            text = f"{code} {note_text('began_earlier')}\n{output}"
        self._record("run_command", command, True, text)

    def on_tool_error(self, error, *, run_id=None, **kwargs) -> None:
        if isinstance(error, asyncio.CancelledError):
            return          # it stays among those that were stopped halfway. Older versions of langchain-core do not tell of it
        self._done(run_id, False)
        if entry := self._pending.pop(str(run_id), None):
            self._by[len(self.calls)] = self._whose.pop(str(run_id), "")
            self._record(*entry, False, f"{type(error).__name__}: {error}")

    def _record(self, name: str, args: str, ok: bool, text: str) -> None:
        self.calls.append((name, args, ok, both_ends(_shown(text).strip(), _LONG)))

    def refuse(self, call: dict, why: str) -> None:
        """A gate stopped this call. Without a record a declined call looks like an agent that did not try."""
        self.refused.append((call["name"], arguments(call["name"], call["args"]), why))

    @property
    def declined(self) -> bool:
        return any(why == "declined" for *_, why in self.refused)

    @property
    def idle(self) -> bool:
        """Whether nothing was done in this turn and nothing was kept from it. The end of a job that an earlier turn has started is no call."""
        return not self.refused and all(self._since.get(i) == -1 or name in TALK_TOOLS for i, (name, *_) in enumerate(self.calls))

    @property
    def only_talked(self) -> bool:
        return all(name in TALK_TOOLS for name, *_ in self.calls)

    @property
    def has_looked(self) -> bool:
        """Whether a tool has come back with something of the workspace in this turn."""
        return any(ok and name not in TALK_TOOLS and (name not in SHELL_TOOLS or _has_shown(name, said)) for name, _, ok, said in self.calls)

    @property
    def edits_all_failed(self) -> bool:
        """A failed edit alone cannot stand for completed work, even with the optional verifier switched off."""
        edits = [ok for name, _, ok, _ in self.calls if name in EDIT_TOOLS]
        return bool(edits) and not any(edits) and not self.ran and not self._returns

    def _edits(self) -> list[int]:
        """Positions in calls of the edit tools that changed the project."""
        return [i for i, (name, arg, ok, _) in enumerate(self.calls) if name in EDIT_TOOLS and ok and self._in_project(self._place(name, arg))]

    def _changes(self) -> list[int]:
        """The same with what the undo tool has put back."""
        return sorted([*self._edits(), *self._returns])

    @property
    def edited(self) -> list[str]:
        """Paths changed through the edit tools, in order, each once."""
        return list(dict.fromkeys(self.calls[i][1] for i in self._edits()))

    def edited_by(self, whose: str) -> list[str]:
        """Of one sub-agent, see notes.AT_WORK, also outside of the project. What its commands have changed nobody knows."""
        return list(dict.fromkeys(path for i, (name, path, ok, _) in enumerate(self.calls) if name in EDIT_TOOLS and ok and self._by.get(i) == whose))

    @property
    def put_back(self) -> list[str]:
        """What the undo tool has reported, of the calls that put files back."""
        return list(self._returns.values())

    def digest(self) -> Fact:
        """What this turn has done, for the record of it. Written by koda, so it cannot claim work that did not happen."""
        ran = [(args, ok, said) for name, args, ok, said in self.calls if name == "run_command"]
        halfway = [short(args) for name, args in self._pending.values() if name not in LOOK_TOOLS | TALK_TOOLS and name not in SUB_AGENTS]
        others = sum(name != "run_command" and name not in EDIT_TOOLS | TALK_TOOLS for name, *_ in self.calls) - len(self._returns)
        others -= sum(write.uncertain for write in self._writes.values())
        return joined(" · ", filter(None, [
            self.edited and fact("did_edited", files=short(", ".join(self.edited))),
            *self.put_back,
            ran and fact("did_ran", n=len(ran), last=short(ran[-1][0]), came=_came(*ran[-1][1:])),
            halfway and fact("did_halfway", calls=", ".join(halfway)),
            self.uncertain_writes,
            others > 0 and fact("did_looked", n=others)]))

    def evidence(self, room: int = 10**9, *, include_reads: bool = False) -> str:
        """Every call in one line, in order. Behind it all that was typed and all that came back, as far as `room` characters reach, the newest first:
        the last checks decide. For verification the diff and looked() carry the edits and reads. A check without a diff needs the reads here."""
        omit = EDIT_TOOLS if include_reads else LOOK_TOOLS | EDIT_TOOLS
        lines = [self._line(i) for i in range(len(self.calls))]
        left = room - sum(map(len, lines))
        for i in reversed(range(len(lines))):
            longer = "" if self.calls[i][0] in omit else self._line(i, whole=True)
            if longer and len(longer) - len(lines[i]) <= left:
                left -= len(longer) - len(lines[i])
                lines[i] = longer
        gone = 0
        while left < 0 and gone < len(lines) - 1:
            left, gone = left + len(lines[gone]), gone + 1
        blocks = [f"(earlier calls, left out for length: {gone}. That does not mean that they were not run)"] if gone else []
        blocks += lines[gone:] + [f"- (not run) {name}({short(args)}): {_STOPPED[why]}" for name, args, why in self.refused]
        return "\n".join(blocks) or "(none)"

    def looked(self, room: int = 10**9) -> str:
        """What came back from reading and searching, the newest first as far as `room` characters reach. A table or a summary is right or wrong by this alone."""
        out = {}
        for i in reversed(range(len(self.calls))):
            name, _, ok, said = self.calls[i]
            if name in LOOK_TOOLS and ok and ("\n" in said or len(said) > _SHORT) and len(block := self._line(i, whole=True)) <= room:
                out[i], room = block, room - len(block)
        return "\n".join(out[i] for i in sorted(out))

    def _line(self, i: int, whole: bool = False) -> str:
        """whole: set in, so that no output can pass for another line of the list."""
        name, args, ok, said = self.calls[i]
        outcome = _outcome(name, ok, said)
        if whole:
            args, said = indent(both_ends(_shown(args), _LONG), "    ").strip(), "\n    " + indent(said or "(no output)", "    ").strip()
        else:
            args, said = short(args), " " + _first_line(said) + " …(rest of the output left out)" * ("\n" in said)
        return f"- #{i + 1} {name}({args}) → {outcome}:{said}"
