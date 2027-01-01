"""A turn from end to end: the models and the tools the settings ask for, the agent at work, and what the caller gets back."""
from __future__ import annotations

import asyncio
import os
import re
from collections import Counter
from contextlib import suppress
from datetime import datetime
from pathlib import Path
from typing import Any, NamedTuple, TypedDict

from langchain_core.messages import ToolMessage
from langchain_core.tools import ToolException

from ..artifacts import ArtifactStore
from ..checkpoint import Checkpoints
from ..config import ModelSettings, load_model_settings
from ..credentials import redact
from ..diffs import fair_share
from ..facts import fact
from ..letters import strange
from ..connections import connections
from ..llm import build_judge, build_model, build_vision_model, match_local_server, model_key, window_of
from ..mcp import load_mcp_tools, read_only_hint
from ..memory import SCOPES, Memory
from ..notes import ASIDE, AT_WORK, TITLE
from ..proc import servers_in
from ..project import Project, load_project
from ..prompts import load_prompt, note_text
from ..seen import Seen
from ..session import Session
from ..skills import load_skills
from ..textfile import both_ends, decode, printable
from ..threads import in_thread
from ..toolnames import SAFE_TOOLS, SHELL_TOOLS
from ..tools import make_all_tools
from ..tools.artifact import make_artifact_tools
from ..tools.ask import make_ask_tool
from ..tools.edit import Editor
from ..tools.memory import make_memory_tool
from ..tools.recall import make_recall_tool
from ..tools.sandbox import find_file
from ..tools.screen import make_screen_tools
from ..tools.shell import job_report
from ..tools.skill import make_skill_tools
from ..tools.todo import as_list, in_words, last_list, make_todo_tool
from ..tools.undo import UndoTool, undo_mark
from ..tools.vision import make_vision_tools
from ..tracing import get_tracer, private_trace
from ..transcript import Decided, Entry, Transcript, answered_calls, text_of
from ..words import phrase
from ..workspace import Workspace
from .calls import Calls, Gate, Limits, Output
from .context import Context
from .crew import Crew, answered, make_crew_tools
from .discards import discards
from .loop import Check, Loop, Stop, Turn
from .title import make_title
from .toollog import ToolLog, arguments, short
from .verify import lacks_grounds, verify

# --- the system prompt ---


def _today() -> str:
    """By the clock of the user's machine."""
    now = datetime.now().astimezone()
    return f"{now:%Y-%m-%d} ({now:%A}, UTC{now:%z})"


def _listed(skills) -> str:
    return "\n".join(f"- {s.name}: {s.description}" for s in skills)


def system_prompt(name: str, skills=(), project: Project | None = None, memory_text: str = "") -> str:
    """What changes least comes first: a server keeps what it has read up to the first difference."""
    parts = [load_prompt(name)]
    if skills:
        parts.append(load_prompt("skills_intro") + "\n" + _listed(skills))
    if project and (text := project.prompt()):
        parts.append(text)
    if memory_text:
        parts.append(load_prompt("memory_intro") + "\n\n" + memory_text)
    # Without the date a model takes the time of its training for today.
    parts.append(load_prompt("today").format(today=_today()))
    # All of this is in English, and a small model slips into it between two calls. To name the language of the screen here draws the answer to a request in another language into it.
    parts.append(load_prompt("language"))
    return "\n\n".join(parts)


_PARTS = {"environment": "Environment", "memory": "Memory", "date": "Today", "rules": "Project rules", "skills": "Skills"}


