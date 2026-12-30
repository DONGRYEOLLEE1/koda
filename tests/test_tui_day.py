"""What somebody meets who has koda open all day: changes to judge, answers to read while they are written, work to take back, sessions to come back to."""
from __future__ import annotations

import asyncio
import random
import time

import pytest

pytest.importorskip("textual")

from langchain_core.messages import AIMessage
from rich.cells import cell_len
from test_tui import _conv_types, _drawn, _footers, _make_app, _panel_ids, _panel_key, _panel_row, _result, _said, _static_text, _submit, _turn_done, _wait
from textual.color import Color
from textual.content import Content
from textual.theme import BUILTIN_THEMES
from textual.visual import RenderOptions
from textual.widgets import Markdown

from koda.agent.calls import in_thread
from koda.checkpoint import Checkpoints
from koda.diffs import Row, unified
from koda.facts import fact
from koda.session import Session
from koda.tui import app as A
from koda.tui import colors
from koda.tui.app import KODA_DARK
from koda.tui.diff import Diff, _folded
from koda.tui.model import ToolEnd, ToolStart
from koda.tui.question import Question
from koda.tui.widgets import DiffBlock, ProcessGroup, SessionPicker, StepLine, TurnEnd, Welcome, _with_its_end


def drawn(change: Diff, width: int) -> list[str]:
    on = change._on
    return ["".join(segment.text for segment in strip).rstrip() for strip in change.render_strips(width, None, on.visual_style, RenderOptions(on._get_style, on.styles))]


# --- a change ---

def test_a_change_shows_the_place_and_long_lines_whole(tmp_path):
    before = "\n".join(f"line {n}" for n in range(1, 40))

    async def go():
        app = _make_app(tmp_path, None)
        async with app.run_test():
            assert drawn(Diff(unified(before, before.replace("line 12", "line 12 " + "가나다" * 10).replace("line 30\n", "")), app.query_one("#prompt")), 30) == [
                "  9   line 9", " 10   line 10", " 11   line 11", " 12 - line 12", " 12 + line 12 가나다가나다가나", "      다가나다가나다가나다가나", "      다가나다가나다가나다", " 13   line 13", " 14   line 14", " 15   line 15",
                "    ⋯", " 27   line 27", " 28   line 28", " 29   line 29", " 30 - line 30", " 30   line 31", " 31   line 32", " 32   line 33"]
    asyncio.run(go())


def test_the_same_change_stands_in_the_question_and_then_in_the_conversation(tmp_path):
    record, change = [], unified("def f(a):\n    return int(a)\n", "def f(a):\n    return int(a.strip())\n")

    async def fake(task, ws, approver, on_token, on_phase, **kw):
        post = kw["extra_callbacks"][0]._post
        for tool, diff in (("edit_file", change), ("write_file", unified("", "x\n" * 30))):
            record.append(await in_thread(approver, tool, {"path": "src/deep/a.py", "diff": diff}))
            post(ToolStart(tool, tool, "src/deep/a.py"))
            post(ToolEnd(tool, "Edited", name=tool, diff=diff))
        return _result(final="끝")

    async def go():
        app = _make_app(tmp_path, fake)
        async with app.run_test(size=(100, 40)) as pilot:
            await _submit(pilot, "고쳐줘")
            for title, lines in (("승인 필요 · 수정 · src/deep/a.py  +1 -1", 3), ("승인 필요 · 새 파일 · src/deep/a.py  +30", 30)):
                assert await _wait(pilot, lambda: app._active.question is not None and str(app._active.question.border_title) == title)
                body = app._active.question.query_one(".question-body")
                assert len(drawn(body.content, 90)) == lines
                await pilot.pause(0.1)
                app._active.question._since = 0
                await pilot.press("enter")
            assert await _wait(pilot, _turn_done(app))
            one, new = app.query(DiffBlock)
            assert record == [True, True] and one.title == "수정 · src/deep/a.py +1 -1" and drawn(one.render(), 90)[1:] == drawn(Diff(change, one), 90) and new.title == "새 파일 · src/deep/a.py +30"
            assert _conv_types(app) == ["Static", "DiffBlock", "DiffBlock", "Markdown", "TurnEnd"] and not app.query(ProcessGroup)          # no line besides that says the same
    asyncio.run(go())


# --- the end of a request ---

def _ends(turn: dict) -> str:
    return " | ".join(line.strip() for line in _static_text(_Shown(turn)).split("\n"))


class _Shown(TurnEnd):
    app = property(lambda self: type("App", (), {"theme_variables": {"text-quiet": "#888888"}}))


