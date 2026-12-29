"""A turn from end to end: the models and the tools the settings ask for, the agent at work, and what the caller gets back."""
from __future__ import annotations

import asyncio
import os
import re
import time
from contextlib import suppress
from dataclasses import asdict
from datetime import datetime
from pathlib import Path
from typing import Any, NamedTuple

from langchain_core.messages import ToolMessage
from langchain_core.tools import ToolException, tool

from ..artifacts import ArtifactStore, Kept, redact
from ..checkpoint import Checkpoints
from ..config import ModelSettings, load_model_settings
from ..diffscan import fair_share
from ..facts import fact
from ..letters import strange
from ..llm import build_judge, build_model, build_vision_model, close_connections, explain, match_local_server, window_of
from ..mcp import load_mcp_tools
from ..memory import SCOPES, Memory
from ..notes import ASIDE, AT_WORK, TITLE, agent_event, this_call
from ..proc import servers_in
from ..project import Project, load_project
from ..prompts import load_prompt, note_text, section
from ..seen import Seen
from ..session import Session
from ..skills import load_skills
from ..textfile import both_ends
from ..threads import in_thread
from ..tools import make_all_tools, make_readonly_tools
from ..tools.artifact import make_artifact_tools
from ..tools.ask import make_ask_tool
from ..tools.memory import make_memory_tool
from ..tools.recall import make_recall_tool
from ..tools.sandbox import find_file
from ..tools.screen import make_screen_tools
from ..tools.shell import job_report
from ..tools.skill import make_skill_tools
from ..tools.todo import as_list, in_words, last_list, make_todo_tool
from ..tools.undo import UndoTool
from ..tools.vision import make_vision_tools
from ..tracing import get_tracer
from ..transcript import Transcript, text_of
from ..words import phrase
from ..workspace import Workspace
from .calls import Calls, Gate, Limits, Output
from .context import Context
from .discards import discards
from .loop import Check, Loop, Stop, Turn
from .title import make_title
from .toollog import ToolLog, arguments, short
from .verify import lacks_grounds, verify

_LAST_WORDS = 1500      # characters of what a sub-agent said before it broke off
_SHOWN = 20_000         # ... of its report, or of these words, that the screen gets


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
    return "\n\n".join(parts)


_PARTS = {"environment": "실행 환경", "memory": "기억", "date": "오늘 날짜", "rules": "프로젝트 규칙", "skills": "쓸 수 있는 스킬"}


class Head:
    """The system prompt of a conversation, written once and sent unchanged, also after a restart: a server that finds another beginning reads all of it again.
    What changes later is told in a note, and the prompt is written anew when the beginning of the conversation is cut."""

    def __init__(self, transcript: Transcript, skills, project: Project, memory: Memory):
        self._transcript, self._skills, self._project, self._memory = transcript, skills, project, memory

    def _facts(self) -> dict[str, str]:
        return {
            "environment": self._project.environment,
            "memory": "\n".join(f"- {text}" for scope in SCOPES for text in self._memory.items(scope)),
            "date": _today(),
            "rules": self._project.rules,
            "skills": _listed(self._skills),
        }

    def write(self) -> str:
        text = system_prompt("koda", self._skills, self._project, self._memory.read())
        self._transcript.add("head", system=text, **self._facts())
        return text

    def current(self) -> str:
        """The prompt for the next request, after a note on what is not as it says any more."""
        last = self._transcript.last("head", "facts")
        if last is None:
            return self.write()
        now = self._facts()
        changed = [f"[{_PARTS[name]}]\n{text or '(없음)'}" for name, text in now.items() if text != last.data.get(name)]
        if changed:
            self._transcript.add("facts", **now)
            self._transcript.note("changed", note_text("changed", parts="\n\n".join(changed)))
        return self._transcript.last("head").data["system"]


# --- what an agent is made of ---


class Models(NamedTuple):
    """One model in the ways a turn asks it."""

    name: str
    agent: Any              # thinks as the settings say
    quick: Any              # does not think: a title
    judge: Any              # thinks a little where an answer in a given form can be had that way
    vision: Any = None      # takes pictures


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


