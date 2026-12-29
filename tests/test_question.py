"""What only the person can decide, asked above the prompt. Nothing that was typed for the agent may answer it, and nothing that was typed may be lost."""
from __future__ import annotations

import asyncio

import pytest

pytest.importorskip("textual")

import koda.tui.app as A
import koda.tui.question as Q
from test_tui import _asked, _click, _make_app, _no_memory_llm, _panel_key, _panel_open, _result, _said, _static_text, _submit, _turn_done, _wait  # noqa: F401
from textual.containers import VerticalScroll
from textual.events import AppBlur, AppFocus, Click, Key, Paste
from textual.geometry import Region
from textual.strip import Strip
from textual.widgets.text_area import Selection

from harness import Run, calls, says

from koda.agent.calls import in_thread
from koda.approvals import Changed
from koda.session import Session
from koda.tui.model import ApprovalRequest, ToolEnd, ToolStart, UserQuestion
from koda.tools.ask import make_ask_tool
from koda.tui.pictures import Previews
from koda.tui.question import Choice, Question, approval, confirmation, enquiry
from koda.tui.widgets import DiffBlock, McpScreen, PromptArea, SessionPanel
from koda.workspace import Workspace


@pytest.fixture(autouse=True)
def _at_once(monkeypatch):
    """Without the pauses for a person, but for the tests that are about them."""
    monkeypatch.setattr(A, "_TYPING_PAUSE_S", 0.05)
    monkeypatch.setattr(Q, "A_MOMENT_S", 0)


def asking(record, *commands):
    """An agent that wants to run these commands."""
    async def fake(task, ws, approver, on_token, on_phase, **kw):
        for command in commands or ("touch x",):
            record.append(await in_thread(approver, "run_command", {"command": command}))
            record.extend(kw["inbox"]())
        return _result(final="끝")
    return fake


def played(tmp_path, record, act, *commands, size=(120, 34), agent=None):
    """The words that were written instead of an answer are in `record` too, behind the None."""
    async def go():
        app = _make_app(tmp_path, agent or asking(record, *commands))
        async with app.run_test(size=size) as pilot:
            await _submit(pilot, "해줘")
            await _asked(pilot)
            await act(app, pilot)
            await _wait(pilot, lambda: _turn_done(app)() and not app.query(Question), 5)
            assert not app._active.busy and app._active.question is None and not app.query(Question) and app.query_one("#prompt").has_focus
    asyncio.run(go())


def marked(app) -> str:
    """The answer that Enter would give."""
    return "".join(choice.id for choice in app._active.question.query(Choice) if choice.has_class("-chosen"))


def hint(app) -> str:
    return _static_text(app._active.question.query_one(".question-keys"))


# --- where it stands ---

def test_a_question_stands_in_the_conversation_and_not_in_a_window(tmp_path):
    record = []

    async def act(app, pilot):
        question, conv, prompt = app._active.question, app._active.conv, app.query_one("#prompt")
        assert len(app.screen_stack) == 1 and conv.region.height > 10 and "해줘" in _static_text(conv.query_one(".user-turn"))        # what was said can be read
        assert conv.region.bottom <= question.region.y and question.region.bottom <= prompt.region.y and prompt.has_focus
        assert str(question.border_title) == "승인 필요 · 명령" and "$ pytest -q" in _static_text(question.query_one(".question-body"))
        assert [" ".join(" ".join(_static_text(part) for part in c.query("Static")).split()) for c in question.query(Choice)] == [
            "❯ 1 승인 이번 한 번만", "2 이번 세션 동안 승인 `pytest -q …` 명령 (프로젝트의 어느 파일에나)", "3 이번 세션 동안 승인 모든 셸 명령", "4 고쳐서 실행 명령을 직접 고친 뒤에 실행합니다", "5 거부 실행하지 않습니다"]
        assert "직접 답장" in prompt.placeholder and await _wait(pilot, lambda: "답을 기다리는 중" in _static_text(app.query_one("#activity")))
        await _click(pilot, "#approve")
    (tmp_path / "tests").mkdir()
    played(tmp_path, record, act, "pytest -q")
    assert record == [True]


def _cut_off(app) -> list[str]:
    """Parts of the question and the prompt that cannot be seen completely."""
    seen = app.screen._compositor.visible_widgets
    parts = [*app._active.question.query(Choice), app._active.question.query_one(VerticalScroll), app.query_one("#prompt")]
    return [str(w.id) for w in parts if w not in seen or seen[w][0].intersection(seen[w][1]).size != w.region.size or not w.region]


@pytest.mark.parametrize("size", [(80, 24), (80, 11), (60, 14), (120, 34)])
@pytest.mark.parametrize("tool, args", [("run_command", {"command": "npm install left-pad"}), ("run_command", {"command": "\n".join(f"touch {i}.txt" for i in range(60))}),
                                        ("write_file", {"path": "deploy/settings.py", "content": "line\n" * 90})])
def test_every_part_of_a_question_can_be_seen(tmp_path, size, tool, args):
    async def go():
        app = _make_app(tmp_path, None)
        async with app.run_test(size=size) as pilot:
            request = ApprovalRequest(tool, args, lambda answer: None, app.runner.approver.grants.offers(tool, args))
            app._ask(app._active, lambda then: approval(request, then), lambda answer: None)
            await _asked(pilot)
            await pilot.pause()
            assert _cut_off(app) == [] and len(app.query(Choice)) == 2 + len(request.offers) + (tool == "run_command")
            body = app._active.question.query_one(VerticalScroll)
            for _ in range(60):         # all of it can be read without the mouse
                if body.scroll_offset.y == body.max_scroll_y:
                    break
                await pilot.press("pagedown", "pagedown", "pagedown")
            assert body.scroll_offset.y == body.max_scroll_y
            await pilot.press("escape")
            assert app.query_one("#statusline").display and await _wait(pilot, lambda: not app.query(Question))
    asyncio.run(go())


def test_a_window_that_gets_low_keeps_the_question_and_the_prompt(tmp_path):
    async def act(app, pilot):
        await pilot.resize_terminal(100, 12)
        assert await _wait(pilot, lambda: _cut_off(app) == [] and not app.query_one("#statusline").display)
        await pilot.resize_terminal(100, 34)
        assert await _wait(pilot, lambda: _cut_off(app) == [] and app.query_one("#statusline").display and app.query_one("#activity").display)
        await pilot.press("escape")
    played(tmp_path, [], act)


# --- answers ---

@pytest.mark.parametrize("keys, answer", [
    (["y"], True), (["1"], True), (["N"], False), (["5"], False), (["５"], False), (["٥"], False),          # Caps Lock, and digits of other keyboards
    ([], True), (["down", "down", "down", "down"], False), (["up"], False), (["down", "up"], True), (["down", "down", "down", "down", "down"], True),
])
def test_an_answer_is_chosen_or_written(tmp_path, keys, answer):
    record = []

    async def act(app, pilot):
        await pilot.press(*keys)
        await pilot.pause()
        assert marked(app) == ("approve" if answer else "deny")         # what Enter will do can be seen before
        await pilot.press("enter")
    played(tmp_path, record, act)
    assert record == [answer]