@pytest.mark.parametrize("turn, seen", [
    ({"verdict": "pass", "why": "근거", "took": 80}, "▸ ✓ 완료 · 1m 20s · 검증 통과"),
    ({"verdict": "unverified", "why": "실제 출력과 같은지 보지 못했다"}, "▸ ? 확인하지 못함 | 실제 출력과 같은지 보지 못했다"),
    ({"verdict": "fail", "why": "가 " * 300}, None),
    ({"verdict": "fail", "why": ["verdict_nothing_done", {}]}, "▸ ✗ 검증을 통과하지 못함 | 이 요청에서 바뀌거나 실행된 것이 없습니다."),
    ({"verdict": "unverified", "why": ["verdict_nothing_done", {}], "took": 4}, "⊘ 바꾸거나 실행한 것 없음 · 4s"),       # somebody has said no, and that is no alarm
    ({"took": 3}, "✓ 완료 · 3s"),
    ({"ended": ["end_stopped", {}], "took": 9}, "■ 중단함 · 9s · 실행한 것 없음"),
    ({"ended": ["end_stopped", {}], "did": "수정한 파일: a.py", "undo": {"record": "x"}}, "■ 중단함 · 수정한 파일: a.py | /undo 로 바뀐 파일을 되돌릴 수 있습니다"),
    ({"ended": ["end_failed", {"error": "TimeoutError"}], "why": "서버가 답하지 않습니다", "did": "실행한 명령 1개"}, "✗ 실패 | 서버가 답하지 않습니다 | 그때까지 한 일: 실행한 명령 1개"),
    ({"ended": ["end_stopped", {}], "left": True, "answer": ""}, '◌ 하던 일이 남아 있습니다 | "계속해줘" 라고 하면 이어서 합니다'),
    ({"ended": ["end_stopped", {}], "left": True, "answer": "고쳤습니다", "verdict": "unverified"}, "? 확인하지 못함"),           # it was only checked
    ({"ended": ["end_killed", {}], "answer": "고쳤습니다", "verdict": "unverified"}, "? 확인하지 못함"),
    ({"ended": ["end_failed", {"error": "TimeoutError"}], "record": "수정한 파일: a.py"}, "✗ 실패 | 오류로 끝남: TimeoutError | 그때까지 한 일: 수정한 파일: a.py"),            # as koda 0.4.0 has kept it
    ({"ended": ["of a newer koda", {"why": 1}], "answer": "네"}, "✓ 완료"),
    ({"verdict": "fail", "why": "파일 \x1b]52;c;ZXZpbA==\x07 가 없다"}, "▸ ✗ 검증을 통과하지 못함 | 파일 \ufffd]52;c;ZXZpbA==\ufffd 가 없다"),
    ({"elsewhere": True}, "◌ 다른 koda 창에서 작업 중입니다"),
    ({"verdict": "pass", "undone": True}, "↶ 되돌림 · 이 요청이 바꾼 파일은 전으로 돌아갔습니다"),
])
def test_the_last_line_of_a_request_says_how_it_ended_and_no_more(turn, seen):
    if seen is None:            # a long reason is cut, and all of it is a click away
        shown = _Shown(turn)
        lines = _static_text(shown).split("\n")
        assert len(lines) == 3 and lines[-1].endswith("…")
        shown._whole = True
        assert len(_static_text(shown).split("\n")) > 3 and "…" not in _static_text(shown)
    else:
        assert _ends(turn) == seen


def test_an_undo_stays_to_be_seen_also_when_the_session_is_opened_again(tmp_path):
    (tmp_path / "a.py").write_text("x = 1\n")

    async def fake(task, ws, approver, on_token, on_phase, **kw):
        kw["session"].transcript.user(task)
        kw["tool_log"].checkpoint = Checkpoints(tmp_path).take()
        kw["tool_log"].on_tool_start({"name": "edit_file"}, "", run_id="1", inputs={"path": "a.py"})
        (tmp_path / "a.py").write_text("x = 2\n")
        kw["tool_log"].on_tool_end("ok", run_id="1")
        kw["session"].transcript.ai(AIMessage("고쳤습니다."))
        on_token("고쳤습니다.")
        return _result(final="고쳤습니다.", verdict="pass", verify_detail="그렇다")

    async def go(session, play):
        app = _make_app(tmp_path, fake, session=session)
        async with app.run_test(size=(120, 40)) as pilot:
            if play:
                await _submit(pilot, "고쳐줘")
                assert await _wait(pilot, _turn_done(app)) and _footers(app) == ["▸ ✓ 완료 · 검증 통과"]
                await _submit(pilot, "/undo")
                assert await _wait(pilot, lambda: app._active.question is not None)
                await pilot.press("1", "enter")
            assert await _wait(pilot, lambda: app.query(".undone")) and (tmp_path / "a.py").read_text() == "x = 1\n"
            said = _static_text(app.query_one(".undone"))
            assert said.startswith("↶ 파일 1개를 되돌렸습니다 · a.py\n  되돌리기 전의 파일: ") and "undone" in said and not app._notifications
            assert _footers(app) == ["  ↶ 되돌림 · 이 요청이 바꾼 파일은 전으로 돌아갔습니다"] and _conv_types(app)[-1] == "Static"         # below the answer, which claims the change
    session = Session(tmp_path, "s")
    asyncio.run(go(session, True))
    asyncio.run(go(Session.load(tmp_path, "s"), False))


def test_the_reasons_can_be_read_when_somebody_opens_them(tmp_path):
    async def go():
        app = _make_app(tmp_path, lambda *a, **kw: asyncio.sleep(0, _result(final="\n\n".join(f"답 {n}" for n in range(30)), verdict="pass", verify_detail="근거입니다. " * 80)))
        async with app.run_test(size=(80, 24)) as pilot:
            await _submit(pilot, "해줘")
            assert await _wait(pilot, _turn_done(app))
            end, talk = app.query_one(TurnEnd), app.query_one("#talk")
            for how in ("keys", "mouse"):
                await pilot.pause()
                await (pilot.press("tab", "enter") if how == "keys" else pilot.click(end))
                assert await _wait(pilot, lambda: end.region.height > 8 and talk.region.contains_region(end.region)), how
                end.action_turn()
                assert await _wait(pilot, lambda: end.region.height == 1)
    asyncio.run(go())


# --- reading further up ---

@pytest.mark.parametrize("how", ["ends", "fails"])
def test_a_reader_keeps_the_place_when_the_request_ends(tmp_path, how):
    go_on = []

    async def fake(task, ws, approver, on_token, on_phase, **kw):
        post = kw["extra_callbacks"][0]._post
        for n in range(3):
            post(ToolStart(str(n), "run_command", "테스트", "pytest"))
            post(ToolEnd(str(n), "exit_code=0\nok", name="run_command"))
        for n in range(60):
            on_token(f"{n} 번째 문단입니다.\n\n")
        while not go_on:
            await asyncio.sleep(0.02)
        if how == "fails":
            raise RuntimeError("boom")
        return _result(final="끝")

    async def go():
        app = _make_app(tmp_path, fake)
        async with app.run_test(size=(100, 30)) as pilot:
            conv, line = app._active.conv, app.query_one("#activity")
            await _submit(pilot, "길게")
            assert await _wait(pilot, lambda: conv.max_scroll_y > 100) and "Esc 두 번: 중단" in _static_text(line)
            await pilot.pause(0.3)
            await pilot.press("pageup", "pageup")
            await pilot.pause()
            seen = lambda: [_text for w in conv.query("MarkdownParagraph") if conv.region.contains_region(w.region) and (_text := _static_text(w))]
            before = seen()
            assert len(before) > 5 and "↓" in _static_text(line)
            go_on.append(True)
            assert await _wait(pilot, _turn_done(app))
            await pilot.pause(0.3)
            assert before[1] in seen() and f"↓ 아래에 새 글 · {'Ctrl+' * (how == 'fails')}End" in _static_text(line) and line.display           # the request has come back into the prompt, where End has a meaning
            await pilot.click(line)
            assert await _wait(pilot, lambda: conv.scroll_offset.y == conv.max_scroll_y and not line.display) and app.query(TurnEnd).last().region
    asyncio.run(go())


