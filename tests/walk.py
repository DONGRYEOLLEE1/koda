"""Not a test itself: test_words.py runs it in a process of its own, because the language of a koda is fixed when it starts. `walk.py en|ko` goes through what koda shows on a
screen in that language and prints everything that stands there. No command in here does anything but make an empty file in a temporary folder, look at that folder, or fail."""
from __future__ import annotations

import asyncio
import contextlib
import io
import os
import sys
import tempfile
from pathlib import Path

os.environ["KODA_LANG"] = LANGUAGE = sys.argv[1]
HOME = Path(tempfile.mkdtemp()).resolve()
os.environ["HOME"] = str(HOME)

from harness import Run, calls, says
from test_tui import _make_app, _static_text, _submit, _wait

import koda.cli as C
import koda.tui.app as A
import koda.tui.question as Q
from koda.credentials import MASK
from koda.tui.model import ApprovalRequest, UserQuestion
from koda.words import phrase

SEEN: list[tuple[str, str]] = []


def screen(app, where: str) -> None:
    drawn = "\n".join("".join(s.text for s in strip).rstrip() for strip in app.screen._compositor.render_strips())
    beside = [str(t) for w in app.screen.walk_children() for t in (w.border_title, w.border_subtitle, w.tooltip, getattr(w, "placeholder", "")) if t]
    SEEN.append((where, "\n".join([drawn, *beside, *(_static_text(toast) for toast in app.screen.query("Toast")), *(b.binding.description for b in app.screen.active_bindings.values())])))


def agent(*steps, **more):
    """The agent of koda with a scripted model, for the app and for the command line."""
    async def play(task, ws, approver, on_token, on_phase, **kw):
        run = Run(ws.root, steps, approver, task=task, log=kw["tool_log"], session=kw["session"], callbacks=kw.get("extra_callbacks", ()), on_token=on_token, on_phase=on_phase, **more)
        turn, stop = await run.agent.run(task)
        return {"final": stop.answer, "verdict": turn.verdict, "verify_detail": turn.verify_detail, "empty_final": not stop.answer, "empty_reason": stop.empty_reason,
                "tool_calls": 1, "task": task, "trace_url": "", "route": "", "retries": 0, "empty_retries": 0}
    return play


def shell(command: str, description: str = "") -> tuple[str, dict]:
    return "run_command", {"command": command, "description": description}


async def windows(ws: Path) -> None:
    app = _make_app(ws, None)
    async with app.run_test(size=(130, 44), notifications=True) as pilot:
        screen(app, "the first screen")
        for command in ("/help", "/status", "/context", "/mcp", "/model", "/memory", "/lang", "/lang xx", "/theme", "/theme x", "/rename", "/rename A name", "/undo", "/undo x", "/resume", "/resume none", "/compact", "/nothing",
                        "/remember we use pnpm", "/memory", "/thinking", "/lang ko", "/lang en", "/model effort=low", "/clear"):
            await _submit(pilot, command)
            await pilot.pause(0.05)
            screen(app, command)
            if command == "/mcp":
                await pilot.press("a")
                await pilot.pause()
                screen(app, "adding a server")
            while len(app.screen_stack) > 1:
                await pilot.press("escape")
                await pilot.pause()
        for request in (ApprovalRequest("run_command", {"command": "git push"}, print, app.runner.approver.grants.offers("run_command", {"command": "pytest -q"}), phrase("gate.git_push"), "Fix the page"),
                        ApprovalRequest("write_file", {"path": "a.py", "content": "x\n" * 60}, print), UserQuestion("Which one?", [("This", "", ""), ("That", "", "")], print)):
            app._give_way(app._active)
            app._ask(app._active, lambda then: (Q.enquiry if isinstance(request, UserQuestion) else Q.approval)(request, then), lambda answer: None)       # drawn, and never run
            await pilot.pause(0.1)
            screen(app, "a card")
            await pilot.press("x")
            await pilot.pause()
            screen(app, "a card with something written below it")
            app.query_one("#prompt").clear()