class Head:
    """The system prompt of a conversation, written once and sent unchanged, also after a restart: a server that finds another beginning reads all of it again.
    What changes later is told in a note, and the prompt is written anew when the beginning of the conversation is cut."""

    def __init__(self, transcript: Transcript, skills, project: Project, memory: Memory, role: str = "koda"):
        """role: the prompt it begins with."""
        self._transcript, self._skills, self._project, self._memory, self._role = transcript, skills, project, memory, role

    def _facts(self) -> dict[str, str]:
        return {
            "environment": self._project.environment,
            "memory": "\n".join(f"- {text}" for scope in SCOPES for text in self._memory.items(scope)),
            "date": _today(),
            "rules": self._project.rules,
            "skills": _listed(self._skills),
        }

    def write(self) -> str:
        text = system_prompt(self._role, self._skills, self._project, self._memory.read())
        self._transcript.add("head", system=text, **self._facts())
        return text

    def current(self) -> str:
        """The prompt for the next request, after a note on what is not as it says any more."""
        last = self._transcript.last("head", "facts")
        if last is None:
            return self.write()
        now = self._facts()
        changed = {name: text for name, text in now.items() if text != last.data.get(name)}
        if changed:
            self._transcript.add("facts", **now)
        if "memory" in changed and self._its_own(last):
            del changed["memory"]
        if changed:
            self._transcript.note("changed", note_text("changed", parts="\n\n".join(f"[{_PARTS[name]}]\n{text or '(none)'}" for name, text in changed.items())))
        return self._transcript.last("head").data["system"]

    def _its_own(self, since: Entry) -> bool:
        """Whether the agent has made all changes of the memory since then itself. Told of them it answers to that, in front of what the user has asked."""
        did = [c["args"] for e in self._transcript.entries[since.n:] if e.kind == "ai" for c in e.data["calls"] if c["name"] == "remember"]
        texts, before = [" ".join(str(args.get("text") or "").split()) for args in did], (since.data.get("memory") or "").split("\n")
        now = [f"- {text}" for scope in SCOPES for text in self._memory.items(scope)]
        came, gone = [line for line in now if line not in before], [line for line in before if line and line not in now]
        return all(line[2:] in texts for line in came) and all(any(part and part in line for args in did if (part := str(args.get("replaces") or ""))) for line in gone)


# --- what an agent is made of ---


class Models(NamedTuple):
    """One model in the ways a turn asks it."""

    name: str
    agent: Any              # thinks as the settings say
    quick: Any              # does not think: a title
    judge: Any              # thinks a little where an answer in a given form can be had that way
    vision: Any = None      # None when no configured model can read images


class Kit(NamedTuple):
    """What an agent has besides the tools for files and commands."""

    memory: Memory
    project: Project = Project()
    skills: list | tuple = ()
    store: ArtifactStore | None = None          # keeps the whole of what is cut
    shared: list | tuple = ()                   # tools its sub-agents have as well: those of servers, for pictures and screens
    own: list | tuple = ()                      # and those that they have not
    about: dict | None = None                   # {tool: what a person is asked where the arguments do not tell}, see Gate


def _what_goes(ws: Workspace):
    """For the question about delete_path: a path alone does not say that it is a folder, and how much is in it."""
    def about(args: dict) -> dict:
        path, shown = ws.place(str(args.get("path") or "")), {"path": args.get("path")}
        if not path.is_dir() or path.is_symlink():
            return shown
        files = sum(1 for _, _, names in os.walk(path) for _ in names)
        return {"about": phrase("approval.folder", n=files), **shown}
    return about


def _words_of_the_user(transcript: Transcript) -> str:
    return "\n".join(e.data["text"] for e in transcript.entries if e.kind == "user")


def _kit(session: Session, ws: Workspace, log: ToolLog, *, project: Project = Project(), vision=None, mcp_tools=(), on_phase=lambda event: None, ask=None) -> Kit:
    memory, skills = Memory(ws.root), load_skills(ws.root)
    store, undo = ArtifactStore(ws.root, session.id), UndoTool(session, log)
    ports = lambda: session.jobs.ports() | servers_in(ws.root)
    shared = [
        *mcp_tools,
        *(make_vision_tools(ws, vision) if vision is not None else ()),
        *make_screen_tools(ws, vision, ports),
        *make_artifact_tools(store),
    ]
    own = [
        *make_memory_tool(memory, lambda scope, text: on_phase(f"memory:{text}"), lambda: _words_of_the_user(session.transcript)),
        *undo.tools(),
        *make_skill_tools(skills),
        *make_ask_tool(ask, ws),
    ]
    return Kit(memory, project, skills, store, shared, own, {"undo": undo.about, "delete_path": _what_goes(ws)})