def test_tab_leads_up_from_the_newest_step_and_esc_back(tmp_path):
    async def fake(task, ws, approver, on_token, on_phase, **kw):
        post = kw["extra_callbacks"][0]._post
        for n in range(2):
            on_token(f"{n} 을 봅니다.")
            post(ToolStart(str(n), "read_file", f"{n}.py"))
            post(ToolEnd(str(n), "1| x", name="read_file"))
        on_token("봤습니다.")
        return _result(final="봤습니다.", verdict="pass", verify_detail="그렇다")

    async def go():
        app = _make_app(tmp_path, fake)
        async with app.run_test(size=(120, 40)) as pilot:
            await _submit(pilot, "봐줘")
            assert await _wait(pilot, _turn_done(app))
            prompt, at = app.query_one("#prompt"), lambda: type(app.focused).__name__
            stops = []
            for _ in range(5):
                await pilot.press("tab")
                stops.append(at())
            assert stops == ["TurnEnd", "WorkLine", "CollapsibleTitle", "CollapsibleTitle", "CollapsibleTitle"]          # there it ends
            await pilot.press("shift+tab", "shift+tab", "enter")
            assert at() == "WorkLine" and not app.query(ProcessGroup).first().display
            await pilot.press("shift+tab", "shift+tab")
            assert prompt.has_focus
            await pilot.press("shift+tab", "escape")
            assert prompt.has_focus and not app.query_one("#session_panel").has_class("-hidden")
            await pilot.click(app.query("Markdown").last())         # and a click on an answer takes no keys away
            assert prompt.has_focus
    asyncio.run(go())


# --- sessions ---

def _saved(tmp_path, id, name, left=False, turns=1):
    session = Session(tmp_path, id)
    session.title = name
    for n in range(turns):
        session.add_turn(f"{name} {n}", "" if left else "답", ended=fact("end_stopped") if left else None, left=left)
    session.save()
    return session


def test_what_was_left_unfinished_is_seen_until_somebody_goes_on(tmp_path):
    _saved(tmp_path, "whole", "끝난 일")
    _saved(tmp_path, "closed", "나눠서 할 일", left=True)
    killed = Session(tmp_path, "killed")
    killed.begin("설치해줘")

    async def go():
        app = _make_app(tmp_path, lambda *a, **kw: asyncio.sleep(0, _result(final="답")))
        async with app.run_test(size=(120, 40)) as pilot:
            rows = {id: _panel_row(app, n) for n, id in enumerate(_panel_ids(app))}
            assert rows["killed"] == "◌ 설치해줘\n  하던 일 남음 · 방금" and rows["closed"].startswith("◌ 나눠서 할 일\n  하던 일 남음 · ") and rows["whole"].startswith("○ 끝난 일\n  방금")
            said = [_static_text(w) for w in app.query_one(Welcome).query("Static")]
            assert said[0] == "koda " + __import__("koda").__version__ and "하던 일이 남아 있습니다" in said and [w for w in said if w.startswith("◌")] == ["◌ 설치해줘  방금", "◌ 나눠서 할 일  방금"] and not app._notifications
            await _submit(pilot, "/resume")
            assert await _wait(pilot, lambda: isinstance(app.screen, SessionPicker)) and "하던 일 남음" in str(app.screen.query_one("#session_list").get_option("closed").prompt)
            await pilot.press("escape")
            assert await _wait(pilot, lambda: len(app.screen_stack) == 1)
            await pilot.press("tab", "enter")
            assert await _wait(pilot, lambda: app._active_id == "closed" and app.query(TurnEnd))
            assert _footers(app)[-1] == '  ◌ 하던 일이 남아 있습니다\n    "계속해줘" 라고 하면 이어서 합니다' and app.query_one("#prompt").has_focus
            await _submit(pilot, "계속해줘")
            assert await _wait(pilot, lambda: len(app.runner.session.turns) == 2 and not app._active.busy)
            assert _panel_row(app, 0).startswith("○ 나눠서 할 일\n  방금")
    asyncio.run(go())


def test_the_first_screen_goes_with_the_first_request(tmp_path):
    async def go():
        app = _make_app(tmp_path, lambda *a, **kw: asyncio.sleep(0, _result(final="답")))
        async with app.run_test(size=(120, 40)) as pilot:
            assert "이렇게 시작해 보세요" in _static_text(app.query_one(".welcome-more"))
            await _submit(pilot, "안녕")
            assert await _wait(pilot, _turn_done(app)) and not app.query(".welcome-more") and app.query(Welcome)          # which koda, and where, may stay
    asyncio.run(go())


def test_an_answer_that_nobody_has_seen_is_marked(tmp_path):
    go_on = []

    async def fake(task, ws, approver, on_token, on_phase, **kw):
        while not go_on:
            await asyncio.sleep(0.02)
        return _result(final="답")

    async def go():
        app = _make_app(tmp_path, fake)
        async with app.run_test(size=(120, 40)) as pilot:
            first = app._active_id
            await _submit(pilot, "오래 걸리는 일")
            await _panel_key(pilot, "n")
            assert await _wait(pilot, lambda: app._active_id != first) and app.query_one("#prompt").has_focus and app.query_one("#sp_list").highlighted == _panel_ids(app).index(app._active_id)        # the colored row is where one is
            go_on.append(True)
            assert await _wait(pilot, lambda: "● 오래 걸리는 일\n  새 답변 · 방금" in [_panel_row(app, n) for n in range(2)])
            await pilot.press("ctrl+b")
            assert app.query_one("#sp_list").highlighted == _panel_ids(app).index(first)            # it is what somebody goes there for
            await pilot.press("enter")
            assert await _wait(pilot, lambda: app._active_id == first and _panel_row(app, _panel_ids(app).index(first)).startswith("○ "))
    asyncio.run(go())