async def work(ws: Path) -> None:
    (ws / "a.py").write_text("x = 1\n")
    edit = ("edit_file", {"path": "a.py", "old": "x = 1", "new": "x = 2"})
    parts = calls(("delegate", {"title": "Fix the server", "task": "part one"}), ("delegate", {"title": "Fix the page", "task": "part two"}), ("explore", {"question": "Where is it?"}))
    kinds = calls(("read_file", {"path": "a.py"}), ("list_files", {"path": "."}), ("list_files", {"path": "gone"}), ("search_text", {"query": "x"}), ("read_file", {"path": "gone.py"}),
                  shell("ls", "List them"), shell("cat gone.py"), ("write_file", {"path": "b.py", "content": "y\n"}), ("remember", {"text": "pnpm"}), ("job", {}))

    def model(messages):
        first = messages[1].text
        if "part one" in first:
            return calls(shell("touch one")) if messages[-1].type != "tool" else says("Fixed.")
        if "part two" in first:
            raise ValueError("400 no")
        if first == "Where is it?":
            return says("There.")
        return [kinds, calls(edit, shell("sleep 0.1; exit 3", "Run the tests")), parts, calls(shell("touch two")), says("All done.")][sum(m.type == "ai" for m in messages)]

    app = _make_app(ws, agent(model, verdicts=["fail", "unverified"], koda_agents_at_once=2))
    async with app.run_test(size=(130, 60), notifications=True) as pilot:
        await _submit(pilot, "Please fix it")
        while await _wait(pilot, lambda: app._active.question is not None or app.query(".turn-footer"), 20) and (card := app._active.question):
            await pilot.pause(0.05)
            screen(app, "a card of the agent")
            if "touch two" in _static_text(app.query_one(".question-body")):
                await pilot.press("e", "enter")
                await pilot.pause(0.05)
                card.field.text = f"echo {MASK}"            # koda does not run what still has a masked part in it
                screen(app, "a command that is changed")
            await pilot.press("enter")
            await _wait(pilot, lambda: app._active.question is not card, 5)
            await pilot.pause(0.05)
            screen(app, "at work")
        await pilot.pause(0.1)
        screen(app, "the answer")
        app.query_one("CrewGroup").turn()
        for row in app.query("AgentRow"):
            row.turn()
        await pilot.pause(0.1)
        screen(app, "opened sub-agents")
        await _submit(pilot, "/undo")
        while await _wait(pilot, lambda: app._active.question is not None, 2):
            card = app._active.question
            await pilot.pause(0.05)
            screen(app, "what an undo would do")
            await pilot.press("1", "enter")
            await _wait(pilot, lambda: app._active.question is not card)
        await _wait(pilot, lambda: not app._active.busy)
        await pilot.pause(0.1)
        screen(app, "after the undo")
    again = _make_app(ws, None, session=type(app._active.session).load(ws, app._active.session.id))
    async with again.run_test(size=(130, 60)) as pilot:
        await pilot.pause(0.1)
        screen(again, "the session, opened again")


async def narrow(ws: Path) -> None:
    """What has to be read there: every state and every key."""
    from koda.notes import agent_event
    from koda.tui.model import ToolStart
    for width in (60, 80, 120):
        app = _make_app(ws, None)
        app._mcp_dirs, app._model_name = [ws], "claude-sonnet-5-6"
        async with app.run_test(size=(width, 40)) as pilot:
            run = app._active
            run.session.branch = "feature/a-long-name-of-a-branch"
            app._begin(run)
            for n, state in enumerate(("begins", "asks", "waits", "breaks", "ends")):
                app.post_message(ToolStart(f"k{n}", "delegate", f"Fix part {n}", starts=f"k{n}"))
                run.runner.post(A.PhaseEvent(agent_event(state, f"k{n}", f"Fix part {n}", what="npm install", why="The server broke off", files=["a.py", "b.py"], seconds=70, how="done", words="", calls=3)))
            run.queue.extend(["one", "two"])
            await _wait(pilot, lambda: len(app.query("AgentRow")) == 5 and app.query("AgentRow").last().ended)
            app._refresh_statusline()
            app._tick_activity()
            await pilot.pause(0.05)
            screen(app, f"{width} columns")
            needs = {"#activity": ["Working · ", "2 requests waiting"], "#statusline": ["claude-sonnet-5-6 · asks first", "context", "%"], ".crew-line": ["5 sub-agents", "1 needs approval", "1 failed"]}
            for name, words in needs.items():
                widget = app.query_one(name)
                drawn = "".join(s.text for s in widget.render_line(0)).rstrip()
                assert all(word in drawn for word in words), (width, name, drawn)
            rows = ["".join(s.text for s in row._head.render_line(0)) for row in app.query("AgentRow")]
            assert all(word in line for word, line in zip(("thinking", "needs your approval", "waiting for its turn", "The server broke", "2 files changed"), rows)), (width, rows)
            app._ask(run, lambda then: Q.approval(ApprovalRequest("run_command", {"command": "npm install"}, print, run.runner.approver.grants.offers("run_command", {"command": "npm install"})), then), print)
            await pilot.pause(0.1)
            screen(app, f"{width} columns, a card")
            card = run.question
            assert not card.max_scroll_y and all(w.region.right <= width and w.region.width >= len(_static_text(w)) for w in card.query(".choice-title")), width
            keys = card.query_one(".question-keys")
            assert keys.region.height * keys.region.width >= len(_static_text(keys)) and "Esc: Refuse" in _static_text(keys)
            run.busy = False