def test_what_was_allowed_for_the_session_is_not_asked_again(tmp_path):
    record = []
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests/a.py").touch()

    async def act(app, pilot):
        await pilot.press("a", "enter")
        assert await _wait(pilot, lambda: app._active.question is not None and "touch x" in _static_text(app._active.question.query_one(".question-body")))
        assert record == [True, True] and "pytest" in app._granted_text()
        await _asked(pilot)
        await pilot.press("n", "enter")
    played(tmp_path, record, act, "pytest -q", "pytest -q tests/a.py", "touch x")
    assert record == [True, True, False]


@pytest.mark.parametrize("typed", ["ㅛ", "네", "7", "x"])
def test_a_letter_that_is_no_answer_is_neither_taken_nor_sent(tmp_path, typed):
    # With a Korean keyboard y is ㅛ. As a request to the agent it would make no sense.
    record = []

    async def act(app, pilot):
        await pilot.press(typed)
        await pilot.pause()
        assert marked(app) == ""
        await pilot.press("enter")
        await pilot.pause()
        assert f"'{typed}' 은(는) 답이 아닙니다" in hint(app) and record == [] and not app._active.queue and app.query_one("#prompt").text == ""
        await pilot.press("1", "enter")
    played(tmp_path, record, act)
    assert record == [True]


@pytest.mark.parametrize("how, answer", [("#deny", False), ("#approve_session_s", "모든 셸 명령"), ("escape", False)])
def test_the_mouse_and_esc_answer_at_once(tmp_path, how, answer):
    record = []

    async def act(app, pilot):
        await (pilot.press(how) if how == "escape" else _click(pilot, how))
        await _wait(pilot, lambda: record)
        assert answer is False or answer in app._granted_text()
    played(tmp_path, record, act)
    assert record == [answer is not False]


# --- what was typed for the agent ---

def test_words_in_place_of_an_answer_go_to_the_agent_and_nothing_runs(tmp_path):
    # Whether "ok" is a yes and "use pnpm" a no is for the agent to judge.
    record, heard = [], []

    async def fake(task, ws, approver, on_token, on_phase, **kw):
        record.append(await in_thread(approver, "run_command", {"command": "touch x"}))
        heard.extend(kw["inbox"]())
        return _result(final="끝")

    async def act(app, pilot):
        await pilot.press(*"yes please")
        await pilot.pause()
        assert marked(app) == "" and "Enter 로 답장 · 실행하지 않고 이 말을 에이전트에게 전합니다" in hint(app)
        await pilot.press("enter")
        assert await _wait(pilot, lambda: any("yes please" in _static_text(w) for w in app.query(".user-turn.added")))
    played(tmp_path, record, act, agent=fake)
    assert record == [None] and heard == ["yes please"]


@pytest.mark.parametrize("ending", ["say when done", "add a test", "yes", "y", "1", ""])
def test_the_rest_of_a_half_written_request_does_not_answer_a_question(tmp_path, monkeypatch, ending):
    # It comes up while the user thinks about how to go on. Even one letter that was written before is no answer.
    record, go_on = [], {}

    async def fake(task, ws, approver, on_token, on_phase, **kw):
        while not go_on:
            await asyncio.sleep(0.01)
        return await asking(record)(task, ws, approver, on_token, on_phase, **kw)

    async def go():
        app = _make_app(tmp_path, fake)
        async with app.run_test(size=(120, 34)) as pilot:
            await _submit(pilot, "해줘")
            first = "then " if len(ending) != 1 else ending
            await pilot.press(*first)
            go_on["go"] = True
            await _asked(pilot)
            await pilot.press(*(ending if len(ending) != 1 else ""))
            await pilot.pause()
            assert marked(app) == "" and record == [] and "답이 되지 않습니다" in hint(app)
            await pilot.press("down", "enter")
            await pilot.pause()
            sent = (first + (ending if len(ending) != 1 else "")).strip()
            assert record == [] and app._active.question is not None and app._active.queue == [sent]
            await pilot.press("y", "enter")         # and what is written now is one
            assert await _wait(pilot, lambda: record == [True, sent])
    asyncio.run(go())


def test_the_question_waits_until_nobody_types(tmp_path, monkeypatch):
    monkeypatch.setattr(A, "_TYPING_PAUSE_S", 0.5)
    record = []

    async def go():
        app = _make_app(tmp_path, asking(record))
        async with app.run_test(size=(120, 34)) as pilot:
            await _submit(pilot, "하나")
            assert await _wait(pilot, lambda: app._active.asked)
            await pilot.press(*"next")
            assert app._active.question is None and app.query_one("#prompt").text == "next"
            await _asked(pilot)
            await pilot.press("escape")
            assert await _wait(pilot, _turn_done(app)) and record == [False] and app.query_one("#prompt").text == "next"
    asyncio.run(go())


def test_an_enter_that_was_on_its_way_answers_nothing(tmp_path, monkeypatch):
    monkeypatch.setattr(Q, "A_MOMENT_S", 0.6)
    record = []

    async def act(app, pilot):
        await pilot.press("enter", "enter")
        await pilot.pause()
        assert record == [] and app._active.question is not None
        await asyncio.sleep(0.6)
        await pilot.press("enter")
    played(tmp_path, record, act)
    assert record == [True]


@pytest.mark.parametrize("typed", ["3", "y"])
def test_what_is_typed_before_anybody_can_have_read_the_question_is_no_answer(tmp_path, monkeypatch, typed):
    # The agent has named three ways, and "3" is the answer to that. As one to the question it would allow every command of the session.
    monkeypatch.setattr(Q, "A_MOMENT_S", 0.4)
    record = []

    async def act(app, pilot):
        await pilot.press(typed)
        await pilot.pause()
        assert marked(app) == "" and "답이 되지 않습니다" in hint(app)
        await pilot.press("enter")
        await pilot.pause()
        assert record == [] and app._active.queue == [typed]
        await asyncio.sleep(0.4)
        await pilot.press("5", "enter")
    played(tmp_path, record, act)
    assert record == [False, typed]


def test_a_second_enter_behind_a_half_written_request_allows_nothing(tmp_path, monkeypatch):
    # The first one sends the request, and leaves an empty prompt below a card on which the yes is marked.
    monkeypatch.setattr(Q, "A_MOMENT_S", 0.4)
    record, go_on = [], []

    async def fake(task, ws, approver, on_token, on_phase, **kw):
        while not go_on:
            await asyncio.sleep(0.01)
        return await asking(record)(task, ws, approver, on_token, on_phase, **kw)

    async def go():
        app = _make_app(tmp_path, fake)
        async with app.run_test(size=(120, 34)) as pilot:
            await _submit(pilot, "해줘")
            await pilot.press(*"half")
            go_on.append(True)
            await _asked(pilot)
            await asyncio.sleep(0.5)
            await pilot.press("enter", "enter")
            await pilot.pause()
            assert record == [] and app._active.queue == ["half"] and marked(app) == "approve"
            await asyncio.sleep(0.4)
            await pilot.press("enter")          # and this one has seen it
            assert await _wait(pilot, lambda: record == [True, "half"])
    asyncio.run(go())