def test_the_question_about_deleting_says_what_goes(tmp_path):
    _saved(tmp_path, "old1", "할 일 마감일", turns=3)

    async def go():
        app = _make_app(tmp_path, None)
        async with app.run_test(size=(120, 40)) as pilot:
            await pilot.press("ctrl+b", "down", "d")
            assert await _wait(pilot, lambda: app.query(Question))
            body = _static_text(app.query_one(".question-body"))
            assert body == "할 일 마감일\n요청 3개 · 방금\n\n이 대화를 지웁니다. 되돌릴 수 없습니다."
            await pilot.press("1", "enter")
            assert await _wait(pilot, lambda: _said(app, "세션을 지웠습니다: 할 일 마감일")) and Session.list_ids(tmp_path) == []
    asyncio.run(go())


# --- what koda asks about ---

def test_the_status_line_says_what_koda_does_not_ask_about_any_more(tmp_path):
    async def fake(task, ws, approver, on_token, on_phase, **kw):
        for tool, args in (("write_file", {"path": "a", "diff": ""}), ("run_command", {"command": "npm install left-pad"}), ("run_command", {"command": "touch y"})):
            await in_thread(approver, tool, args)
        return _result(final="끝")

    async def go():
        app = _make_app(tmp_path, fake)
        async with app.run_test(size=(140, 40)) as pilot:
            line = lambda: _static_text(app.query_one("#statusline"))
            assert " · 먼저 묻기" in line()
            await _submit(pilot, "해줘")
            for key, says in (("a", "묻지 않음: 파일 수정"), ("a", "묻지 않음: 파일 수정, 일부 명령"), ("s", "묻지 않음: 파일 수정, 모든 명령")):
                assert await _wait(pilot, lambda: app._active.question is not None)
                app._active.question._since = 0
                await pilot.press(key, "enter")
                assert await _wait(pilot, lambda: says in line()), (says, line())
    asyncio.run(go())


def test_the_status_line_is_made_anew_for_another_width(tmp_path):
    # It was fitted to the width in between, before the list of sessions had come up or gone, and stayed so.
    async def go():
        app = _make_app(tmp_path, None)
        app._model_name = "a-model-with-a-long-name"
        async with app.run_test(size=(140, 40)) as pilot:
            line = app.query_one("#statusline")
            whole = _static_text(line)
            assert "컨텍스트" in whole and "먼저 묻기" in whole
            for width in (34, 140, 80, 60, 120, 140):
                await pilot.resize_terminal(width, 40)
                assert await _wait(pilot, lambda: _static_text(line) == app._statusline_text().plain and cell_len(_static_text(line)) <= line.content_size.width), (width, _static_text(line))
            assert _static_text(line) == whole
    asyncio.run(go())


def test_a_page_of_a_list_that_has_just_come_up_does_not_end_koda(tmp_path):
    # Ctrl+P with PgUp right behind it did, because Textual had not laid out the list yet.
    from textual.widgets import OptionList

    async def go():
        app = _make_app(tmp_path, None)
        async with app.run_test(size=(120, 30)) as pilot:
            for opens, name, action in (("ctrl+b", "#sp_list", "page_{}"), ("ctrl+p", "CommandList", "command_list('page_{}')")):
                await pilot.press(opens)
                lst = app.screen.query_one(name, OptionList)
                assert await _wait(pilot, lambda: lst.option_count > 0)
                lst.highlighted = 0
                lst.display = False
                await pilot.pause()
                lst._line_cache.clear()
                for way in ("up", "down"):
                    await app.run_action(action.format(way), lst if opens == "ctrl+b" else app.screen)
                lst.display = True
                await pilot.press("pageup", "escape")
                await pilot.pause()
                assert app.is_running and app._exception is None
            with pytest.raises(KeyError):           # any other is a fault of koda
                app.action_breaks = lambda: {}["x"]
                await app.run_action("breaks", app)
    asyncio.run(go())


def test_a_step_that_stands_alone_opens_at_once(tmp_path):
    async def go():
        app = _make_app(tmp_path, None)
        async with app.run_test(size=(120, 30)) as pilot:
            for many in (1, 2):
                group = ProcessGroup()
                await app._active.conv.mount(group)
                for n in range(many):
                    await group.add(line := StepLine(f"명령 {n}", "run_command", command="ls"))
                    line.finish("exit_code=0\na.py", True)
                group.summarize()
                await pilot.pause()
                group.collapsed = False
                await pilot.pause()
                assert [line.collapsed for line in group.steps()] == [many > 1] * many
    asyncio.run(go())


def test_the_gauge_says_the_same_when_a_shortened_session_is_opened_again(tmp_path):
    from koda.transcript import SUMMARY
    session = Session(tmp_path, "s")
    session.add_turn("일", "답")
    session.save()
    session.transcript.user("일")
    session.transcript.add(SUMMARY, text="summary " * 3000, keep=1, ratio=2.0)
    sizes = []

    async def go():
        for made in (session, Session.load(tmp_path, "s")):
            app = _make_app(tmp_path, None, session=made)
            async with app.run_test(size=(120, 30)) as pilot:
                await pilot.pause()
                sizes.append(app._ctx_tokens(app._active))
                made.transcript.entries[-1].data["ratio"] = 1.0
                sizes.append(app._ctx_tokens(app._active))
    asyncio.run(go())
    assert sizes[0] == sizes[2] and abs(sizes[0] - 2 * sizes[1]) <= 1


# --- colors ---

@pytest.mark.parametrize("name", ["koda-dark", *BUILTIN_THEMES])
def test_words_can_be_read_in_every_theme(name):
    theme = KODA_DARK if name == "koda-dark" else BUILTIN_THEMES[name]
    variables = theme.to_color_system().generate() | theme.variables
    ours = variables | colors.for_texts(variables)
    if not colors.of_terminal(variables):
        for ground in ("background", "surface", "panel"):
            for text in ("foreground", "text-accent", "text-success", "text-warning", "text-error", "text-quiet", "markdown-h1-color"):
                assert colors.contrast(Color.parse(ours[text]), Color.parse(ours[ground])) >= 4.5, (text, ground)
        for text in ("foreground", "text-success", "text-error", "text-quiet"):         # and on the row that is chosen in a list, which can still be told from the others
            assert colors.contrast(Color.parse(ours[text]), Color.parse(ours["row"])) >= 4.2, text
        assert colors.contrast(Color.parse(ours["row"]), Color.parse(ours["panel"])) > 1.1
        assert colors.contrast(Color.parse(ours["footer-key-foreground"]), Color.parse(ours["footer-background"])) >= 4.5
        assert len({ours[text] for text in ("text-success", "text-warning", "text-error")}) == 3 or name in ("textual-light",)