def _agent_tools(session: Session, ws: Workspace, kit: Kit, crew=None, on_phase=lambda event: None, *, command_timeout: int | None = None) -> list:
    """All tools of the agent of a session, in the order in which they stand in every prompt."""
    listed = make_todo_tool(lambda todos: on_phase(f"todo:{in_words(todos)}"))
    recall = make_recall_tool(session.transcript, lambda: Session.files(ws.root), session.id)
    return [*make_all_tools(ws, session.jobs, session.seen, command_timeout=command_timeout), *kit.shared, *make_crew_tools(crew), *listed, *recall, *kit.own]


def tools_of(session: Session, ws: Workspace, *, images: bool = True, settings: ModelSettings | None = None) -> list:
    """The tools of koda's own that the agent of a session has, for whoever wants to know what they take of the window. None of them is called."""
    kit = _kit(session, ws, ToolLog(ws.root), vision=object() if images else None, ask=print)
    timeout = settings.koda_command_timeout if settings else ModelSettings.model_fields["koda_command_timeout"].default
    return _agent_tools(session, ws, kit, command_timeout=timeout)


def _opted_in(listed: frozenset[str], names: list[str]) -> set[str]:
    """The tools of servers that may run unasked. The user can leave out the server where no other one has a tool of that name."""
    if not listed:
        return set()
    full = Counter(names)
    opted = {name for name in listed if full[name] == 1}
    aliases = {}
    for name in names:
        if name.startswith("mcp__"):
            _, _, tool = name.removeprefix("mcp__").partition("__")
            if tool in listed and not tool.startswith("_") and "__" not in tool:
                aliases[tool] = name if tool not in aliases else None
    return opted | {name for name in aliases.values() if name}


class _Ears:
    """What the user says meanwhile. The agent hears it at its next step, a sub-agent whatever the agent had not heard when it was given its piece."""

    def __init__(self, inbox):
        self._inbox, self._said = inbox, []
        self._known = 0         # how much of it the agent has heard

    def decided(self, text: str, about: str) -> None:
        """Something they have said with their hands. about: see Decided."""
        words = Decided(text)
        words.about = about
        self._said.append(words)

    def heard(self) -> list[str]:
        self._said += self._inbox()
        new, self._known = self._said[self._known:], len(self._said)
        return new

    def listener(self):
        """The inbox of a sub-agent."""
        at = self._known

        def heard() -> list[str]:
            nonlocal at
            self._said += self._inbox()
            new, at = self._said[at:], len(self._said)
            return [note_text("said_meanwhile", text="\n".join(filter(None, [text, getattr(text, "about", "")]))) for text in new]
        return heard