@pytest.mark.parametrize("where", ["#sp_list", "ProcessGroup CollapsibleTitle"])
def test_a_card_takes_no_keys_away_from_where_somebody_is(tmp_path, where):
    # Enter opens a session or a step there. A card that came up at the other side of the window would take it for a yes.
    record, go_on = [], []

    async def fake(task, ws, approver, on_token, on_phase, **kw):
        post = kw["extra_callbacks"][0]._post
        post(ToolStart("1", "read_file", "a.py"))
        post(ToolEnd("1", "1| x", name="read_file"))
        on_token("봤습니다.")
        while not go_on:
            await asyncio.sleep(0.01)
        return await asking(record)(task, ws, approver, on_token, on_phase, **kw)

    async def go():
        app = _make_app(tmp_path, fake)
        async with app.run_test(size=(120, 34)) as pilot:
            await _submit(pilot, "해줘")
            assert await _wait(pilot, lambda: app.query(where))
            app.query(where).first().focus()
            go_on.append(True)
            await _asked(pilot)
            await pilot.pause()
            assert app.query(where).first().has_focus and marked(app) == "" and "답하려면" in hint(app)
            await pilot.press("enter")
            await pilot.pause()
            assert record == [] and app._active.question is not None
            if not app.query_one("#prompt").has_focus:
                await pilot.press("escape")         # back to the prompt first. It says no only where it is said to
            await pilot.pause()
            assert record == [] and app.query_one("#prompt").has_focus and marked(app) == "approve"
            await pilot.press("5")
            assert marked(app) == "deny"
            app.query(where).first().focus()
            await pilot.pause()
            assert marked(app) == ""
            app.query_one("#prompt").text = ""
            await pilot.press("1")              # a number is for the card from everywhere
            await pilot.pause()
            assert app.query_one("#prompt").text == "1" and marked(app) == "approve"
            await pilot.press("enter")
            assert await _wait(pilot, lambda: record == [True])
    asyncio.run(go())


def test_a_second_enter_behind_an_answer_in_words_is_no_yes(tmp_path):
    # The words say what to do instead. They are on their way when the second one finds an empty prompt and a card.
    record = []

    async def act(app, pilot):
        await pilot.press(*"use pnpm")
        for _ in range(3):
            app.query_one("#prompt").post_message(Key("enter", None))
    played(tmp_path, record, act)
    assert record == [None, "use pnpm"]


def test_a_command_of_koda_is_no_answer(tmp_path):
    record = []

    async def act(app, pilot):
        await pilot.press(*"/thinking", "enter")
        await pilot.pause()
        assert record == [] and app._active.question is not None
        await pilot.press("1", "enter")
    played(tmp_path, record, act)
    assert record == [True]


def test_a_click_that_was_on_its_way_and_the_second_of_two_answer_nothing(tmp_path, monkeypatch):
    # The card comes up in the place of what somebody is just clicking on, a picture for example.
    monkeypatch.setattr(Q, "A_MOMENT_S", 60)
    record = []

    async def act(app, pilot):
        assert await pilot.click("#approve .choice-title")
        app._active.question._since -= 60           # and a minute later
        choice = app._active.question.query_one("#approve")
        choice.post_message(Click(choice, 1, 0, 0, 0, 1, False, False, False, chain=2))
        await pilot.pause()
        assert record == [] and app._active.question is not None
        await _click(pilot, "#deny")
    played(tmp_path, record, act)
    assert record == [False]


@pytest.mark.parametrize("key", ["ctrl+c", "escape", "enter", "1", "down"])
def test_a_key_may_come_with_the_card_itself(tmp_path, monkeypatch, key):
    # Both wait while the screen is busy, and the key is handled before the card has been laid out.
    async def go():
        app, record = _make_app(tmp_path, asking(record := [])), record
        real = app.post_message

        def post(message):
            done = real(message)
            if isinstance(message, ApprovalRequest):
                real(Key(key, key if len(key) == 1 else None))
            return done
        app.post_message = post
        async with app.run_test(size=(120, 34)) as pilot:
            await _submit(pilot, "해줘")
            await pilot.pause(0.5)
            assert app._exception is None and app.is_running and True not in record
            app._stop(app._active)
            assert await _wait(pilot, lambda: not app._active.busy)
    asyncio.run(go())


def test_a_click_on_the_text_of_a_card_changes_nothing(tmp_path):
    record = []

    async def act(app, pilot):
        await pilot.click(app._active.question.query_one(".question-body"), offset=(2, 0))
        await pilot.pause()
        assert app._active.question is not None and not app._active.question.has_focus and record == []
        await pilot.press("escape")
        if app._active.question is not None:
            await pilot.press("escape")
    played(tmp_path, record, act)
    assert record == [False]


def test_typing_goes_to_the_prompt_from_wherever_the_focus_is(tmp_path):
    record = []

    async def act(app, pilot):
        app._active.conv.focus()
        await pilot.press("5")
        await pilot.pause()
        assert app.query_one("#prompt").text == "5" and marked(app) == "deny"
        await pilot.press("enter")
    played(tmp_path, record, act)
    assert record == [False]


def test_a_pasted_text_is_no_number(tmp_path):
    from textual.events import Paste
    record = []

    async def act(app, pilot):
        app.post_message(Paste("1\n2\n3"))
        await pilot.pause()
        assert marked(app) == "" and app.query_one("#prompt").text == "1\n2\n3"
        await pilot.press("enter")
    played(tmp_path, record, act)
    assert record == [None, "1\n2\n3"]


# --- one after the other, and in several sessions ---

def test_two_questions_at_once_come_one_after_the_other(tmp_path):
    record = {}

    async def fake(task, ws, approver, on_token, on_phase, **kw):
        async def ask(name):        # explorers that work side by side, each with a tool of an MCP server
            record[name] = await in_thread(approver, name, {})
        await asyncio.gather(ask("first"), ask("second"))
        return _result(final="끝")

    async def act(app, pilot):
        for key in ("y", "n"):
            assert await _wait(pilot, lambda: app._active.question is not None and app._active.question.query(Choice))
            asked = app._active.question.request.tool
            assert len(app.query(Question)) == 1 and asked in str(app._active.question.border_title) and await _wait(pilot, lambda: len(app._active.asked) == (1 if record else 1))
            await pilot.press(key, "enter")
            assert await _wait(pilot, lambda: asked in record) and record[asked] is (key == "y")
    played(tmp_path, record, act, agent=fake)
    assert set(record) == {"first", "second"}


