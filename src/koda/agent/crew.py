"""Sets sub-agents to work. Each works in a conversation of its own and returns a report, and koda adds what it knows of the work itself. The conversation is
kept, and follow_up goes on with it."""
from __future__ import annotations

import asyncio
import time
from collections.abc import Callable
from dataclasses import asdict
from pathlib import Path

from langchain_core.tools import ToolException, tool

from ..artifacts import Kept, redact
from ..files import content_id
from ..llm import explain
from ..notes import AT_WORK, CALL, SUB_AGENTS, TITLE, agent_event, this_call
from ..prompts import load_prompt, note_text, section
from ..subagents import SubAgent
from ..textfile import both_ends
from ..tools import make_all_tools, make_readonly_tools
from ..tools.recall import make_recall_tool
from ..transcript import text_of
from ..words import phrase
from .loop import Check, Stop, Turn
from .toollog import arguments, short

_TITLE = 60         # characters of a title
_LAST_WORDS = 1500  # ... of what one said before it broke off
_SHOWN = 20_000     # ... and of its report, or of these words, that the screen gets
_NAMED = 12         # sub-agents a summary names, and files that have changed
_FOR_THE_SCREEN = {"stopped": "stopped", "broken": "breaks", "silent": "breaks"}       # every other end is one with a report


def _state(ended: str) -> str:
    return section("notes", f"piece_{ended}")


async def answered(stop: Stop) -> str:
    return note_text("empty") if stop.empty else ""


def make_crew_tools(crew) -> list:
    """crew: None for somebody who only wants to see the tools."""
    @tool(description=load_prompt("explore_tool"), response_format="content_and_artifact")
    async def explore(question: str) -> tuple[str, Kept]:
        return await crew.hand_over("explore", question)

    @tool(description=load_prompt("delegate_tool"), response_format="content_and_artifact")
    async def delegate(title: str, task: str) -> tuple[str, Kept]:
        return await crew.hand_over("worker", task, title)

    @tool(description=load_prompt("follow_up_tool"), response_format="content_and_artifact")
    async def follow_up(agent: str, message: str) -> tuple[str, Kept]:
        return await crew.follow_up(agent.strip(), message)

    return [explore, delegate, follow_up]