def test_a_block_that_names_no_language_has_no_colors(tmp_path):
    from koda.tui.widgets import Markdown as Ours

    async def go():
        app = _make_app(tmp_path, None)
        async with app.run_test(size=(100, 30)) as pilot:
            both = Ours("```\n합계  336,150\n----------\n```\n\n```python\nx = 1\n```")
            await app._active.conv.mount(both)
            await pilot.pause()
            plain, code = both.query("MarkdownFence")
            assert plain.lexer == "text" and len(plain._highlighted_code.spans) <= 1 and code.lexer == "python" and isinstance(both, Markdown)
            piece = Ours('```json\n{"a": 1, ...}\n```')            # and what is left out of a piece of code is no error
            await app._active.conv.mount(piece)
            await pilot.pause()
            assert not any("error" in str(span.style) for span in piece.query_one("MarkdownFence")._highlighted_code.spans)
    asyncio.run(go())


def test_requests_the_session_has_not_kept_bring_no_other_back_twice(tmp_path, monkeypatch):
    # They stand on the screen, and were counted as if the session had them.
    monkeypatch.setattr(A, "_ON_SCREEN", 4)

    async def fake(task, ws, approver, on_token, on_phase, **kw):
        return _result(final="", empty_final=True, tool_calls=0) if "빈" in task else _result(final=f"답 {task}")

    async def go():
        app = _make_app(tmp_path, fake)
        async with app.run_test(size=(100, 30)) as pilot:
            asked = [f"빈 {n}" for n in range(3)] + [f"질문 {n}" for n in range(7)] + ["빈 3", "질문 7"]
            for n, task in enumerate(asked):
                await _submit(pilot, task)
                assert await _wait(pilot, lambda: len(app.query(TurnEnd)) and not app._active.busy and (not app._active.session.turns or app._active.session.turns[-1]["task"] != "")), task
            conv = app._active.conv
            shown = lambda: [str(w.content) for w in conv.query(".user-turn")]
            assert shown() == ["질문 4", "질문 5", "질문 6", "빈 3", "질문 7"] and "앞의 요청 4개" in _static_text(conv.query_one(".older"))
            app.query_one(".older").action_bring()
            assert await _wait(pilot, lambda: len(shown()) == 9)
            assert shown() == [f"질문 {n}" for n in range(7)] + ["빈 3", "질문 7"] and not conv.query(".older")
    asyncio.run(go())


def test_a_key_that_a_service_repeats_is_kept_nowhere(tmp_path):
    key = "sk-" + "proj-" + "Ab1Cd2Ef3Gh4Ij5Kl6Mn7Op8Qr9St0Uv"

    async def fake(task, ws, approver, on_token, on_phase, **kw):
        kw["tool_log"].on_tool_start({"name": "run_command"}, "", run_id="r", inputs={"command": "ls"})
        kw["tool_log"].on_tool_end("exit_code=0", run_id="r")
        raise RuntimeError(f"Incorrect API key provided: {key}")

    async def go():
        app = _make_app(tmp_path, fake)
        async with app.run_test(size=(100, 30)) as pilot:
            await _submit(pilot, "해줘")
            assert await _wait(pilot, _turn_done(app))
            assert "Incorrect API key" in _footers(app)[-1] and key not in _footers(app)[-1] and key not in str(app._active.session.turns)
    asyncio.run(go())


def test_a_long_line_of_code_is_seen_whole(tmp_path):
    from koda.tui.widgets import Markdown as Ours

    async def go():
        app = _make_app(tmp_path, None)
        async with app.run_test(size=(60, 30)) as pilot:
            command = "python3 linkcheck.py --json docs README.md | python3 -m json.tool > report.json && cat report.json"
            await app._active.conv.mount(Ours(f"이렇게 합니다.\n\n```sh\n{command}\n```\n\n- 목록 안에서도\n\n  ```\n  {command}\n  ```"))
            await pilot.pause()
            assert " ".join(_drawn(app).split()).count(command) == 2, _drawn(app)
    asyncio.run(go())


@pytest.mark.parametrize("text, width, lines", [
    ("return [b for b in broken_links(folder)]", 24, ["return [b for b in ", "broken_links(folder)]"]),
    ("x = " + "a" * 30, 20, ["x = " + "a" * 16, "a" * 14]),           # a word that would leave half of the line empty is cut
    ("이름을 바꾸었습니다 다시", 13, ["이름을 바꾸었", "습니다 다시"]), ("\tif a:\tb", 8, ["    if a", ":   b"]), ("", 8, [""])])
def test_a_changed_line_is_folded_between_its_words(text, width, lines):
    folded = [*_folded(Row(1, "+", text), width)]
    assert [_seen(line) for line in folded] == lines and [cell_len(_seen(line)) for line in folded] == [line.cells for line in folded]


def _seen(line) -> str:
    return "".join(" " * line.tabs[at] if at in line.tabs else line.row.text[at] for at in range(line.start, line.end))


@pytest.mark.parametrize("seed", range(4))
def test_no_letter_of_a_changed_line_is_lost_at_any_width(seed):
    dice = random.Random(seed)
    for _ in range(150):
        text = "".join(dice.choices(["⚠️", "✔️", "1️⃣", "👨‍👩‍👧", "🇰🇷", "e\u0301", "가", "漢", "\t", " ", "a", "b_c", "."], k=dice.randrange(40)))
        width = dice.randrange(8, 40)
        folded = [*_folded(Row(1, "+", text), width)]
        assert "".join(text[line.start:line.end] for line in folded) == text and all(cell_len(_seen(line)) == line.cells <= width for line in folded), (text, width)