def test_a_question_of_another_session_waits_until_that_is_opened(tmp_path):
    go_on, record = {}, []

    async def fake(task, ws, approver, on_token, on_phase, **kw):
        while not go_on:
            await asyncio.sleep(0.02)
        return await asking(record, "pytest -q")(task, ws, approver, on_token, on_phase, **kw)

    async def go():
        app = _make_app(tmp_path, fake)
        async with app.run_test(size=(120, 30)) as pilot:
            a = app.runner.session.id
            await _submit(pilot, "테스트 실행해줘")
            assert await _wait(pilot, lambda: app._runs[a].busy)
            await _panel_key(pilot, "n")
            assert await _wait(pilot, lambda: app._active_id != a)
            b = app._active_id
            go_on["go"] = True
            assert await _wait(pilot, lambda: app._runs[a].asked)
            assert not app.query(Question) and app._runs[a].state == "approval"          # it does not come between what is on the screen
            assert await _wait(pilot, lambda: _static_text(app.query_one("#statusline")).startswith("◐ 다른 세션이 답을 기다림"))       # a narrow window has no panel, and the question waits for ever
            await _panel_open(pilot, a)
            await _asked(pilot)
            await _panel_open(pilot, b)             # it stays with its session, and the prompt of the other one answers nothing
            question = app._runs[a].question
            assert await _wait(pilot, lambda: not question.display) and app.query_one("#prompt", PromptArea).question is None
            await pilot.press("enter")
            await _panel_open(pilot, a)
            assert await _wait(pilot, lambda: question.display and app.query_one("#prompt", PromptArea).question is question) and record == []
            assert "다른 세션" not in _static_text(app.query_one("#statusline"))
            await _click(pilot, "#approve")
            assert await _wait(pilot, _turn_done(app)) and record == [True] and not app._runs[a].asked
    asyncio.run(go())


def test_a_question_behind_a_window_is_announced(tmp_path):
    record, go_on = [], {}

    async def fake(task, ws, approver, on_token, on_phase, **kw):
        while not go_on:
            await asyncio.sleep(0.02)
        return await asking(record)(task, ws, approver, on_token, on_phase, **kw)

    async def go():
        app = _make_app(tmp_path, fake)
        async with app.run_test(size=(120, 34)) as pilot:
            await _submit(pilot, "해줘")
            await _submit(pilot, "/help")
            await _asked(pilot, "#info_dialog")
            go_on["go"] = True
            assert await _wait(pilot, lambda: _said(app, "에이전트가 답을 기다립니다"))
            await pilot.press("1", "enter")             # these belong to the window
            await pilot.pause()
            assert record == []
            while len(app.screen_stack) > 1:
                await pilot.press("escape")
                await pilot.pause()
            await _asked(pilot)
            await pilot.press("1", "enter")
            assert await _wait(pilot, lambda: record == [True])
    asyncio.run(go())


# --- without an answer ---

def test_what_was_refused_or_answered_in_words_stays_in_the_conversation(tmp_path):
    record = []

    async def go():
        app = _make_app(tmp_path, asking(record, "npm install", "touch x", "make"))
        async with app.run_test(size=(120, 40)) as pilot:
            await _submit(pilot, "해줘")
            for keys in (("n", "enter"), (*"pnpm", "enter"), ("y", "enter")):
                await _asked(pilot)
                asked = card(app)
                await pilot.press(*keys)
                assert await _wait(pilot, lambda: card(app) is not asked)
            assert await _wait(pilot, _turn_done(app))
            assert [_static_text(w) for w in app._active.conv.query(".not-run")] == ["⊘ 명령 · npm install  ⎿ 실행하지 않음", "⊘ 명령 · touch x  ⎿ 실행하지 않음"]
    asyncio.run(go())
    assert record == [False, None, "pnpm", True]


def test_ctrl_c_at_a_question_is_no_refusal(tmp_path):
    from harness import Run, calls, says
    logs = []

    async def fake(task, ws, approver, on_token, on_phase, **kw):
        logs.append(kw["tool_log"])
        await Run(ws.root, [calls(("delete_path", {"path": "a"})), says("끝")], approver=approver, log=kw["tool_log"]).go()
        return _result(final="끝")

    async def act(app, pilot):
        await pilot.press("ctrl+c")
        assert await _wait(pilot, lambda: not app._active.busy, 5)
        assert not logs[0].declined and logs[0].digest() == "" and app.query_one("#prompt").text == "해줘"
    played(tmp_path, [], act, agent=fake)


def test_a_question_nobody_waits_for_any_more_goes(tmp_path):
    async def fake(task, ws, approver, on_token, on_phase, **kw):
        asking_on = asyncio.ensure_future(in_thread(approver, "run_command", {"command": "touch x"}))
        await asyncio.sleep(0.8)
        asking_on.cancel()
        raise RuntimeError("the server is gone")

    async def act(app, pilot):
        assert await _wait(pilot, lambda: not app._active.busy, 5)
    played(tmp_path, [], act, agent=fake)


# --- a yes or no of koda's own ---

def test_what_the_person_asks_for_next_takes_the_place_of_a_question_of_koda(tmp_path):
    given = []

    async def go():
        app = _make_app(tmp_path, None)
        async with app.run_test(size=(120, 34)) as pilot:
            ask = lambda title: app._ask(app._active, lambda then: confirmation(title, "x", "삭제", then), lambda answer: given.append((title, answer)))
            app.query_one("#prompt").text = "half a request"
            app.query_one("#sp_list").focus()
            ask("a")
            await _asked(pilot)
            assert app.query_one("#prompt").text == "" and app.query_one("#prompt").has_focus and marked(app) == "confirm_no"
            ask("b")
            assert await _wait(pilot, lambda: len(app.query(Question)) == 1) and given == []
            await pilot.press("escape")
            assert await _wait(pilot, lambda: app.query_one("#prompt").text == "half a request") and given == [("b", False)]
            app.query_one("#sp_list").focus()
            await pilot.pause()
            ask("b")
            await _asked(pilot)
            await pilot.press("1", "enter")
            assert await _wait(pilot, lambda: not app.query(Question)) and given[1:] == [("b", True)]
            # and all is as it was before: the draft in the prompt, the keys in the list
            assert await _wait(pilot, lambda: app.query_one("#prompt").text == "half a request") and app.query_one("#sp_list").has_focus and app._active.queue == []
    asyncio.run(go())


def test_what_the_person_asks_for_goes_before_a_question_of_the_agent(tmp_path):
    """Whoever deletes a session and says yes must not allow a command with that."""
    record, given = [], []

    async def act(app, pilot):
        app._ask(app._active, lambda then: confirmation("세션 삭제", "old", "삭제", then), given.append)
        assert await _wait(pilot, lambda: len(app.query(Question)) == 1) and app._active.question.request is None and app._active.state == "approval"
        await _asked(pilot)
        await pilot.press("y", "enter")
        assert await _wait(pilot, lambda: given == [True] and app._active.question is not None and app._active.question.request is not None) and record == []
        await _asked(pilot)
        await pilot.press("1", "enter")
    played(tmp_path, record, act)
    assert record == [True]