class Agent:
    """The agent of a session for one turn."""

    def __init__(self, session: Session, ws: Workspace, settings: ModelSettings, models: Models, kit: Kit, approver, on_token, on_phase, log: ToolLog,
                 inbox=list, callbacks=()):
        self.session, self.ws, self.settings, self.models, self.kit = session, ws, settings, models, kit
        self.approver, self.on_phase, self.log = approver, on_phase, log
        self.callbacks = [*callbacks, *([] if log in callbacks else [log])]
        self.jobs = session.jobs
        log.on_edit = lambda path, edit: session.transcript.add("edit", path=path, **edit._asdict())        # for the next koda, should this one be killed
        self.checkpoints = Checkpoints(ws.root)
        self.ears = _Ears(inbox)
        self._aside = {"callbacks": self.callbacks, "tags": [ASIDE]}        # for the judges
        # What only one of several agents may do at a time.
        self._edits, self._first_change = asyncio.Lock(), asyncio.Lock()
        self.crew = Crew(self)
        head = Head(session.transcript, kit.skills, kit.project, kit.memory)
        tools = _agent_tools(session, ws, kit, self.crew, on_phase, command_timeout=settings.koda_command_timeout)
        self.loop = self.new_loop(
            head.current(), session.transcript, tools, on_token, on_phase, self.ears.heard, session.seen, facts=self._running, did=self._did, new_head=head.write)

    def head(self, transcript: Transcript, role: str) -> Head:
        """Of a sub-agent. It has no skills."""
        return Head(transcript, (), self.kit.project, self.kit.memory, role)

    def _decided(self, words: str) -> None:
        """The person has changed a command, and it has run. From the result of the tool alone the agent would not believe that they wanted it."""
        self.ears.decided(words, note_text("of_a_piece", title=TITLE.get()) if AT_WORK.get() else "")
        self.on_phase(f"said:{words}")

    def new_loop(self, system: str, transcript: Transcript, tools: list, on_token, on_phase, inbox, seen: Seen, on_wait=lambda call: None, **more) -> Loop:
        def unseen(files: list[str]) -> None:
            for path in files:
                with suppress(OSError, ToolException):
                    seen.forget(find_file(self.ws, path))

        s = self.settings
        listed = _opted_in(s.mcp_auto_approve_set, [t.name for t in tools])
        read_only = [t.name for t in tools if read_only_hint(t)]
        gate = Gate(self.approver, self.ws.root, listed, self.log, {**(self.kit.about or {}), **Editor(self.ws, seen).about}, self._takes_away,
                    on_wait, lambda why: self.on_phase(f"refused:{why}"), self._decided, read_only)
        output = Output(self.kit.store, s.context_budget_tokens, s.koda_max_tool_output)
        calls = Calls(tools, gate, Limits(s.koda_max_calls), output, self.callbacks, self._snapshot, self._edits)
        context = Context(transcript, system, tools, s.context_budget_tokens, s.koda_max_output_tokens, meter=model_key(self.models.agent), local=s.primary == "local")
        return Loop(
            self.models.agent, system, transcript, context, calls, on_token, on_phase, self.callbacks, inbox, unseen=unseen, retry_s=s.koda_retry_s, **more)

    # --- the state of things ---

    def _running(self) -> str:
        """For a summary: what goes on in the background, and what there is to do."""
        jobs = "\n".join(f"- {j}" for j in self.jobs.all())
        todos = last_list(self.loop.transcript.entries[self.loop.turn.start:]) if self.loop.turn.task else []
        return "\n\n".join(filter(None, [jobs and note_text("jobs_now", jobs=jobs), todos and note_text("list_now", todos=as_list(todos))]))

    def _did(self) -> dict[int, str]:
        """For a summary: what koda has seen each request do, by its entry in the log."""
        before = {t.get("request", t.get("cut_off")): " ".join(filter(None, [undo_mark(t).strip(), t.get("record")])) for t in self.session.turns}
        return before | {self.loop.turn.start: self.log.digest()}

    def asked(self) -> list[str]:
        """The request, and what the user has added during the work."""
        return [self.loop.turn.task, *self.loop.turn.added]

    def _takes_away(self, call: dict) -> list[str]:
        """The files whose uncommitted content from before this request a call would throw away with its own changes."""
        before = self.log.checkpoint
        try:
            return discards(call, self.ws.root, before and (lambda path: self.checkpoints.held(before, path)))
        except Exception:           # a fault of koda's own must not keep a call from running
            return []

    async def _snapshot(self) -> None:
        """The workspace before the first change of the turn: the verifier's evidence and the way back for /undo."""
        async with self._first_change:          # another agent may be at it, and what it changes next would be in the second picture
            if self.log.checkpoint is None:
                self.log.checkpoint = await in_thread(self.checkpoints.take)
                if self.log.checkpoint:
                    self.loop.transcript.add("snapshot", checkpoint=self.log.checkpoint)
                else:
                    self.on_phase("note:no_undo")

    def _results(self, jobs: list) -> str:
        reports = [job_report(self.jobs, j) for j in jobs]
        for _, ended in reports:
            if ended:
                self.log.job_done(*ended)
        return "\n\n".join(self.fitted(text, "run_command") for text, _ in reports)

    def fitted(self, text: str, name: str = "delegate") -> str:
        """A result that reaches the agent in a note, made fit for the conversation as if the tool had returned it."""
        return text_of(self.loop.calls.output.fit(ToolMessage(text, tool_call_id="", name=name)).content)

    # --- checks at a stop ---

    async def _readable(self, stop: Stop) -> str:
        """An answer with words in letters the user does not write. What stands in a file, an output or a call has been seen, and is meant.
        The rules can ask for another language than the user writes in, and the answer before has stood."""
        entries = self.loop.transcript.entries
        words = strange(stop.answer, "\n".join([
            _words_of_the_user(self.loop.transcript), self.kit.project.rules, *map("\n".join, map(self.kit.memory.items, SCOPES)), self._answer_before()]))
        seen = "\n".join(text_of(e.data["content"]) if e.kind == "tool" else str(e.data["calls"]) for e in entries if e.kind in ("tool", "ai")) if words else ""
        words = [w for w in words if w not in seen]
        return note_text("strange_words", words=", ".join(words[:10])) if words else ""

    async def _jobs_open(self, stop: Stop) -> str:
        """An answer that comes while a command of the agent still runs, or before it has read how one has ended: a server can have died right after its start.
        The agent hears of it once. When it answers again, what still runs is meant to."""
        if "job" in self.loop.turn.objections or self.loop.calls.limits.spent:      # a result that nobody can be given any more stays with its job
            self.jobs.give_up()
            return ""
        unread = [j for j in self.jobs.all() if j.wanted or j.command.failed]
        return note_text("job", results=self._results(unread)) if unread else ""

    def _earlier_tools(self) -> str:
        """Only recorded results count."""
        seen = {}
        for _, call, result in answered_calls(self.loop.transcript.entries[:self.loop.turn.start]):
            data, name = result.data, call["name"]
            if data.get("fate") in ("never", "declined", "cut"):
                continue
            args = short(arguments(name, data.get("args", call["args"])))
            status = "returned" if data.get("ok", True) else "failure"
            if name in ("run_command", "run_readonly_command", "job"):
                status = short(text_of(data["content"]).partition("\n")[0])
            seen[f"{name}({args})"] = status
        return "\n".join(f"- {call}: {result}" for call, result in seen.items())

    async def _only_looked(self) -> bool:
        """Whether the snapshot was taken only for tools of servers that may run unasked, such as a search, and no file is different. Such a turn has only
        looked, and it is no step of /undo."""
        log, used, listed = self.log, {name for name, *_ in self.log.calls}, self.loop.calls.gate.mcp_auto
        if not used & listed or used - listed - SAFE_TOOLS - SHELL_TOOLS or log.refused:
            return False
        if any(ran.partition("(")[0] not in listed for ran in log.ran):       # a command that does more than read, or a page that was used at a server
            return False
        with suppress(Exception):           # _verified() says what is wrong
            return not (await asyncio.to_thread(self._evidence, log.checkpoint))[0]
        return False

    async def _grounded(self, stop: Stop) -> str:
        """A read is evidence for an answer, but cannot by itself establish that a requested edit happened. The judge gets only a part of what was read,
        so it does not say whether an answer that comes from reading has seen all it states: it sent back every other right answer about code."""
        log, turn = self.log, self.loop.turn
        if log.uncertain_writes:
            return ""          # a local diff cannot confirm a remote write
        if log.checkpoint is not None and await self._only_looked():
            log.checkpoint = None           # the next call that can change something takes another
        if stop.empty or log.checkpoint is not None or log.refused or log.has_looked and not self.settings.koda_verify:
            return ""
        if log.has_looked:      # the answer stands on the screen, and the person should see why they still wait
            self.on_phase("verify")
        grounds = await lacks_grounds(
            self.models.quick, self._aside, asked=self.asked(), before=self._answer_before(), answer=stop.answer, seen=self._earlier_tools(), current=lambda room: log.evidence(room, include_reads=True),
            earlier=self._earlier, rules=self.kit.project.rules, noted=self.kit.memory.read())
        if grounds is None:     # a busy server, or one that gives no answer in a set form. That says nothing about this answer, and a greeting needs no proof
            if "no_work" in turn.objections:        # but the one before it was found wanting
                turn.verdict, turn.verify_detail = "unverified", fact("verdict_no_judge")
            return ""
        if grounds.blocked:
            turn.verdict, turn.verify_detail = "unverified", fact("verdict_blocked")
        elif grounds.work or grounds.unseen and not log.has_looked:
            if "no_work" not in turn.objections and not self.loop.calls.limits.spent:
                return note_text("no_work")
            turn.verdict = "fail" if grounds.work else "unverified"
            turn.verify_detail = fact("verdict_nothing_done" if grounds.work and log.only_talked else "verdict_unsupported")
        return ""

    async def _verified(self, stop: Stop) -> str:
        """The verdict on a turn that may have changed something. A fail goes back to the agent."""
        turn, log = self.loop.turn, self.log
        if uncertain := log.uncertain_writes:
            turn.verdict, turn.verify_detail = "unverified", uncertain
            return ""
        if log.checkpoint is None and not log.refused:
            return ""
        if log.checkpoint is None and log.only_talked:      # a script that only sees the exit code must not take this for done
            turn.verdict, turn.verify_detail = "unverified", fact("verdict_nothing_done")
            return ""
        if not self.settings.koda_verify:
            if log.edits_all_failed:
                turn.verdict, turn.verify_detail = "unverified", fact("verdict_failed_edits")
            return ""
        self.on_phase("verify")
        try:
            changed, diff = await asyncio.to_thread(self._evidence, log.checkpoint)
        except Exception as e:          # nor must a fault of koda's own cost the answer
            turn.verdict, turn.verify_detail = "unverified", fact("verdict_no_evidence", why=e if isinstance(e, OSError) else type(e).__name__)
            return ""
        by_file = re.split(r"(?m)^(?=diff --git )", diff)
        turn.verdict, turn.verify_detail = await verify(
            self.models.judge, self.settings.context_budget_tokens, self._aside,
            asked=self.asked(), earlier=self._earlier, before=self._answer_before(), named=self._named(changed),
            answer=stop.answer, calls=log.evidence, looked=log.looked, changed=changed, diff=lambda room: fair_share(by_file, room),
            rules=self.kit.project.rules, noted=self.kit.memory.read())
        # A person's no is an answer, so the agent is not sent back to ask again.
        return note_text("objection", detail=turn.verify_detail) if turn.verdict == "fail" and not log.declined else ""

    def _evidence(self, before) -> tuple[list[str], str]:
        """(changed files, diff)"""
        if before is None:          # nothing has run that could change a file
            return [], ""
        after = self.checkpoints.take(like=before)
        if self.jobs.at_rest:
            self.log.after = after
        return self.checkpoints.evidence(before, after, self.log.edits, self.log.ran)

    def _earlier(self, room: int) -> str:
        """The requests before this one, for the judge: "that function" points to them, and the rules laid down there still hold.
        The newest first, as far as `room` characters reach. None has more than a quarter of what is left: one long paste must not push out all others."""
        undone, lines = {t.get("request", t.get("cut_off")): undo_mark(t) for t in self.session.turns}, []
        for number, (entry, words, note) in reversed([*enumerate(self.loop.transcript.requests(self.loop.turn.start), 1)]):
            marks = " (stopped)" * bool(note) + both_ends(undone.get(entry, ""), room // 8)
            line = f"Request {number}{marks}: " + both_ends("\n".join([*words, note]).strip(), room // 4)
            if len(line) > room:
                lines.append(f"(requests before these, left out for length: {number})")
                break
            lines.append(line)
            room -= len(line)
        return "\n".join(reversed(lines))

    def _answer_before(self) -> str:
        """What "yes, that one" replies to."""
        before = reversed(self.loop.transcript.entries[:self.loop.turn.start])
        return next((text_of(e.data["content"]).strip() for e in before if e.kind == "ai" and not e.data["calls"]), "")

    def _named(self, changed: list[str]) -> str:
        """What the agent knows of the files the request names: "fix what is in BUGS.md" asks for what stands there. What the turn has changed is in the diff.
        The agent need not read again what it knows from before, and then the judge gets what the file holds now: the page of an earlier turn can be outdated."""
        asked, told, pages, earlier = "\n".join(self.asked()), "\n".join(changed), {}, {}
        for _, call, e in answered_calls(self.loop.transcript.entries):
            if call["name"] != "read_file" or not e.data.get("ok", True) or not (args := call["args"]):
                continue
            path = str(args.get("path"))
            if (name := Path(path).name) not in asked or name in told:
                continue
            if e.n > self.loop.turn.start:
                pages[str(args)] = f"--- {path}\n{text_of(e.data['content'])}"
                earlier[path] = False
            else:
                earlier.setdefault(path, True)
        for path in (path for path, unread in earlier.items() if unread):
            with suppress(OSError, ToolException, ValueError):
                file = find_file(self.ws, path)
                if self.session.seen.current(file):
                    pages[path] = f"--- {path}\n{redact(printable(decode(file.read_bytes(), self.ws.encodings.get(file, ''))[0]))[0]}"
        return "\n\n".join(pages.values())

    async def run(self, task: str) -> tuple[Turn, Stop]:
        turn = Turn(task)
        transcript = self.loop.transcript
        if previous := transcript.requests(len(transcript.entries)):
            # A question and a request that changed no file still count. Messages added during work belong to that same request.
            transcript.note("request_number", note_text("request_number", number=len(previous) + 1))
        self.log.ran += [short(j.text) for j in self.jobs.all() if j.command.running]         # a build that watches follows what this turn edits
        if over := [j for j in self.jobs.all() if not j.command.running]:
            self.loop.transcript.note("over", note_text("jobs_over", results=self._results(over)))
        if lost := self.crew.untold():
            self.loop.transcript.note("crew", note_text("crew_over", agents=lost))
        checks = [
            Check("empty", answered),
            Check("language", self._readable),
            Check("job", self._jobs_open),
            Check("no_work", self._grounded),
            Check("verify", self._verified),
        ]
        try:
            return turn, await self.loop.run(turn, checks)
        except asyncio.CancelledError:
            await self.jobs.stop_slow()
            raise


# --- a turn ---


def _once(session: Session, on_phase):
    """Tells what is worth telling once in a session."""
    def tell(event: str) -> None:
        if event not in session.told:
            session.told.add(event)
            on_phase(event)
    return tell


async def _models(session: Session, settings: ModelSettings, on_phase) -> tuple[ModelSettings, Models]:
    """(the settings as they fit the server in use, its model)"""
    once = _once(session, on_phase)
    tell = lambda said: once(f"model:{said}")
    # In a thread, because a server that computes takes its time to answer, and stopping has to work meanwhile.
    settings, served, said = await in_thread(match_local_server, settings)
    if said:
        tell(said)
    name, *_ = settings.in_use
    settings = settings.model_copy(update={"context_budget_tokens": window_of(settings, name)})
    agent = build_model(settings, tell, max_retries=0)          # the loop asks again by itself. It waits longer and tells the user
    quick = build_model(settings, tell, quick=True)
    vision = build_vision_model(settings, tell) if served.can_read_images(settings) else None
    return settings, Models(name, agent, quick, build_judge(settings, tell), vision)


async def _agent(session: Session, ws: Workspace, approver, on_token, on_phase, settings, mcps_dir, mcp_tools, callbacks, log, inbox=list, ask=None) -> Agent:
    """The agent of a session as the settings want it."""
    settings, models = await _models(session, settings, on_phase)
    if mcp_tools is None:
        mcp_tools = []
        if mcps_dir:
            try:
                mcp_tools = await load_mcp_tools(mcps_dir, on_log=lambda m: on_phase(f"mcp:{m}"), cwd=ws.root)
            except Exception as e:
                on_phase(f"mcp:{phrase('server.none_loaded', error=type(e).__name__)}")
    project = load_project(ws.root, models.name, settings.project_rules_max_chars)
    kit = _kit(session, ws, log, project=project, vision=models.vision, mcp_tools=mcp_tools, on_phase=on_phase, ask=ask)
    return Agent(session, ws, settings, models, kit, approver, on_token, on_phase, log, inbox, callbacks)


class TaskResult(TypedDict):
    """The in-process result used by the terminal, scripts and benchmark runner."""

    task: str
    final: str
    stopped: bool
    title: str
    verdict: str | None
    verify_detail: str
    taken_back: bool
    empty_final: bool
    empty_reason: str
    retries: int
    tool_calls: int
    trace_url: str | None


async def run_task(task: str, ws: Workspace, approver, on_token, on_phase=None, *, session: Session | None = None, settings=None, mcps_dir=None,
                   mcp_tools: list | None = None, extra_callbacks=(), tool_log: ToolLog | None = None, inbox=list, ask=None, generate_title: bool = True) -> TaskResult:
    """One request in a session. mcp_tools: loaded once per session, so that the tool list, which stands at the front of every prompt, stays the same.
    mcps_dir: folders to load them from when they are not given. tool_log: the caller's own, so that what a cancelled or failed turn did is still known.
    inbox: what the user has sent since the last look. ask: shows the user a question of the agent, see tools/ask.py.
    generate_title: False for a script. The list of sessions then shows the first request, until a turn in a terminal gives the session its title."""
    on_phase = on_phase or (lambda p: None)
    settings = settings or load_model_settings()
    session = session or Session(ws.root)
    log = tool_log if tool_log is not None else ToolLog(ws.root)
    tracer = get_tracer()
    if tracer.lacks_host:
        _once(session, on_phase)("note:no_tracing")
    first_words, stopped = " ".join(task.split())[:15] or "koda", False
    callbacks = [*tracer.callbacks, log, *(extra_callbacks or [])]
    async with connections():
        with private_trace(), session.working(), tracer.turn(session.title or first_words, task, session_id=session.id) as span:
            agent = await _agent(session, ws, approver, on_token, on_phase, settings, mcps_dir, mcp_tools, callbacks, log, inbox, ask)
            title = session.title
            turn, stop = await agent.run(task)
            if generate_title and not title:
                try:
                    asked = [*(t["task"] for t in session.turns if "answer" in t), task]       # a script can have begun the session, and its work is what it is about
                    title = await make_title("\n\n".join(asked), stop.answer, settings, agent.models.quick)
                except asyncio.CancelledError:      # the answer is there, so stopping now only stops the work on its title
                    asyncio.current_task().uncancel()
                    stopped = True
            span.done(stop.answer, name=title or first_words)
    tracer.flush()
    return {
        "task": turn.words,         # with what the user has added meanwhile
        "final": stop.answer,
        "stopped": stopped,
        "title": title,
        "verdict": turn.verdict,
        "verify_detail": turn.verify_detail,
        "taken_back": stop.taken_back,      # the answer is one koda fell back on, and the screen no longer shows it
        "empty_final": stop.empty,
        "empty_reason": stop.empty_reason,
        "retries": turn.objections.count("verify"),         # for benchmarks/
        "tool_calls": len(log.calls),
        "trace_url": tracer.trace_url(),
    }


async def compact(session: Session, ws: Workspace, settings=None, mcp_tools=(), on_phase=None) -> tuple[int, int]:
    """/compact: everything but the newest step becomes a summary now. (tokens before, tokens after)"""
    log, nobody, nothing = ToolLog(ws.root), lambda name, args: False, lambda text: None
    async with connections():
        with private_trace(), session.working():
            agent = await _agent(session, ws, nobody, nothing, on_phase or nothing, settings or load_model_settings(), None, list(mcp_tools), [log], log)
            before = agent.loop.context.size()
            await agent.loop.compact()
            return before, agent.loop.context.size()