@pytest.mark.parametrize("width, title", [(140, "⏺ 수정 · services/billing/InvoiceController.java  +1  -1"), (54, "⏺ 수정 · …s/billing/InvoiceController.java  +1  -1"), (34, "⏺ 수정 · …troller.java  +1  -1")])
def test_the_title_of_a_change_ends_with_the_name_of_the_file_and_the_numbers(tmp_path, width, title):
    async def go():
        app = _make_app(tmp_path, None)
        async with app.run_test(size=(width, 24)) as pilot:
            block = DiffBlock("edit_file", "services/billing/InvoiceController.java", unified("a\n", "b\n"))
            await app._active.conv.mount(block)
            assert await _wait(pilot, lambda: "".join(part.text for part in block.render_line(0)).rstrip() == title), "".join(part.text for part in block.render_line(0))
    asyncio.run(go())


def _highlighted(widget, y: int) -> bool:
    """Whether a part of the line is, and its letters can still be seen."""
    ground = widget.screen.get_component_rich_style("screen--selection").bgcolor
    letters = [part.style.color for part in widget.render_line(y) if part.text.strip() and part.style and part.style.bgcolor == ground]
    return bool(letters) and ground not in letters


def test_the_mouse_takes_code_out_of_a_change_as_it_stands_in_the_file(tmp_path):
    copied = []

    async def go():
        app = _make_app(tmp_path, None)
        app.copy_to_clipboard = copied.append
        async with app.run_test(size=(100, 30)) as pilot:
            before = "def f(a):\n\treturn int(a)\n\n\ndef g():\n    pass\n"
            block = DiffBlock("edit_file", "a.py", unified(before, before.replace("int(a)", "int(a.strip())  # " + "빈칸을 먼저 뗀다 " * 6).replace("    pass", "    x = 1\n    return x")))
            await app._active.conv.mount(block)
            await pilot.pause()
            rows = lambda: ["".join(s.text for s in block.render_line(y)).rstrip() for y in range(block.size.height)]

            async def drag(first, last):
                at = lambda part: next((2 + cell_len(row[:x]), y) for y, row in enumerate(rows()) for x in [row.find(part)] if x >= 0)
                (x1, y1), (x2, y2) = at(first), at(last)
                await pilot.mouse_down(block, offset=(x1, y1))
                await pilot.hover(block, offset=(x2 + len(last) - 1, y2))
                await pilot.pause(0.05)
                highlighted = _highlighted(block, y1)
                await pilot.mouse_up(block, offset=(x2 + len(last) - 1, y2))
                await pilot.pause(0.05)
                app.screen.clear_selection()
                assert highlighted
                return copied[-1]
            long = "\treturn int(a.strip())  # " + "빈칸을 먼저 뗀다 " * 6
            assert await drag("x = 1", "return x") == "x = 1\n    return x"          # code to use, with no number and no sign in it
            assert await drag("2 +", " 3") == long          # whole, although it stands in two lines of the window
            assert await drag("1   def", "def g") == f"  def f(a):\n- \treturn int(a)\n+ {long}\n  \n  \n  def g"          # here it says which line is which
            assert (await drag("수정", "a.py")).startswith("수정 · a.py")
            assert block._whole and rows()[0].startswith("⏺ 수정 · a.py  +3  -2")
    asyncio.run(go())


@pytest.mark.parametrize("turn, copied", [
    ({"why": "404: model 'x' does not exist, see https://example.com/errors/404", "ended": ["end_failed", {"error": "NotFoundError"}]}, "✗ 실패\n404: model 'x' does not exist, see https://example.com/errors/404"),
    ({"answer": "답", "verdict": "fail", "why": "12번째 줄이 다르다\n둘째 이유\n셋째 이유"}, "✗ 검증을 통과하지 못함\n12번째 줄이 다르다\n둘째 이유\n셋째 이유"),
    ({"answer": "답", "verdict": "pass", "why": "테스트가 지나간다"}, "✓ 완료 · 검증 통과")])           # what is folded away is not copied unseen
def test_the_end_of_a_request_can_be_copied(tmp_path, turn, copied):
    taken = []

    async def go():
        app = _make_app(tmp_path, None)
        app.copy_to_clipboard = taken.append
        async with app.run_test(size=(60, 30)) as pilot:
            await app._active.conv.mount(end := TurnEnd({"task": "해줘", "answer": "", **turn}))
            await pilot.pause()
            await pilot.mouse_down(end, offset=(4, 0))
            await pilot.hover(end, offset=(9, 0))
            await pilot.pause(0.05)
            assert _highlighted(end, 0)
            await pilot.mouse_up(end, offset=(9, 0))
            await pilot.pause(0.05)
            assert not end._whole
    asyncio.run(go())
    assert taken == [copied]


@pytest.mark.parametrize("how", ["page", "click"])
def test_older_requests_come_back_when_somebody_wants_to_read_them(tmp_path, monkeypatch, how):
    monkeypatch.setattr(A, "_ON_SCREEN", 4)
    monkeypatch.setattr(A, "_AT_ONCE", 5)

    async def go():
        saved = Session(tmp_path, "long")
        for i in range(12):
            saved.add_turn(f"질문 {i}", f"답 {i}\n\n둘째 문단 {i}")
        saved.save()
        app = _make_app(tmp_path, lambda *a, **kw: asyncio.sleep(0, _result(final="답")), session=saved)
        async with app.run_test(size=(100, 20)) as pilot:
            conv = app._active.conv
            asked = lambda: [str(w.content) for w in conv.query(".user-turn")]
            assert await _wait(pilot, lambda: len(asked()) == 4) and "앞의 요청 8개" in _static_text(conv.query_one(".older"))
            for left, newest in ((3, 7), (0, 2)):
                for _ in range(12):
                    if conv.scroll_offset.y == 0:
                        break
                    await pilot.press("pageup")
                    await pilot.pause()
                await (pilot.press("pageup") if how == "page" else pilot.click(".older"))
                assert await _wait(pilot, lambda: len(asked()) == 12 - left and conv.scroll_offset.y > 0)
                await pilot.pause()
                assert asked() == [f"질문 {i}" for i in range(left, 12)] and len(conv.query(".older")) == bool(left) and app.query_one("#prompt").has_focus
                seen = _drawn(app)
                assert f"둘째 문단 {newest}" in seen and f"질문 {newest + 1}" not in seen, seen           # reading goes on where it was
            await _submit(pilot, "새 질문")
            assert await _wait(pilot, _turn_done(app)) and len(asked()) <= 5 and len(app._older(app._active)) >= 8 and conv.scroll_offset.y == conv.max_scroll_y
    asyncio.run(go())