def test_a_command_takes_the_place_of_a_question_of_koda(tmp_path):
    given, done = [], []

    async def go():
        app = _make_app(tmp_path, None)
        async with app.run_test(size=(120, 34)) as pilot:
            async def command(arg):
                done.append((arg, app._active.question))
            app._commands["/undo"] = ("", command)
            app.query_one("#prompt").text = "half a request"
            app._ask(app._active, lambda then: confirmation("수정 되돌리기", "x", "되돌리기", then), given.append)
            await _asked(pilot)
            await _submit(pilot, "/nothing")            # one that koda does not have is no answer either, and nothing is sent
            await pilot.pause()
            assert app._active.question is not None and app.query_one("#prompt").text == "/nothing" and not app._active.busy
            await _submit(pilot, "/undo skip")
            assert await _wait(pilot, lambda: done == [("skip", None)]) and given == []
            assert await _wait(pilot, lambda: app.query_one("#prompt").text == "half a request") and not app.query(Question)
    asyncio.run(go())


def test_enter_alone_takes_nothing_away(tmp_path):
    given = []

    async def go():
        app = _make_app(tmp_path, asking([]))
        async with app.run_test(size=(80, 24)) as pilot:
            ask = lambda: app._ask(app._active, lambda then: confirmation("세션 삭제", "\n".join(f"src/file_{i}.py" for i in range(24)), "삭제", then), given.append)
            for keys, answer in ((["enter"], False), (["y", "enter"], True), (["up", "enter"], True), (["escape"], False), (["n", "enter"], False)):
                ask()
                await _asked(pilot)
                assert _cut_off(app) == [] and marked(app) == "confirm_no"
                await pilot.press(*keys)
                assert await _wait(pilot, lambda: len(given) and app._active.question is None) and given.pop() is answer
            ask()           # what is no answer goes nowhere: a "yes" to this would be a yes to whatever the agent has said last
            await _asked(pilot)
            await _submit(pilot, "yes")
            await pilot.pause()
            assert given == [] and "답이 아닙니다" in hint(app) and app.query_one("#prompt").text == "yes" and not app._active.busy and "질문에 답하세요" in app.query_one("#prompt").placeholder
            await pilot.press("escape")
            assert await _wait(pilot, lambda: given == [False]) and app.query_one("#prompt").text == "yes"
            ask()           # the words on its button are one
            await _asked(pilot)
            await _submit(pilot, "삭제")
            assert await _wait(pilot, lambda: given == [False, True])
            assert await _wait(pilot, lambda: app.query_one("#prompt").text == "yes")        # which was half-written when the second question came
    asyncio.run(go())


def test_an_approval_waits_behind_a_question_of_koda(tmp_path):
    record, given, go_on = [], [], {}

    async def fake(task, ws, approver, on_token, on_phase, **kw):
        while not go_on:
            await asyncio.sleep(0.02)
        return await asking(record)(task, ws, approver, on_token, on_phase, **kw)

    async def go():
        app = _make_app(tmp_path, fake)
        async with app.run_test(size=(120, 34)) as pilot:
            await _submit(pilot, "해줘")
            app._ask(app._active, lambda then: confirmation("세션 삭제", "old", "삭제", then), given.append)
            await _asked(pilot)
            go_on["go"] = True
            assert await _wait(pilot, lambda: app._active.asked)
            await asyncio.sleep(0.2)
            assert len(app.query(Question)) == 1 and app._active.question.request is None
            await pilot.press("1", "enter")
            assert await _wait(pilot, lambda: given == [True] and app._active.question is not None and app._active.question.request is not None) and record == []
            await _asked(pilot)
            await pilot.press("1", "enter")
            assert await _wait(pilot, lambda: record == [True])
    asyncio.run(go())


def test_the_question_about_a_server_is_seen_beside_all_its_tools(tmp_path):
    from types import SimpleNamespace
    server = SimpleNamespace(name="docs", tools=[SimpleNamespace(name=f"tool_{i}", description="") for i in range(60)], error="", scope="project", transport="stdio", target="x", enabled=True, conn={})
    deleted = []

    async def go():
        app = _make_app(tmp_path, None)
        async with app.run_test(size=(80, 24)) as pilot:
            app.push_screen(McpScreen([server], [], False, print, print, print, deleted.append, print))
            await _asked(pilot, "#mcp_list")
            for keys in (["enter"], ["escape"], ["1", "enter"]):
                await pilot.press("x")
                await _asked(pilot)
                choices = app.screen.query(Choice)
                assert len(choices) == 2 and all(app.screen.region.contains_region(c.region) and c.region for c in choices) and not app.screen.query_one("#mcp_detail").display
                await pilot.press(*keys)
                assert await _wait(pilot, lambda: not app.screen.query(Question) and app.screen.query_one("#mcp_detail").display and app.screen.focused.id == "mcp_list")
    asyncio.run(go())
    assert deleted == [server]


# --- what the agent wants to know ---

def wondering(record):
    async def fake(task, ws, approver, on_token, on_phase, **kw):
        answered = await in_thread(kw["ask"], "저장은 어디에 할까요?", [("SQLite", "파일 하나, 설치 없음", ""), ("PostgreSQL", "여럿이 쓸 때", "")])
        record.append((answered, kw["inbox"]()))
        return _result(final="끝")
    return fake


@pytest.mark.parametrize("keys, answered", [
    (["enter"], "SQLite"), (["2", "enter"], "PostgreSQL"), (["3", "enter"], False), (["escape"], False), ([*"JSON", "enter"], "JSON"), ([*"/backup", "enter"], "/backup"),
])
def test_a_question_of_the_agent_is_answered_with_words_of_the_user(tmp_path, keys, answered):
    record = []

    async def act(app, pilot):
        assert _static_text(app._active.question.query_one(".question-body")) == "저장은 어디에 할까요?"
        assert str(app._active.question.border_title) == "질문" and [c.id for c in app.query(Choice)] == ["option_1", "option_2", "skip"] and marked(app) == "option_1"
        await pilot.press(*keys)
        await _wait(pilot, lambda: record)
        await pilot.pause()
        # The answer stands with its question, on the screen and wherever else it is read: "no" alone would be a no to the request.
        assert [_static_text(w) for w in app.query(".user-turn.added")] == ([f"저장은 어디에 할까요?\n→ {answered}"] if answered else [])
        assert [w.source for w in app.query("Markdown.answer")][0] == ("끝" if answered else "저장은 어디에 할까요?")
    played(tmp_path, record, act, agent=wondering(record))
    assert record == [(None, [f"저장은 어디에 할까요?\n→ {answered}"]) if answered else (False, [])]