async def lost(ws: Path) -> None:
    async def gone(task, ws, approver, on_token, on_phase, **kw):
        for event in ("wait:server", "lost:unreached", "lost:cut", "lost:503", "sent_back:empty", "sent_back:language", "lost:endless", "note:no_undo", "note:summary", "wait:memo", "verify", "edit"):
            on_phase(event)
            await asyncio.sleep(0.03)
        raise ConnectionError("no route")
    app = _make_app(ws, gone)
    async with app.run_test(size=(130, 44), notifications=True) as pilot:
        await _submit(pilot, "Hello")
        while app._active.busy or not app.query(".turn-footer"):
            await pilot.pause(0.02)
            screen(app, "the server is away")
        await pilot.pause(0.05)
        screen(app, "a turn that failed")
        app.runner._run_task = lambda *a, **kw: asyncio.sleep(30)
        await _submit(pilot, "Again")
        await _wait(pilot, lambda: app._active.busy)
        await pilot.press("ctrl+c")
        await _wait(pilot, lambda: not app._active.busy)
        await pilot.pause(0.05)
        screen(app, "a turn that was stopped")


def command_line(ws: Path) -> None:
    def ran(where: str, argv: list[str], stdin: str = "") -> None:
        out, sys.stdin = io.StringIO(), io.StringIO(stdin)
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out), contextlib.suppress(SystemExit):
            C.main(argv)
        SEEN.append((where, out.getvalue()))
    os.chdir(ws)
    for part in ([], ["run"], ["chat"], ["tui"], ["trust"], ["mcp"], *(["mcp", verb] for verb in ("add", "list", "remove", "enable", "disable"))):
        ran(" ".join(["koda", *part, "--help"]), [*part, "--help"])
    ran("koda without a key", ["run", "Hello"])
    (HOME / ".koda").mkdir(exist_ok=True)
    (HOME / ".koda/.env").write_text("OPENAI_BASE_URL=ftp://x\nMODEL=m\n")
    ran("a wrong setting", ["run", "Hello"])
    (HOME / ".koda/.env").write_text("OPENAI_API_KEY=k\nMODEL=gpt-6-luna\n")
    (ws / "mcps").mkdir()
    (ws / "mcps/a.json").write_text('{"mcpServers": {"x": {"url": "http://localhost:1"}, "y": {"command": "none"}}}')
    (ws / ".env").write_text("OPENAI_BASE_URL=http://localhost:1\nKODA_LANG=ko\n")
    ran("koda trust", ["trust"], "n\n")
    ran("koda mcp list", ["mcp", "list"])
    ran("koda mcp add", ["mcp", "add", "z", "--no-probe", "--", "none"])
    ran("koda mcp remove", ["mcp", "remove", "nobody"])
    C.run_task, was = agent(calls(("read_file", {"path": "a.py"}), shell("touch three", "Make a file")), says("Done."), verdicts=["unverified"]), C.run_task
    try:
        ran("koda run", ["run", "--no-mcp", "Please"], "y\n")
        ran("koda chat", ["chat", "--no-mcp"], "Please\n/help\n/undo\n/undo x\n/memory\n/remember a\n/nothing\n/exit\n")
    finally:
        C.run_task = was


def main() -> None:
    A._TYPING_PAUSE_S, Q.A_MOMENT_S = 0.02, 0
    for scene in (windows, work, *[narrow] * (LANGUAGE == "en"), lost):
        ws = Path(tempfile.mkdtemp()).resolve()
        asyncio.run(asyncio.wait_for(scene(ws), 60))
    command_line(ws)
    for where, text in SEEN:
        for line in filter(str.strip, text.split("\n")):
            print(f"{where}\t{line.rstrip()}")


if __name__ == "__main__":
    main()
    sys.stdout.flush()
    os._exit(0)