def test_the_name_of_a_file_is_no_address(tmp_path):
    from koda.tui.widgets import Markdown as Ours

    async def go():
        app = _make_app(tmp_path, None)
        async with app.run_test(size=(100, 30)) as pilot:
            text = Ours("store.py 와 report.sh 를 고쳤습니다. 문서는 https://example.com/a 와 [여기](https://example.com/b) 에 있습니다.")
            await app._active.conv.mount(text)
            await pilot.pause()
            links = [span.style for span in text.query("MarkdownParagraph").first()._content.spans if "link" in str(span.style) or getattr(span.style, "meta", None)]
            assert len(links) == 2 and all("example.com" in str(getattr(style, "meta", style)) for style in links)
    asyncio.run(go())


def test_in_a_narrow_window_the_list_goes_when_it_has_been_used(tmp_path):
    _saved(tmp_path, "old1", "지난 일")

    async def go():
        app = _make_app(tmp_path, lambda *a, **kw: asyncio.sleep(0, _result(final="답")))
        async with app.run_test(size=(80, 24)) as pilot:
            panel, prompt = app.query_one("#session_panel"), app.query_one("#prompt")
            assert panel.has_class("-hidden")
            for keys in (["escape"], ["down", "enter"], ["n"]):
                await pilot.press("ctrl+b")
                assert await _wait(pilot, lambda: not panel.has_class("-hidden") and app.query_one("#sp_list").has_focus)
                await pilot.press(*keys)
                assert await _wait(pilot, lambda: panel.has_class("-hidden") and prompt.has_focus), keys
            assert app._active_id != "old1"
            await pilot.resize_terminal(120, 30)
            assert await _wait(pilot, lambda: not panel.has_class("-hidden"))
            await pilot.press("ctrl+b", "escape")           # and in a wide one it stays
            assert not panel.has_class("-hidden") and prompt.has_focus
    asyncio.run(go())


def test_the_time_of_a_session_is_that_of_its_last_answer(tmp_path):
    old = _saved(tmp_path, "old1", "지난 일")
    old.updated_at = time.time() - 3 * 3600
    old.save()
    assert abs(Session.summaries(tmp_path)[0]["updated"] - old.updated_at) < 1 and not Session.summaries(tmp_path)[0]["left"]


@pytest.mark.parametrize("size", [(80, 24), (120, 40)])
def test_a_window_can_be_read_to_its_end(tmp_path, size):
    for n in range(40):
        _saved(tmp_path, f"s{n}", f"일 {n}")

    async def go():
        app = _make_app(tmp_path, None)
        async with app.run_test(size=size) as pilot:
            for command, part, last in (("/help", "#info_scroll", "Ctrl+Q"), ("/resume", "#session_list", "요청 1개")):
                await _submit(pilot, command)
                assert await _wait(pilot, lambda: len(app.screen_stack) == 2 and app.screen.query_one(part).region)
                await pilot.press("end")
                await pilot.pause()
                inside = app.screen.query_one(part).region
                rows = ["".join(s.text for s in strip) for strip in app.screen._compositor.render_strips()]
                assert app.screen.query_one("Vertical").content_region.contains_region(inside) and last in "".join(rows[inside.bottom - 3:inside.bottom]), rows
                await pilot.press("escape")
                assert await _wait(pilot, lambda: len(app.screen_stack) == 1)
    asyncio.run(go())


def test_what_koda_remembers_is_shown_letter_by_letter(tmp_path):
    notes = ["버전은 src/__init__.py 에만 적는다", "버튼은 <Button> 컴포넌트를 쓰고 <div> 로 만들지 않는다", "빌드는 `make all` 로, *.log 는 빼고 [여기](x) 를 본다"]

    async def go():
        app = _make_app(tmp_path, None)
        async with app.run_test(size=(120, 40)) as pilot:
            for note in notes:
                app._memory.remember(note, "project")
            await _submit(pilot, "/memory")
            assert await _wait(pilot, lambda: len(app.screen_stack) == 2)
            shown = _static_text(app.screen.query_one("#info_body"))
            assert all(note in shown for note in notes) and "#" not in shown and "이 프로젝트" in shown
    asyncio.run(go())


def test_the_way_to_the_end_is_named_while_there_is_one(tmp_path):
    async def go():
        app = _make_app(tmp_path, None)
        async with app.run_test(size=(100, 24)) as pilot:
            line, prompt = app.query_one("#activity"), app.query_one("#prompt")
            block = DiffBlock("write_file", "a.py", unified("", "x\n" * 60), whole=False)
            await app._active.conv.mount(block)
            await pilot.pause()
            await pilot.click(block, offset=(3, 0))
            await pilot.press("home")
            assert await _wait(pilot, lambda: "맨 아래로 · End" in _static_text(line))
            prompt.focus()
            await pilot.press("a")
            assert await _wait(pilot, lambda: "맨 아래로 · Ctrl+End" in _static_text(line))
            await pilot.press("backspace")
            assert await _wait(pilot, lambda: "맨 아래로 · End" in _static_text(line))
            await pilot.click(block, offset=(3, 0))         # folded again, and all of it can be seen
            assert await _wait(pilot, lambda: not line.display)
    asyncio.run(go())


def test_a_command_from_the_list_does_not_swallow_what_was_being_written(tmp_path):
    async def go():
        app = _make_app(tmp_path, None)
        async with app.run_test(size=(100, 24)) as pilot:
            prompt = app.query_one("#prompt")
            for command, words in (("/rename", "새 이름"), ("/remember", "pnpm 을 쓴다"), ("/rename", "")):
                prompt.text = "로그인 화면을"
                app.takes(command)
                assert prompt.text == f"{command} " and prompt.has_focus
                prompt.insert(words)
                await pilot.press("enter") if words else [await pilot.press("backspace") for _ in f"{command} "]
                assert await _wait(pilot, lambda: prompt.text == "로그인 화면을"), command
            assert app._active.session.title == "새 이름" and app._memory.items("project") == ["pnpm 을 쓴다"]
    asyncio.run(go())