@pytest.mark.parametrize("labels, typed, answer", [
    ("2 4 8", "4", "4"), ("2 4 8", "8", "8"), ("2 4 8", "3", "8"), ("2 4 8", "건너뛰기", False), ("10 20 50", "20", "20"), ("SQLite JSON", "2", "JSON"), ("SQLite JSON", "٢", "JSON"),
    ("2명 3명 4명", "2", None), ("2명 3명 4명", "3명", "3명"), ("20명 30명", "2", "30명"), ("1명 2명", "2", "2명"), ("SQLite JSON", "9", None), ("SQLite JSON", "json 으로", None),
])
def test_the_name_of_an_answer_goes_before_its_number(labels, typed, answer):
    # "2" to "how many people?" can be the second line or two people. What it means is for the agent to judge.
    card = enquiry(UserQuestion("몇 개?", [(label, "", "") for label in labels.split()], print), print)
    at = card._meant(typed)
    assert (None if at is None else card._answers[at].value) == answer


def test_a_long_command_says_that_there_is_more_and_can_be_read_above_a_draft(tmp_path):
    async def act(app, pilot):
        body = app._active.question.query_one(VerticalScroll)
        assert await _wait(pilot, lambda: "PgDn" in hint(app))
        app.query_one("#prompt").text = "half"
        await pilot.press("pagedown")
        await pilot.pause()
        assert body.scroll_offset.y > 0 and app.query_one("#prompt").text == "half"
        app.query_one("#prompt").text = ""
        await pilot.press("escape")
    played(tmp_path, [], act, "\n".join(f"touch {i}" for i in range(80)))


def test_a_card_behind_a_window_counts_from_when_it_can_be_seen(tmp_path, monkeypatch):
    # One Enter too many in the window in front of it would allow what nobody has read.
    monkeypatch.setattr(Q, "A_MOMENT_S", 0.5)
    record = []

    async def go():
        app = _make_app(tmp_path, asking(record))
        async with app.run_test(size=(120, 34)) as pilot:
            await _submit(pilot, "/help")
            await _asked(pilot, "#info_dialog")
            await app._start_turn(app._active, "해줘")
            assert await _wait(pilot, lambda: app._active.question is not None)
            await asyncio.sleep(0.6)
            await pilot.press("escape", "enter")
            await pilot.pause()
            assert len(app.screen_stack) == 1 and record == [] and marked(app) == "approve"
            await asyncio.sleep(0.5)
            await pilot.press("enter")
            assert await _wait(pilot, lambda: record == [True])
    asyncio.run(go())


def test_a_low_window_says_what_is_not_usual(tmp_path):
    async def act(app, pilot):
        keys = app._active.question.query_one(".question-keys")
        assert not keys.region
        await pilot.press("ㅛ", "enter")
        assert await _wait(pilot, lambda: bool(keys.region)) and "답이 아닙니다" in hint(app) and "prompt" not in _cut_off(app)
        await pilot.press("5", "enter")
    played(tmp_path, [], act, size=(100, 15))


def test_a_long_message_of_a_commit_leaves_room_for_the_no(tmp_path):
    message = "Add monthly totals to the ledger\n\n" + "\n".join(f"- change number {i} of many that this commit holds" for i in range(12))

    async def act(app, pilot):
        assert _cut_off(app) == []
        await pilot.press("escape")
    played(tmp_path, [], act, f"git add -A && git commit -m '{message}'", size=(80, 24))


def test_a_session_somebody_looks_into_first_is_not_deleted_behind_their_back(tmp_path):
    old = Session(tmp_path)
    old.add_turn("옛 요청", "옛 답")
    old.save()

    async def go():
        app = _make_app(tmp_path, None)
        async with app.run_test(size=(120, 34)) as pilot:
            first = app._active_id
            for look in (True, False):
                app.post_message(SessionPanel.Delete(old.id))
                await _asked(pilot)
                if look:
                    await app._switch_to(old.id)
                app._runs[first].question.give(True)
                await pilot.pause()
                assert old.path.exists() is look and (old.id in app._runs) is look
                await app._switch_to(first)
    asyncio.run(go())


def test_a_card_takes_whatever_is_pasted_or_offered(tmp_path):
    # Python refuses to read a number of so many digits, and a model can offer nothing at all, or brackets that look like markup.
    async def go():
        app = _make_app(tmp_path, None)
        async with app.run_test(size=(80, 24)) as pilot:
            given = []
            for options in ([], [("[bold]x[/]\n둘째 줄", "[@click=app.quit]눌러[/] " * 40, "")] * 12):
                app._ask(app._active, lambda then: enquiry(UserQuestion("[red]어느 것?[/]", options, print), then), given.append)
                await _asked(pilot)
                app.query_one("#prompt").text = "9" * 5000
                await pilot.pause()
                assert marked(app) == "" and "prompt" not in _cut_off(app)
                app.query_one("#prompt").text = str(len(options) + 1)
                await pilot.pause()
                assert marked(app) == "skip" and not {"prompt", "skip"} & {*_cut_off(app)}         # not all answers have room, but the one that Enter gives
                await pilot.press("enter")
                await _wait(pilot, lambda: not app.query(Question))
            assert given == [False, False]
    asyncio.run(go())


def test_a_stop_takes_a_question_of_the_agent_back(tmp_path):
    from harness import Run, calls, says
    from koda.tools.ask import make_ask_tool
    seen = []

    async def fake(task, ws, approver, on_token, on_phase, **kw):
        run = Run(ws.root, [calls(("ask_user", {"question": "어디에?", "options": [{"label": "여기"}]})), says("끝")], own_tools=make_ask_tool(kw["ask"], ws))
        try:
            await run.go()
        finally:
            seen.append(run.model.requests)
        return _result(final="끝")

    async def act(app, pilot):
        await pilot.press("ctrl+c")
        assert await _wait(pilot, lambda: seen, 5) and len(seen[0]) == 1
    played(tmp_path, [], act, agent=fake)


def test_cards_for_everything_that_is_asked_say_what_other_words_do():
    asked = ApprovalRequest("delete_path", {"path": "a"}, lambda answer: None)
    cards = [approval(asked, print), enquiry(UserQuestion("어디에?", [("여기", "", "")], print), print), confirmation("지우기", "a", "삭제", print)]
    assert [bool(card._in_words) for card in cards] == [True, True, False] and [card._answers[-1].id for card in cards] == ["deny", "skip", "confirm_no"]
    assert "매번 묻습니다" in cards[0]._answers[0].about         # nothing can be allowed for the session


# --- a command that the person changes before it runs ---

def card(app):
    return app._active.question


@pytest.mark.parametrize("keys, ran", [
    (["left", "left", *["backspace"] * 3, *"pnpm"], "npm install"), ([], True), (["ctrl+u", "ctrl+u"], None), (["alt+enter", *"ls"], "touch x\nls")])
def test_a_command_is_changed_in_its_card_and_run_with_enter(tmp_path, keys, ran):
    record = []

    async def act(app, pilot):
        prompt = app.query_one("#prompt")
        await pilot.press("e", "enter")
        assert await _wait(pilot, lambda: card(app).field is not None and card(app).field.has_focus)
        await pilot.pause()
        assert card(app).field.text == "touch x" and str(card(app).border_title) == "명령 고치기" and not any(c.display for c in card(app).query(Choice)) and "Enter 이대로 실행" in hint(app)
        await pilot.press(*keys)
        text = card(app).field.text
        await pilot.press("enter")
        if ran is None:
            assert text == "" and "비어 있는 명령" in hint(app) and card(app).field is not None and not record
            await pilot.press("escape", "escape")
        elif ran is not True:
            assert await _wait(pilot, lambda: record == [Changed(text)]) and (text == ran or "pnpm" in text)
        assert await _wait(pilot, lambda: prompt.has_focus and prompt.text == "")
    played(tmp_path, record, act)
    assert record == ([False] if ran is None else [True] if ran is True else record)