def _kit(session: Session, ws: Workspace, settings: ModelSettings, models: Models, log: ToolLog, mcp_tools=(), on_phase=lambda event: None, ask=None) -> Kit:
    memory, project, skills = Memory(ws.root), load_project(ws.root, models.name, settings.project_rules_max_chars), load_skills(ws.root)
    store, undo = ArtifactStore(ws.root, session.id), UndoTool(session, log)
    ports = lambda: session.jobs.ports() | servers_in(ws.root)
    shared = [
        *mcp_tools,
        *make_vision_tools(ws, models.vision),
        *make_screen_tools(ws, models.vision, ports),
        *make_artifact_tools(store),
    ]
    own = [
        *make_memory_tool(memory, lambda scope, text: on_phase(f"memory:{text}"), lambda: _words_of_the_user(session.transcript)),
        *undo.tools(),
        *make_skill_tools(skills),
        *make_ask_tool(ask),
    ]
    return Kit(memory, project, skills, store, shared, own, {"undo": undo.about, "delete_path": _what_goes(ws)})


def _sub_agent_tools(hand_over) -> list:
    """hand_over(role, task, title): sets another agent to work and returns its report, and the pictures it has made."""
    @tool(description=load_prompt("explore_tool"), response_format="content_and_artifact")
    async def explore(question: str) -> tuple[str, Kept]:
        return await hand_over("explore", question, "")

    @tool(description=load_prompt("delegate_tool"), response_format="content_and_artifact")
    async def delegate(title: str, task: str) -> tuple[str, Kept]:
        return await hand_over("worker", task, title)

    return [explore, delegate]


def _agent_tools(session: Session, ws: Workspace, kit: Kit, hand_over=None, on_phase=lambda event: None) -> list:
    """All tools of the agent of a session, in the order in which they stand in every prompt."""
    listed = make_todo_tool(lambda todos: on_phase(f"todo:{in_words(todos)}"))
    recall = make_recall_tool(session.transcript, lambda: Session.files(ws.root), session.id)
    return [*make_all_tools(ws, session.jobs, session.seen), *kit.shared, *_sub_agent_tools(hand_over), *listed, *recall, *kit.own]


def tools_of(session: Session, ws: Workspace) -> list:
    """The tools of koda's own that the agent of a session has, for whoever wants to know what they take of the window. None of them is called."""
    return _agent_tools(session, ws, _kit(session, ws, ModelSettings(), Models("", None, None, None), ToolLog(ws.root), ask=print))


def _opted_in(listed: frozenset[str], names: list[str]) -> set[str]:
    """The tools of servers that may run unasked. The user can leave out the server where no other one has a tool of that name."""
    short = [name.rpartition("__")[2] for name in names if name.startswith("mcp__")]
    return {name for name in names if name in listed or name.startswith("mcp__") and (own := name.rpartition("__")[2]) in listed and short.count(own) == 1}