def test_what_the_agent_has_noted_is_told_at_the_end_and_over_no_card(tmp_path):
    async def fake(task, ws, approver, on_token, on_phase, **kw):
        on_phase("memory:node 가 없다")
        await in_thread(approver, "edit_file", {"path": "a.py", "diff": unified("", "x\n" * 40)})
        return _result(final="끝")

    async def go():
        app = _make_app(tmp_path, fake)
        async with app.run_test(size=(100, 24)) as pilot:
            await _submit(pilot, "해줘")
            assert await _wait(pilot, lambda: app._active.question is not None)
            await pilot.pause(0.1)
            assert not app._notifications
            await pilot.press("escape")
            assert await _wait(pilot, _turn_done(app)) and [n.message for n in app._notifications] == ["node 가 없다"]
    asyncio.run(go())


@pytest.mark.parametrize("width, line", [
    (140, "▸ ⏺ 명령 · 바꾼 뒤에 전체 테스트를 다시 돌려 확인하기  ⎿ exit_code=1 · 3 failed, 21 passed · 0s"),
    (90, "▸ ⏺ 명령 · 바꾼 뒤에 전체 테스트를 다시 돌려…  ⎿ exit_code=1 · 3 failed, 21 passed · 0s"),
    (40, "▸ ⏺ 명령 · 바…  ⎿ exit_code=1 · 3 fai…")])
def test_a_line_that_is_too_long_still_says_how_it_ended(tmp_path, width, line):
    async def fake(task, ws, approver, on_token, on_phase, **kw):
        post = kw["extra_callbacks"][0]._post
        await in_thread(approver, "run_command", {"command": "python3 -m pytest -q 2>/dev/null && ./publish.sh --all --verbose"})
        post(ToolStart("1", "run_command", "바꾼 뒤에 전체 테스트를 다시 돌려 확인하기", "pytest -q"))
        post(ToolEnd("1", "exit_code=1\n.....\n3 failed, 21 passed", name="run_command"))
        return _result(final="끝")

    async def go():
        app = _make_app(tmp_path, fake)
        async with app.run_test(size=(width, 34)) as pilot:
            await _submit(pilot, "해줘")
            assert await _wait(pilot, lambda: app._active.question is not None)
            await pilot.press("escape")
            assert await _wait(pilot, _turn_done(app))
            await pilot.pause(0.1)
            refused, ran = [row for row in _drawn(app).splitlines() if "⎿" in row]
            assert refused.rstrip().endswith("⎿ 실행하지 않음") and ran.strip().startswith(line), (refused, ran)
    asyncio.run(go())


def test_a_notice_that_is_about_something_else_lies_on_no_card(tmp_path, monkeypatch):
    monkeypatch.setattr(A, "_BETWEEN_CARDS_S", 0.4)

    async def fake(task, ws, approver, on_token, on_phase, **kw):
        for n in range(3):
            await in_thread(approver, "run_command", {"command": f"touch {n}"})
            await asyncio.sleep(0.1 if n == 0 else 0.7)
        return _result(final="끝")

    async def go():
        app = _make_app(tmp_path, fake)
        async with app.run_test(size=(100, 24)) as pilot:
            told = lambda: [n.message for n in app._notifications]
            card = lambda: app._active.question is not None and app._active.question.request.args["command"]
            await _submit(pilot, "묻는 일")
            assert await _wait(pilot, lambda: card() == "touch 0")
            app._tell_beside("다른 세션이 끝났습니다")
            app.notify("서버에 연결하지 못했습니다", severity="warning")
            await pilot.pause(0.1)
            assert told() == ["서버에 연결하지 못했습니다"]          # that may be about what stands there
            for n in (1, 2):
                await pilot.press("escape")         # the next card comes at once, and the one behind it when the notices stand there already
                assert await _wait(pilot, lambda: card() == f"touch {n}")
                await pilot.pause(0.1)
                assert told() == []
            await pilot.press("escape")
            assert await _wait(pilot, lambda: sorted(told()) == ["다른 세션이 끝났습니다", "서버에 연결하지 못했습니다"])
    asyncio.run(go())


@pytest.mark.parametrize("line, width, seen", [
    ("⏺ Edit · packages/frontend/src/components/schedule/ScheduleEditor.tsx  ⎿ failed · the place to change was not found", 78, "⏺ Edit · …ule/ScheduleEditor.tsx  ⎿ failed · the place to change was not found"),
    ("⏺ 명령 · 테스트 전부 돌리기 a/b  ⎿ exit_code=0 · 21 passed", 40, "⏺ 명령 · 테스트…  ⎿ exit_code=0 · 21 passed"),
    ("⏺ 읽기 · a.py  ⎿ 12줄", 40, "⏺ 읽기 · a.py  ⎿ 12줄"), ("⏺ 읽기 · 끝이 없는 긴 이름의 무엇", 20, "⏺ 읽기 · 끝이 없는 긴 이름의 무엇")])
def test_of_a_path_the_folders_give_way(line, width, seen):
    assert _with_its_end(Content(line), width).plain == seen


@pytest.mark.parametrize("width, number", [(120, True), (80, False), (60, False)])
def test_each_session_has_one_line_in_the_list(tmp_path, width, number):
    names = ["README.md 를 다시 쓰기", "한 줄짜리 셸 명령을 하나만 주고 그것이 무엇을 하는지 설명도 함께 해줘", "짧다"]
    for n, name in enumerate(names):
        _saved(tmp_path, f"id{n}", name, left=n == 2)

    async def go():
        app = _make_app(tmp_path, None)
        async with app.run_test(size=(width, 24)) as pilot:
            await _submit(pilot, "/resume")
            assert await _wait(pilot, lambda: isinstance(app.screen, SessionPicker))
            await pilot.pause(0.1)
            rows = ["".join(s.text for s in strip) for strip in app.screen._compositor.render_strips()]
            told = [row for row in rows if "요청 1개" in row]
            assert len(told) == 3 and len({cell_len(row[:row.index("방금")]) for row in told}) == 1 and ("id0" in "".join(told)) is number, told
            assert any("하던 일 남음" in row and "짧다" in row for row in told) and sum("…" in row for row in told) == (width == 60 or width == 80)
    asyncio.run(go())