def test_whoever_thinks_better_of_a_change_is_asked_as_before(tmp_path):
    record = []

    async def act(app, pilot):
        prompt = app.query_one("#prompt")
        before = [_static_text(part) for part in card(app).query("Static")]
        await _click(pilot, "#change")
        assert await _wait(pilot, lambda: card(app).field is not None)
        await pilot.press(*"zz")
        await pilot.press("escape")
        assert await _wait(pilot, lambda: card(app).field is None and prompt.has_focus) and not record and marked(app) == "approve"
        assert [_static_text(part) for part in card(app).query("Static")] == before and str(card(app).border_title) == "승인 필요 · 명령"
        await pilot.press("5", "enter")
    played(tmp_path, record, act)
    assert record == [False]


def test_the_second_half_of_a_double_enter_runs_nothing(tmp_path, monkeypatch):
    record = []

    async def act(app, pilot):
        monkeypatch.setattr(Q, "A_MOMENT_S", 30)
        card(app)._since -= 60
        await pilot.press("e", "enter", "enter", "enter")
        await pilot.pause()
        assert card(app).field is not None and not record           # as it stood, nobody has changed it
        await pilot.press("2", "enter")         # and who has written something means it, however quick they are
        assert await _wait(pilot, lambda: record)
    played(tmp_path, record, act)
    assert record == [Changed("touch x2")]


def test_what_stands_in_the_prompt_has_nothing_to_do_with_a_change(tmp_path):
    record = []

    async def act(app, pilot):
        prompt = app.query_one("#prompt")
        prompt.text = "아직 쓰는 중"
        await _click(pilot, "#change")
        assert await _wait(pilot, lambda: card(app).field is not None and card(app).field.has_focus)
        app.post_message(Paste(" && ls"))
        assert await _wait(pilot, lambda: card(app).field.text == "touch x && ls") and prompt.text == "아직 쓰는 중"
        await pilot.press("ctrl+b", "ctrl+b")           # the list of sessions comes and goes
        card(app).field.focus()
        await pilot.press("enter")
        assert await _wait(pilot, lambda: record and record[0] == Changed("touch x && ls")) and prompt.text == "아직 쓰는 중"
        prompt.clear()
    played(tmp_path, record, act)


def test_while_a_command_is_changed_all_that_is_written_goes_to_it_and_esc_does_what_the_card_says(tmp_path):
    record = []

    async def act(app, pilot):
        prompt, conv = app.query_one("#prompt"), app._active.conv
        await pilot.press("e", "enter")
        assert await _wait(pilot, lambda: card(app).field is not None and card(app).field.has_focus)
        for how in "typed", "pasted":           # somebody has copied something out of the conversation, which takes the keys
            conv.focus()
            await pilot.pause()
            await pilot.press("1") if how == "typed" else app.post_message(Paste("/tmp"))
            assert await _wait(pilot, lambda: card(app).field.has_focus)
        assert await _wait(pilot, lambda: card(app).field.text == "touch x1/tmp") and prompt.text == ""
        prompt.focus()
        assert await _wait(pilot, lambda: "Enter 고치던 명령으로" in hint(app))
        await pilot.press("enter")
        assert await _wait(pilot, lambda: card(app).field.has_focus)
        prompt.focus()
        await pilot.pause()
        await pilot.press("escape")
        assert await _wait(pilot, lambda: card(app).field is None) and not record
        await pilot.press("escape")
    played(tmp_path, record, act)
    assert record == [False]


def test_an_enter_from_elsewhere_does_not_run_a_half_changed_command(tmp_path, monkeypatch):
    record = []

    async def act(app, pilot):
        await pilot.press("e", "enter", *"2")
        assert await _wait(pilot, lambda: card(app).field.text == "touch x2")
        monkeypatch.setattr(Q, "A_MOMENT_S", 30)
        app._show_question()            # back from another session, with one Enter too many
        await pilot.press("enter", "enter")
        await pilot.pause()
        assert card(app).field is not None and not record
        monkeypatch.setattr(Q, "A_MOMENT_S", 0)
        await pilot.press("escape", "escape")
    played(tmp_path, record, act)


def test_a_half_changed_command_comes_back_when_koda_has_asked_something_of_its_own(tmp_path):
    record = []

    async def act(app, pilot):
        await pilot.press("e", "enter", *"2")
        assert await _wait(pilot, lambda: card(app).field.text == "touch x2")
        app._ask(app._active, lambda then: confirmation("지우기", "a", "삭제", then), lambda answer: None)
        assert await _wait(pilot, lambda: card(app).request is None)
        await pilot.press("escape")
        assert await _wait(pilot, lambda: card(app) is not None and card(app).field is not None and card(app).field.text == "touch x2" and card(app).field.has_focus)
        await pilot.press("3", "enter")
    played(tmp_path, record, act)
    assert record == [Changed("touch x23")]


def test_a_second_enter_behind_a_changed_command_sends_nothing(tmp_path, monkeypatch):
    record = []
    monkeypatch.setattr("koda.tui.widgets.A_MOMENT_S", 30)

    async def act(app, pilot):
        prompt = app.query_one("#prompt")
        prompt.text = "쓰던 글"
        await _click(pilot, "#change")
        assert await _wait(pilot, lambda: card(app).field is not None and card(app).field.has_focus)
        await pilot.press("2", "enter", "enter")
        assert await _wait(pilot, lambda: record == [Changed("touch x2")])
        await pilot.press("enter")
        assert prompt.text == "쓰던 글"
        prompt.clear()
    played(tmp_path, record, act)
    assert record == [Changed("touch x2")]


def test_what_is_selected_in_the_field_is_copied_and_stops_nothing(tmp_path):
    record, copied = [], []

    async def act(app, pilot):
        app.copy_to_clipboard = copied.append
        await pilot.press("e", "enter")
        assert await _wait(pilot, lambda: card(app).field is not None and card(app).field.has_focus)
        card(app).field.selection = Selection((0, 0), (0, 5))
        await pilot.press("ctrl+c")
        await pilot.pause()
        assert copied == ["touch"] and app._active.busy and card(app).field.text == "touch x"
        await pilot.press("escape", "escape")
    played(tmp_path, record, act)
    assert record == [False]


