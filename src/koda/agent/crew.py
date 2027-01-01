"""Sets sub-agents to work. Each works in a conversation of its own and returns a report, and koda adds what it knows of the work itself."""
from __future__ import annotations

import asyncio
import time
from contextlib import suppress
from dataclasses import asdict

from langchain_core.tools import ToolException, tool

from ..artifacts import Kept
from ..credentials import redact
from ..llm import explain
from ..notes import AT_WORK, CALL, SUB_AGENTS, TITLE, agent_event, this_call
from ..prompts import load_prompt, note_text, section
from ..seen import Seen
from ..textfile import both_ends
from ..tools import make_all_tools, make_readonly_tools
from ..tools.recall import make_recall_tool
from ..transcript import breaks_reply, text_of
from ..words import phrase
from .loop import Check, Stop, Turn
from .toollog import arguments, short

_TITLE = 60         # characters of a title
_LAST_WORDS = 1500  # ... of what one said before it broke off
_SHOWN = 20_000     # ... and of its report, or of these words, that the screen gets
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

    return [explore, delegate]


class Crew:
    def __init__(self, agent):
        """agent: the Agent the user talks to. Its log, its approver, its snapshot and its lock for edits hold for all."""
        self._agent, self._stored = agent, agent.session.sub_agents
        self._places = asyncio.Semaphore(agent.settings.koda_agents_at_once or (1 if agent.settings.primary == "local" else 4))

    async def hand_over(self, role: str, task: str, title: str = "") -> tuple[str, Kept]:
        """The report on a piece of work, and the pictures it has made. role: its prompt. An explorer only reads, a worker has all tools for files and commands."""
        title = " ".join(redact(title or task)[0].split())[:_TITLE]
        agent, key = self._agent, this_call()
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
            id, log = self._stored.new(role, title)
            began = time.monotonic()
            told("begins")
            AT_WORK.set(key)        # for this call alone: a tool runs in a context of its own
            TITLE.set(title)
            agent.session.transcript.add("agent", id=id, role=role, title=title, call=CALL.get())
            seen, explores = Seen(), role == "explore"
            timeout = agent.settings.koda_command_timeout
            hands = make_readonly_tools(agent.ws, command_timeout=timeout) if explores else make_all_tools(agent.ws, agent.jobs, seen, command_timeout=timeout)
            changed = lambda: agent.log.edited_by(key)
            did = lambda: {loop.turn.start: section("notes", "piece_files", files=", ".join(changed()) or "none")}
            loop = agent.new_loop(agent.head(log, role).current(), log, [*hands, *agent.kit.shared, *make_recall_tool(log)], lambda text: None,
                                  tell, agent.ears.listener(), seen, on_wait=waits, did=did)
            words = task if explores else load_prompt("worker_task").format(request="\n".join(agent.asked()), title=title, task=task)
            report = broke = why = ""
            limits, ended = loop.calls.limits, "stopped"
            try:
                stop = await loop.run(Turn(words), [Check("empty", answered)])
                report = stop.answer
                ended = "silent" if not report else "cut" if stop.finish in ("length", "content_filter") else "limit" if limits.spent else "circle" if limits.over else "done"
            except Exception as e:
                broke, why, ended = f"{type(e).__name__}: {str(e)[:300]}", redact(explain(e, agent.settings))[0], "broken"
            finally:
                files, last = changed(), report or next((text for e in reversed(log.entries[loop.turn.start:]) if e.kind == "ai" and (text := text_of(e.data["content"]).strip())), "")
                with suppress(OSError):         # a full disk must not cost a report that is there
                    log.end()
                with suppress(OSError):
                    agent.session.transcript.add("agent", id=id, ended=ended, calls=limits.used, files=files, tokens=asdict(loop.tokens))
                told(_FOR_THE_SCREEN.get(ended, "ends"), calls=limits.used, seconds=round(time.monotonic() - began), files=files, how=ended,
                     why=why or phrase("sub_agent.no_report") * (ended == "silent"), words=redact(last[:_SHOWN])[0])
        named = ", ".join(files) or "none"
        if not report:
            raise ToolException("\n".join(filter(None, [
                note_text("no_report", why=broke or "the answer is empty", calls=limits.used, files=named), last and note_text("last_words", text=both_ends(last, _LAST_WORDS))])))
        facts = [section("notes", "piece"), _state(ended), section("notes", "piece_calls", n=limits.used), "" if explores else section("notes", "piece_files", files=named)]
        return f"{report}\n\n(koda: {' · '.join(filter(None, facts))})", Kept(pictures)

    # --- what the agent has not heard of ---

    def untold(self) -> str:
        """What became of those whose report has not reached the agent, because the turn was stopped or koda was gone."""
        pieces: dict[str, dict] = {}            # what the log of the session says of each
        open_calls: dict[str, str] = {}         # call -> id
        lost: list[str] = []
        log = self._agent.session.transcript
        for e in log.entries:
            if breaks_reply(e) and e.kind != "gone":          # a lost result can be followed by a synthetic cut for the same agent
                open_calls.clear()
            elif e.kind == "agent" and "call" in e.data:          # it begins, and an id can come again once the files of an old session are gone
                pieces[e.data["id"]], open_calls[e.data["call"]] = {"ended": "killed", **e.data}, e.data["id"]
            elif e.kind == "agent":
                pieces[e.data["id"]] = {**pieces.get(e.data["id"], {}), **e.data}
            elif e.kind == "tool" and e.data["name"] in SUB_AGENTS:
                id = open_calls.pop(e.data["call"], "")
                if e.data.get("fate") == "cut":
                    if not id:          # it was still waiting for its turn
                        args, id = log.call_of(e).get("args") or {}, f"waiting {e.n}"
                        pieces[id] = {"id": id, "ended": "waiting", "title": " ".join(str(args.get("title") or args.get(SUB_AGENTS[e.data["name"]]) or "").split())[:_TITLE]}
                    lost.append(id)
            elif e.kind == "note" and e.data["note"] == "crew":
                lost.clear()
        out = []
        for piece in map(pieces.get, lost):
            report = self._stored.report(piece["id"]) if piece["ended"] not in ("killed", "waiting", *_FOR_THE_SCREEN) else ""
            out += [f"- {piece['title']} · {_state(piece['ended'])}", *([self._agent.fitted(report)] if report else [])]
        return "\n".join(out)