class Crew:
    def __init__(self, agent):
        """agent: the Agent the user talks to. Its log, its approver, its snapshot and its lock for edits hold for all."""
        self._agent, self._stored = agent, agent.session.sub_agents
        self._places = asyncio.Semaphore(agent.settings.koda_agents_at_once or (1 if agent.settings.primary == "local" else 4))
        self._at_work: set[str] = set()

    # --- what the agent calls ---

    async def hand_over(self, role: str, task: str, title: str = "") -> tuple[str, Kept]:
        """role: its prompt. An explorer only reads, a worker has all tools for files and commands."""
        title = " ".join((title or task).split())[:_TITLE]
        words = task if role == "explore" else load_prompt("worker_task").format(request="\n".join(self._agent.asked()), title=title, task=task)
        return await self._work(lambda: self._stored.new(role, title), title, words)

    async def follow_up(self, id: str, message: str) -> tuple[str, Kept]:
        if id not in self._stored.ids:
            raise self._refused(id, "no_such", note_text("no_such_agent", agent=id, agents=self.listed() or "없음"))
        if id in self._at_work:
            raise self._refused(id, "busy", note_text("agent_at_work", agent=id))
        self._at_work.add(id)
        try:
            sub = await asyncio.to_thread(self._stored.load, id)
            words = message if sub.role == "explore" else load_prompt("follow_up_task").format(request="\n".join(self._agent.asked()), message=message)
            return await self._work(lambda: self._catch_up(sub), sub.title, words)
        except (OSError, ValueError) as e:
            raise self._refused(id, "unreadable", note_text("agent_unreadable", agent=id, error=e)) from e
        finally:
            self._at_work.discard(id)

    def _refused(self, id: str, why: str, told: str) -> ToolException:
        """why: for the person. told: for the agent."""
        self._agent.on_phase(agent_event("breaks", this_call(), id, calls=0, seconds=0, files=0, how="refused", why=phrase(f"sub_agent.{why}"), words=""))
        return ToolException(told)

    def _catch_up(self, sub: SubAgent) -> SubAgent:
        """Tells it what has happened since its last piece of work."""
        sub.log.mend()
        entries = self._agent.session.transcript.entries
        since = next((e.n for e in reversed(entries) if e.kind == "agent" and e.data["id"] == sub.id), 0)
        for e in entries[since:]:
            if e.kind == "note" and e.data["note"] == "undone":
                sub.log.note("undone", e.data["text"])
        if changed := [path for path, content in sub.knows.items() if content_id(Path(path)) != content]:
            names = [str(Path(path).relative_to(root)) if Path(path).is_relative_to(root := self._agent.ws.root) else path for path in changed]
            sub.log.note("files_changed", note_text("files_changed", files=", ".join(names[:_NAMED]), n=len(names)))
        return sub

    # --- one piece of work ---

    async def _work(self, take: Callable[[], SubAgent], title: str, words: str) -> tuple[str, Kept]:
        """The report on one piece of work, and the pictures it has made. take: gives the one who does it, once there is a place for it."""
        agent, key, began = self._agent, this_call(), time.monotonic()
        pictures: dict[str, None] = {}
        told = lambda state, **more: agent.on_phase(agent_event(state, key, title, **more))
        waits = lambda call: told("asks", what=short(arguments(call["name"], call["args"]))) if call else told("goes_on")

        def tell(event: str) -> None:
            """Its pictures come with its report: several agents at work side by side would mix theirs."""
            kind, _, what = event.partition(":")
            if kind == "tool":
                agent.on_phase(event)
            elif kind == "picture":
                pictures.pop(what, None)        # one that comes again is as new as its last time
                pictures[what] = None

        if self._places.locked():
            told("waits")
        async with self._places:
            sub = take()
            told("begins")
            AT_WORK.set(key)        # for this call alone: a tool runs in a context of its own
            TITLE.set(title)
            agent.session.transcript.add("agent", id=sub.id, role=sub.role, title=title, call=CALL.get())
            hands = make_readonly_tools(agent.ws, sub.seen) if sub.role == "explore" else make_all_tools(agent.ws, agent.jobs, sub.seen)
            changed = lambda: agent.log.edited_by(key)
            did = lambda: {at: section("notes", "piece_files", files=files or "없음") for at, files in (sub.did() | {loop.turn.start: ", ".join(changed())}).items()}
            loop = agent.new_loop(agent.head(sub.log, sub.role).current(), sub.log, [*hands, *agent.kit.shared, *make_recall_tool(sub.log)], lambda text: None,
                                  tell, agent.ears.listener(), sub.seen, on_wait=waits, did=did)
            report = broke = why = ""
            limits, ended = loop.calls.limits, "stopped"
            try:
                report = (await loop.run(Turn(words), [Check("empty", answered)])).answer
                ended = "silent" if not report else "limit" if limits.spent else "circle" if limits.over else "done"
            except Exception as e:
                broke, why, ended = f"{type(e).__name__}: {str(e)[:300]}", redact(explain(e, agent.settings).splitlines()[0])[0], "broken"
            finally:
                files, last = changed(), report or next((text for e in reversed(sub.log.entries[loop.turn.start:]) if e.kind == "ai" and (text := text_of(e.data["content"]).strip())), "")
                sub.closes(ended, loop.turn.start, files)
                sub.log.end() if report else sub.log.note("stopped", note_text("piece_cut"))
                agent.session.transcript.add("agent", id=sub.id, ended=ended, calls=limits.used, files=files, tokens=asdict(loop.tokens))
                told(_FOR_THE_SCREEN.get(ended, "ends"), calls=limits.used, seconds=round(time.monotonic() - began), files=len(files), how=ended,
                     why=why or phrase("sub_agent.no_report") * (ended == "silent"), words=redact(last[:_SHOWN])[0])
        named = ", ".join(files) or "없음"
        if not report:
            raise ToolException("\n".join(filter(None, [
                note_text("no_report", agent=sub.id, why=broke or "답이 비어 있다", calls=limits.used, files=named), last and note_text("last_words", text=both_ends(last, _LAST_WORDS))])))
        facts = [sub.id, _state(ended), section("notes", "piece_calls", n=limits.used), "" if sub.role == "explore" else section("notes", "piece_files", files=named)]
        return f"{report}\n\n(koda: {' · '.join(filter(None, facts))})", Kept(pictures)

    # --- what the agent has to know of them ---

    def _pieces(self) -> dict[str, dict]:
        """What the log of the session knows of each sub-agent, the one that has worked last at the end."""
        known: dict[str, dict] = {}
        for e in self._agent.session.transcript.entries:
            if e.kind == "agent":
                before = known.pop(e.data["id"], {})
                known[e.data["id"]] = {**before, "ended": "killed", **e.data} if "call" in e.data else {**before, **e.data}
        return known

    def listed(self) -> str:
        """The newest that can be given more to do, for a summary and for an id that nobody has."""
        there = set(self._stored.ids)
        lines = [f"- {id} · {piece['title']} · {_state(piece['ended'])}" for id, piece in self._pieces().items() if id in there]
        return "\n".join(lines[-_NAMED:])

    def untold(self) -> str:
        """What became of those whose report has not reached the agent, because the turn was stopped or koda was gone."""
        open_calls: dict[str, str] = {}         # call -> id
        lost: dict[str, None] = {}
        for e in self._agent.session.transcript.entries:
            if e.kind == "agent" and "call" in e.data:
                open_calls[e.data["call"]] = e.data["id"]
            elif e.kind == "tool" and e.data["name"] in SUB_AGENTS and (id := open_calls.pop(e.data["call"], "")) and e.data.get("fate") == "cut":
                lost[id] = None
            elif e.kind == "note" and e.data["note"] == "crew":
                lost.clear()
        pieces, out = self._pieces(), []
        for id in lost:
            piece, report = pieces[id], ""
            if piece["ended"] not in ("killed", *_FOR_THE_SCREEN):
                try:
                    report = self._stored.load(id).report
                except (OSError, ValueError):
                    continue
            line = f"- {id} · {piece['title']} · {_state(piece['ended'])}"
            out.append(f"{line}\n{self._agent.fitted(report)}" if report else line)
        return "\n".join(out)