def test_the_conversation_goes_on_being_followed_when_the_field_goes(tmp_path):
    record = []

    async def act(app, pilot):
        conv = app._active.conv
        diff = DiffBlock("수정함: a.py (+40/-0)", "@@ -1 +1 @@\n" + "\n".join(f"+line {n}" for n in range(60)))
        await conv.mount(diff)
        conv.anchor()
        await pilot.press("e", "enter")
        assert await _wait(pilot, lambda: card(app).field is not None and card(app).field.has_focus)
        field = card(app).field
        await pilot.press("2", "enter")
        assert await _wait(pilot, lambda: record) and await _wait(pilot, lambda: not field.is_attached)
        await pilot.pause(0.1)
        assert app._follows(conv) and conv.is_vertical_scroll_end and app.query_one("#prompt").has_focus
        assert field.render_lines(Region(0, 0, 9, 2)) == [Strip.blank(9)] * 2           # Textual can draw it once more without its styles
    played(tmp_path, record, act)


def test_a_card_that_comes_up_while_another_program_is_in_front_takes_no_keys(tmp_path):
    record = []

    async def go():
        app = _make_app(tmp_path, asking(record))
        async with app.run_test(size=(120, 34)) as pilot:
            app.query_one("#prompt").text = "해줘"
            await app._start_turn(app._active, "해줘")
            app.query_one("#prompt").clear()
            app.query_one("#sp_list").focus()
            app.post_message(AppBlur())
            await _asked(pilot)
            app.post_message(AppFocus())
            assert await _wait(pilot, lambda: app.query_one("#sp_list").has_focus)
            await pilot.press("enter")
            await pilot.pause()
            assert not record
            app.query_one("#prompt").focus()
            await pilot.press("escape")
            assert await _wait(pilot, lambda: record == [False])
    asyncio.run(go())


def test_only_the_left_button_answers(tmp_path):
    record = []

    async def act(app, pilot):
        for button in (2, 3):
            await pilot.click("#approve .choice-title", button=button)
        await pilot.pause()
        assert not record and card(app).is_attached
        await pilot.press("escape")
    played(tmp_path, record, act)
    assert record == [False]


def test_a_stop_takes_the_field_with_it(tmp_path):
    record = []

    async def act(app, pilot):
        await pilot.press("e", "enter")
        assert await _wait(pilot, lambda: card(app).field is not None)
        await pilot.press("ctrl+c")
        assert await _wait(pilot, lambda: not app._active.busy)
        app.query_one("#prompt").clear()            # the request has come back
    played(tmp_path, record, act)
    assert record in ([], [False])


@pytest.mark.parametrize("tool, args, change", [("run_command", {"command": "npm i"}, True), ("run_readonly_command", {"command": "cat ~/.zshrc"}, True), ("write_file", {"path": "a", "content": "b"}, False),
                                                ("run_command", {"command": "printf '\\x1b[2K'"}, True), ("run_command", {"command": "echo a\rb"}, False)])
def test_only_a_command_that_can_be_seen_as_it_is_can_be_changed(tool, args, change):
    asked = approval(ApprovalRequest(tool, args, print), print)
    assert [answer.id for answer in asked._answers] == ["approve", *["change"] * change, "deny"]


@pytest.mark.parametrize("before, now, seen", [((100, 14), (100, 40), 12), ((100, 24), (100, 40), 12), (None, (90, 10), 1), (None, (90, 8), 1)])
def test_the_command_is_on_the_card_whatever_becomes_of_the_window(tmp_path, before, now, seen):
    """Nobody can agree to what they do not see."""
    async def go():
        app = _make_app(tmp_path, None)
        async with app.run_test(size=before or now) as pilot:
            request = ApprovalRequest("run_command", {"command": "\n".join(f"echo {n}" for n in range(12))}, print, who="문서의 설치 방법 갱신")
            app._ask(app._active, lambda then: approval(request, then), lambda answer: None)
            await _asked(pilot)
            await pilot.pause(0.1)
            if before:
                await pilot.resize_terminal(*now)
                await pilot.pause(0.2)
            screen = "\n".join("".join(s.text for s in strip) for strip in app.screen._compositor.render_strips())
            assert sum(f"echo {n}" in screen for n in range(12)) >= seen and "$ echo 0" in screen
            if now[1] >= 20:
                assert "승인 필요 · 명령 · 문서의 설치 방법 갱신" in screen
    asyncio.run(go())


def test_the_card_of_a_sub_agent_says_whose_command_is_changed(tmp_path):
    async def go():
        app = _make_app(tmp_path, None)
        async with app.run_test(size=(120, 34)) as pilot:
            request = ApprovalRequest("run_command", {"command": "git push", "description": "올리기"}, print, why="원격에 올린다", who="서버 고치기")
            app._ask(app._active, lambda then: approval(request, then), lambda answer: None)
            await _asked(pilot)
            card(app).give(Q.CHANGE)
            await pilot.pause()
            assert _static_text(card(app).query_one(".question-body")) == "주의: 원격에 올린다" and card(app).field.text == "git push" and str(card(app).border_title) == "명령 고치기 · 서버 고치기"
    asyncio.run(go())


# --- answers that show what they look like ---

def test_where_no_picture_can_be_drawn_each_answer_has_a_line_that_opens_it(tmp_path, monkeypatch):
    from test_pictures import png
    files, opened = [png(tmp_path / f"{name}.png", 200, 120) for name in ("left", "right")], []
    monkeypatch.setattr("koda.tui.pictures.open_outside", lambda paths: opened.extend(paths) or True)
    record = []

    async def fake(task, ws, approver, on_token, on_phase, **kw):
        record.append((await in_thread(kw["ask"], "어느 쪽이 좋아요?", [("왼쪽 정렬", "", str(files[0])), ("가운데", "", str(files[1])), ("그대로", "", "")]), kw["inbox"]()))
        return _result(final="끝")

    async def act(app, pilot):
        shown = card(app).query_one(Previews)
        lines = ["".join(s.text for s in shown.render_line(y)).rstrip() for y in range(shown.size.height)]
        assert lines == ["▣ 1 왼쪽 정렬 · 200×120 · 눌러서 열기", "▣ 2 가운데 · 200×120 · 눌러서 열기"] and shown.region.y < card(app).query(Choice).first().region.y and not _cut_off(app)
        await pilot.click(shown, offset=(3, 1))
        assert await _wait(pilot, lambda: opened == [files[1]]) and not record
        await pilot.press("2", "enter")
    played(tmp_path, [], act, agent=fake)
    assert record == [(None, ["어느 쪽이 좋아요?\n→ 가운데"])]


def test_a_picture_that_is_none_goes_back_to_the_agent(tmp_path):
    (tmp_path / "a.png").write_text("no picture")
    asked = []
    pick = lambda path: calls(("ask_user", {"question": "어느 것?", "options": [{"label": "하나", "picture": path}, {"label": "둘"}]}))
    run = Run(tmp_path, [pick("a.png"), pick("gone.png"), pick("a.txt"), says("끝")], own_tools=make_ask_tool(lambda *a: asked.append(a), Workspace(tmp_path)))
    run()
    assert not asked and "이미지 파일이 아니다" in run.texts(1)[-1] and "없음: gone.png" in run.texts(2)[-1] and "확장자" in run.texts(3)[-1]