class _Ears:
    """What the user says meanwhile. The agent hears it at its next step, a sub-agent whatever the agent had not heard when it was given its piece."""

    def __init__(self, inbox):
        self._inbox, self._said = inbox, []
        self._known = 0         # how much of it the agent has heard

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
            return [note_text("said_meanwhile", text=text) for text in new]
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
        self._ears = _Ears(inbox)
        self._aside = {"callbacks": self.callbacks, "tags": [ASIDE]}        # for the judges
        self._work_wanted = False           # see _grounded
        self._places = asyncio.Semaphore(settings.koda_agents_at_once or (1 if settings.primary == "local" else 4))
        # What only one of several agents may do at a time.
        self._edits, self._first_change = asyncio.Lock(), asyncio.Lock()
        head = Head(session.transcript, kit.skills, kit.project, kit.memory)
        tools = _agent_tools(session, ws, kit, self._hand_over, on_phase)
        self.loop = self._loop(
            head.current(), session.transcript, tools, on_token, on_phase, self._ears.heard, session.seen, facts=self._running, did=self._did, new_head=head.write)

    def _loop(self, system: str, transcript: Transcript, tools: list, on_token, on_phase, inbox, seen: Seen, on_wait=lambda call: None, **more) -> Loop:
        def unseen(files: list[str]) -> None:
            for path in files:
                with suppress(OSError, ToolException):
                    seen.forget(find_file(self.ws, path))

        s = self.settings
        gate = Gate(self.approver, self.ws.root, _opted_in(s.mcp_auto_approve_set, [t.name for t in tools]), self.log, self.kit.about, self._takes_away, on_wait)
        output = Output(self.kit.store, s.context_budget_tokens, s.koda_max_tool_output)
        calls = Calls(tools, gate, Limits(s.koda_max_calls), output, self.callbacks, self._snapshot, self._edits)
        context = Context(transcript, system, tools, s.context_budget_tokens, s.koda_max_output_tokens)
        return Loop(
            self.models.agent, system, transcript, context, calls, on_token, on_phase, self.callbacks, inbox, unseen=unseen, retry_s=s.koda_retry_s, **more)

    async def _hand_over(self, role: str, task: str, title: str) -> tuple[str, Kept]:
        """The report of a sub-agent, which works in a conversation of its own, and what koda itself knows of its work. role: its prompt.
        An explorer only reads, a worker has all tools for files and commands."""
        key, shown, began, own, seen = this_call(), " ".join((title or task).split())[:60], time.monotonic(), Transcript(), Seen()
        pictures: dict[str, None] = {}
        explores = role == "explore"
        changed = lambda: ", ".join(self.log.edited_by(key)) or "없음"

        def tell(event: str) -> None:
            """Its pictures come with its report: several agents at work side by side would mix theirs."""
            kind, _, what = event.partition(":")
            if kind == "tool":
                self.on_phase(event)
            elif kind == "picture":
                pictures.pop(what, None)        # one that comes again is as new as its last time
                pictures[what] = None

        told = lambda state, **more: self.on_phase(agent_event(state, key, shown, **more))
        waits = lambda call: told("asks", what=short(arguments(call["name"], call["args"]))) if call else told("goes_on")
        if self._places.locked():
            told("waits")
        async with self._places:
            told("begins")
            AT_WORK.set(key)        # for this call alone: a tool runs in a context of its own
            TITLE.set(shown)
            hands = make_readonly_tools(self.ws) if explores else make_all_tools(self.ws, self.jobs, seen)
            system = system_prompt(role, project=self.kit.project, memory_text=self.kit.memory.read())
            loop = self._loop(system, own, [*hands, *self.kit.shared, *make_recall_tool(own)], lambda text: None,
                              tell, self._ears.listener(), seen,
                              on_wait=waits, did=lambda: {0: f"수정한 파일: {changed()}"})
            report = broke = why = ""
            limits, ended = loop.calls.limits, "stopped"
            try:
                asked = task if explores else load_prompt("worker_task").format(request="\n".join(self._asked()), title=title, task=task)
                report = (await loop.run(Turn(asked), [Check("empty", _answered)])).answer
                ended = "silent" if not report else "limit" if limits.spent else "circle" if limits.over else "done"
            except Exception as e:
                broke, why, ended = f"{type(e).__name__}: {str(e)[:300]}", explain(e, self.settings).splitlines()[0], "broken"
            finally:
                files, last = self.log.edited_by(key), report or next((text for e in reversed(own.entries) if e.kind == "ai" and (text := text_of(e.data["content"]).strip())), "")
                self.session.transcript.add("agent", role=role, title=shown, ended=ended, calls=limits.used, files=files, tokens=asdict(loop.tokens))
                told({"stopped": "stopped", "broken": "breaks", "silent": "breaks"}.get(ended, "ends"),
                     calls=limits.used, seconds=round(time.monotonic() - began), files=len(files), how=ended,
                     why=redact(why)[0] or phrase("sub_agent.no_report") * (ended == "silent"), words=redact(last[:_SHOWN])[0])
        if not report:
            raise ToolException("\n".join(filter(None, [
                note_text("no_report", why=broke or "답이 비어 있다", calls=limits.used, files=changed()), last and note_text("last_words", text=both_ends(last, _LAST_WORDS))])))
        facts = [section("notes", f"piece_{ended}"), section("notes", "piece_calls", n=limits.used), "" if explores else section("notes", "piece_files", files=changed())]
        return f"{report}\n\n(koda: {' · '.join(filter(None, facts))})", Kept(pictures)

    # --- the state of things ---

    def _running(self) -> str:
        """For a summary: what goes on in the background, and what there is to do."""
        jobs = "\n".join(f"- {j}" for j in self.jobs.all())
        todos = last_list(self.loop.transcript.entries[self.loop.turn.start:]) if self.loop.turn.task else []
        return "\n\n".join(filter(None, [jobs and note_text("jobs_now", jobs=jobs), todos and note_text("list_now", todos=as_list(todos))]))

    def _did(self) -> dict[int, str]:
        """For a summary: what koda has seen each request do, by its entry in the log."""
        undone = "(사용자가 /undo 로 되돌렸다) "
        before = {t.get("request", t.get("cut_off")): undone * bool(t.get("undone")) + (t.get("record") or "") for t in self.session.turns}
        return before | {self.loop.turn.start: self.log.digest()}

    def _asked(self) -> list[str]:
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
        return "\n\n".join(text_of(self.loop.calls.output.fit(ToolMessage(text, tool_call_id="", name="run_command")).content) for text, _ in reports)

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

    async def _grounded(self, stop: Stop) -> str:
        """An answer without any work before it, which is right for a question of general knowledge. A small model invents finished work that way."""
        if stop.empty or not self.log.idle:
            return ""
        before = self.loop.transcript.entries[:self.loop.turn.start]
        seen = dict.fromkeys(f"- {c['name']}({short(arguments(c['name'], c['args']))})" for e in before if e.kind == "ai" for c in e.data["calls"])
        grounds = await lacks_grounds(
            self.models.quick, self._aside, asked=self._asked(), before=self._answer_before(), answer=stop.answer, seen="\n".join(seen))
        self._work_wanted = grounds.work
        return note_text("no_work") if grounds.work or grounds.unseen else ""

    async def _verified(self, stop: Stop) -> str:
        """The verdict on a turn that may have changed something. A fail goes back to the agent."""
        turn, log = self.loop.turn, self.log
        if log.checkpoint is None and not (log.refused or self._work_wanted):
            return ""
        if log.checkpoint is None and log.only_talked:      # a script that only sees the exit code must not take this for done
            turn.verdict, turn.verify_detail = "fail" if log.idle else "unverified", fact("verdict_nothing_done")
            return ""
        if not self.settings.koda_verify:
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
            asked=self._asked(), earlier=self._earlier, before=self._answer_before(), named=self._named(changed),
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
        undone, lines = {t.get("request", t.get("cut_off")) for t in self.session.turns if t.get("undone")}, []
        for number, (entry, words, note) in reversed([*enumerate(self.loop.transcript.requests(self.loop.turn.start), 1)]):
            marks = " (중단됨)" * bool(note) + " (되돌림)" * (entry in undone)
            line = f"{number}번째{marks}: " + both_ends("\n".join([*words, note]).strip(), room // 4)
            if len(line) > room:
                lines.append(f"(그 앞의 요청 {number}개는 길이 때문에 뺐다)")
                break
            lines.append(line)
            room -= len(line)
        return "\n".join(reversed(lines))

    def _answer_before(self) -> str:
        """What "yes, that one" replies to."""
        before = reversed(self.loop.transcript.entries[:self.loop.turn.start])
        return next((text_of(e.data["content"]).strip() for e in before if e.kind == "ai" and not e.data["calls"]), "")

    def _named(self, changed: list[str]) -> str:
        """What the agent has read of the files the request names: "fix what is in BUGS.md" asks for what stands there.
        What the turn has changed is in the diff."""
        asked, told, open_calls, pages = "\n".join(self._asked()), "\n".join(changed), {}, {}
        for e in self.loop.transcript.entries:
            if e.kind == "ai":
                open_calls = {c["id"]: c["args"] for c in e.data["calls"] if c["name"] == "read_file"}
            elif e.kind == "tool" and e.data["ok"] and (args := open_calls.get(e.data["call"])):
                name = Path(str(args.get("path"))).name
                if name in asked and name not in told:
                    pages[str(args)] = f"--- {args['path']}\n{text_of(e.data['content'])}"
        return "\n\n".join(pages.values())

    async def run(self, task: str) -> tuple[Turn, Stop]:
        turn = Turn(task)
        self.log.ran += [short(j.text) for j in self.jobs.all() if j.command.running]         # a build that watches follows what this turn edits
        if over := [j for j in self.jobs.all() if not j.command.running]:
            self.loop.transcript.note("over", note_text("jobs_over", results=self._results(over)))
        checks = [
            Check("empty", _answered),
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


async def _answered(stop: Stop) -> str:
    return note_text("empty") if stop.empty else ""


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
    settings, _, said = await in_thread(match_local_server, settings)
    if said:
        tell(said)
    name, *_ = settings.in_use
    settings = settings.model_copy(update={"context_budget_tokens": window_of(settings, name)})
    agent = build_model(settings, tell, max_retries=0)          # the loop asks again by itself. It waits longer and tells the user
    quick = build_model(settings, tell, quick=True)
    return settings, Models(name, agent, quick, build_judge(settings, tell), build_vision_model(settings, tell))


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
    kit = _kit(session, ws, settings, models, log, mcp_tools, on_phase, ask)
    return Agent(session, ws, settings, models, kit, approver, on_token, on_phase, log, inbox, callbacks)


async def run_task(task: str, ws: Workspace, approver, on_token, on_phase=None, *, session: Session | None = None, settings=None, mcps_dir=None,
                   mcp_tools: list | None = None, extra_callbacks=(), tool_log: ToolLog | None = None, inbox=list, ask=None) -> dict:
    """One request in a session. mcp_tools: loaded once per session, so that the tool list, which stands at the front of every prompt, stays the same.
    mcps_dir: folders to load them from when they are not given. tool_log: the caller's own, so that what a cancelled or failed turn did is still known.
    inbox: what the user has sent since the last look. ask: shows the user a question of the agent, see tools/ask.py."""
    on_phase = on_phase or (lambda p: None)
    settings = settings or load_model_settings()
    session = session or Session(ws.root)
    log = tool_log if tool_log is not None else ToolLog(ws.root)
    tracer = get_tracer()
    if tracer.lacks_host:
        _once(session, on_phase)("note:no_tracing")
    first_words, stopped = " ".join(task.split())[:15] or "koda", False
    callbacks = [*tracer.callbacks, log, *(extra_callbacks or [])]
    try:
        with session.working(), tracer.turn(session.title or first_words, task, session_id=session.id) as span:
            agent = await _agent(session, ws, approver, on_token, on_phase, settings, mcps_dir, mcp_tools, callbacks, log, inbox, ask)
            title = session.title
            turn, stop = await agent.run(task)
            try:
                title = title or await make_title(task, stop.answer, settings, agent.models.quick)
            except asyncio.CancelledError:      # the answer is there, so stopping now only stops the work on its title
                asyncio.current_task().uncancel()
                stopped = True
            span.done(stop.answer, name=title or first_words)
    finally:
        await close_connections()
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
    try:
        with session.working():
            agent = await _agent(session, ws, nobody, nothing, on_phase or nothing, settings or load_model_settings(), None, list(mcp_tools), [log], log)
            before = agent.loop.context.size()
            await agent.loop.compact()
            return before, agent.loop.context.size()
    finally:
        await close_connections()
