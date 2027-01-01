"""Turns that are over, drawn from the log of their session. What they show has to be what the screen showed when they were played."""
from __future__ import annotations

import asyncio

import pytest

pytest.importorskip("textual")

from harness import PNG, calls, says
from langchain_core.messages import ToolMessage
from test_tui import _make_app, _result, _static_text, _submit, _turn_done, _wait
from textual.containers import VerticalScroll
from textual.widgets import Static

from koda.artifacts import ArtifactStore
from koda.facts import fact, stored
from koda.prompts import section
from koda.session import Session
from koda.tui import app as A
from koda.tui.model import ToolEnd, ToolStart
from koda.tui.past import way_of
from koda.tui.pictures import Pictures
from koda.tui.widgets import DiffBlock, Markdown, ProcessGroup, StepLine, WorkLine


class Played:
    """The log of one request, with a call and its result per line."""

    def __init__(self, root, task="고쳐줘"):
        self.session = Session(root)
        self.log = self.session.transcript
        self.turn = {"task": task, "request": self.log.user(task).n}
        self.files = ArtifactStore(self.session.root, self.session.id)

    def did(self, name, output, words="", id="call-0", ok=True, pictures=(), fate="", diff="", **args):
        """The ids count from 0 in every reply, as with some servers."""
        reply = calls((name, args), text=words)
        reply.tool_calls[0]["id"] = id
        self.log.ai(reply)
        kwargs = {**({"pictures": [str(p) for p in pictures]} if pictures else {}), **({"fate": fate} if fate else {}), **({"diff": diff} if diff else {})}
        self.log.tool(ToolMessage(output, tool_call_id=id, name=name, status="success" if ok else "error", additional_kwargs=kwargs))
        return self

    def way(self):
        self.log.ai(says("다 했다"))
        self.log.end()
        return way_of(self.session, self.turn)

    def shows(self) -> list[str]:
        name = {Markdown: lambda w: w._initial_markdown, ProcessGroup: lambda w: str(w.title), Pictures: lambda w: [p.stem for p in w._first], WorkLine: lambda w: w._says}
        return [name.get(type(w), lambda w: type(w).__name__)(w) for w in self.way().widgets]


def test_a_result_belongs_to_the_call_of_its_own_reply(tmp_path):
    played = Played(tmp_path).did("run_command", "exit_code=1\n1 failed", command="pytest").did("todo_write", "List updated: 1/2", todos=[])
    for name in ("a.py", "none.py", "c.py"):
        played.did("read_file", "1| x", ok=name != "none.py", path=name)
    group, = played.way().widgets
    command, looks = group.steps()
    assert str(group.title) == "명령 1 · 읽기 3 · 실패 2 · 0s" and "exit_code=1 · 1 failed" in str(command.title) and "a.py, none.py, c.py" in str(looks.title)


@pytest.mark.parametrize("name, text, ok, failures", [
    ("run_command", "exit_code=1", True, 1),
    ("job", "exit_code=-9\n[job 1: test] 5 s\npartial", True, 1),
    ("run_readonly_command", "exit_code=-9 (koda: this command was started before the edits above)\npartial", True, 1),
    ("run_command", "exit_code=0\nexit_code=1", True, 0),
    ("run_command", "exit_code=1other", True, 0),
    ("run_command", "exit_code=0", False, 1),
    ("mcp__docs__look", "exit_code=1\nreturned as data", True, 0),
    ("read_file", "exit_code=1\nreturned as data", True, 0),
])
def test_live_and_replayed_steps_agree_on_command_failures(tmp_path, name, text, ok, failures):
    live = StepLine("Test", name)
    live.finish(text, ok)
    group, = Played(tmp_path).did(name, text, command="check", ok=ok).did("run_command", "exit_code=0", command="true").way().widgets
    replay, _ = group.steps()
    assert live.failures == replay.failures == failures
    assert ("실패 1" in str(group.title)) == bool(failures)
    if name.startswith("mcp__"):
        assert "exit_code=1" in str(live.title) and "returned as data" not in str(live.title)


def test_a_past_start_is_no_proof_that_the_job_is_alive(tmp_path):
    started = section("command", "started", job=1, pid=2, until=section("command", "until_koda_ends"))
    group, = Played(tmp_path).did("run_command", started, command="server").way().widgets
    step, = group.steps()
    assert "당시 백그라운드에서 실행 중" in str(step.title)


def test_calls_that_never_ran_are_no_failures(tmp_path):
    played = Played(tmp_path).did("run_command", "Error: (koda: The user did not approve running 'run_command'.)", "만듭니다.", ok=False, fate="never", command="touch a").did("read_file", "1| x", "읽습니다.", path="a.py")
    assert played.shows() == ["만듭니다.", "읽습니다.", "⏺ 탐색 · 읽기 a.py · 0s", "작업 과정 · 읽기 1"]


def test_what_the_person_did_not_let_run_can_still_be_seen(tmp_path):
    played = Played(tmp_path).did("run_command", "Error: (koda: The user did not approve running 'run_command'.)", "설치합니다.", ok=False, fate="declined", command="npm install", description="설치").did("edit_file", "Error", ok=False, fate="declined", path="a.py", old="1", new="2")
    first, *lines = played.way().widgets
    assert [_static_text(line) for line in lines] == ["⊘ 명령 · npm install  ⎿ 실행하지 않음", "⊘ 수정 · a.py  ⎿ 바꾸지 않음"]


def test_a_call_that_was_cut_off_says_so_and_its_time_counts_for_nothing(tmp_path):
    # koda was killed in the middle of it, and somebody went on the next day.
    played = Played(tmp_path).did("run_command", "exit_code=0", "먼저 이것.", command="ls")
    reply = calls(("run_command", {"command": "make"}))
    played.log.ai(reply)
    played.log.close_calls()
    played.log.entries[-1].at += 15 * 3600
    played.log.note("stopped", "(koda: koda was closed in the middle of the request above.)")
    assert played.shows() == ["먼저 이것.", "명령 2 · 실패 1 · 0s", "작업 과정 · 명령 2 · 실패 1"]
    group = way_of(played.session, played.turn).widgets[1]
    assert ["(중단됨)" in str(step.title) for step in group.steps()] == [False, True]


def test_the_time_of_a_call_cut_off_counts_for_nothing_in_a_log_of_03_either(tmp_path):
    played = Played(tmp_path).did("run_command", "", "돌립니다.", ok=False, command="make")
    # koda 0.3 has told it by these words alone, so they stand in its logs whatever koda writes today.
    played.log.entries[-1].data["content"] = "오류: (koda: 이 호출이 끝나기 전에 koda 가 멈췄다. 어디까지 됐는지 모르니 필요하면 지금 상태를 확인하라.)"
    played.log.entries[-1].at += 15 * 3600
    _, group, line = way_of(played.session, played.turn).widgets
    assert "(중단됨)" in str(group.title) and line._says == "작업 과정 · 명령 1 · 실패 1"


def test_a_call_that_never_began_is_no_work(tmp_path):
    # Stopped at the card for the first of two calls.
    played = Played(tmp_path).did("read_file", "1| x", "읽습니다.", path="a.py")
    played.log.ai(calls(("delete_path", {"path": "b.py"}), ("run_command", {"command": "touch c"}), text="지웁니다."))
    played.log.close_calls(begun=set())
    played.log.note("stopped", "(koda: The request above stopped before it was finished.)")
    assert way_of(played.session, played.turn).widgets[-1]._says == "작업 과정 · 읽기 1"
    assert [("The call was not run" in m.text) for m in played.log.view() if m.type == "tool"] == [False, True, True]


def test_a_request_koda_was_left_in_shows_what_was_done_and_said(tmp_path):
    played = Played(tmp_path)
    played.session.turns.append({"at": 0, "task": "고쳐줘"})            # it has begun and has no end
    played.did("edit_file", "Edited: a.py", "먼저 고칩니다.", path="a.py")
    played.log.user("README 도 고쳐줘")
    shown = way_of(played.session, played.session.turns[-1]).widgets
    assert [type(w).__name__ for w in shown] == ["Markdown", "ProcessGroup", "Static", "WorkLine"] and "README" in str(shown[2].render())


def test_a_log_that_has_lost_its_end_gives_no_answer_to_another_question(tmp_path):
    played = Played(tmp_path, "이제 B 를 알려줘").did("read_file", "1| b", "b 를 봅니다.", path="b.py")
    assert way_of(played.session, {"task": "A 를 고쳐줘", "request": 0})[:2] == ("A 를 고쳐줘", []) and way_of(played.session, {"task": "x", "request": 99}).widgets == []


def test_a_remark_that_was_cut_by_the_output_limit_is_whole(tmp_path):
    played = Played(tmp_path)
    played.log.ai(says("이것은 돌려보낸 답이다."))
    played.log.note("no_work", "(koda: You have answered this request without using a single tool.)")
    played.log.ai(says("설정은 세 곳에 있고, 읽히는 것은"))
    played.log.note("cut", "(koda: The answer was cut off at the output limit.)")
    assert played.did("edit_file", "Edited: a.py:1", " 첫째뿐입니다.", path="a.py").shows()[0] == "설정은 세 곳에 있고, 읽히는 것은 첫째뿐입니다."


def test_an_answer_the_verifier_has_objected_to_stays_and_what_was_missing_stands_below_it(tmp_path):
    played = Played(tmp_path).did("edit_file", "Edited: a.py:1", "고칩니다.", path="a.py")
    played.log.ai(says("날짜를 저장합니다."))
    played.log.note("verify", "(koda: The verification step did not accept this work as complete.)", why=stored(fact("verdict_missing", missing="화면의 날짜 칸", reasoning="저장만 한다.")))
    played.log.ai(says("칸도"))
    played.log.note("cut", "(koda: The answer was cut off at the output limit.)")
    way = played.did("edit_file", "Edited: a.py:2", " 만듭니다.", path="a.py").way().widgets
    shown = [w._initial_markdown if isinstance(w, Markdown) else _static_text(w) if isinstance(w, Static) else type(w).__name__ for w in way]
    assert shown == ["고칩니다.", "ProcessGroup", "날짜를 저장합니다.", "↻ 검증에서 걸려 이어서 고칩니다 · 빠진 것: 화면의 날짜 칸", "칸도 만듭니다.", "ProcessGroup", "▾ 작업 과정 · 수정 2"]


def test_the_time_of_a_command_does_not_count_how_long_it_waited_for_a_yes(tmp_path):
    played = Played(tmp_path).did("run_command", "exit_code=0\nOK", "돌립니다.", command="make")
    for entry in played.log.entries[-1:]:
        entry.at += 40
    assert played.way().widgets[1].title.plain.endswith("· 40s")           # a log of an older koda does not know
    played.log.entries[-3].data["took"] = 1.2
    assert played.log.entries[-3].kind == "tool" and way_of(played.session, played.turn).widgets[1].title.plain.endswith("· 1s")


def test_a_key_in_a_command_stays_masked(tmp_path):
    key = "sk-" + "proj-" + "Ab1Cd2Ef3Gh4Ij5Kl6Mn7Op8Qr9St0Uv"
    group = Played(tmp_path).did("run_command", "exit_code=0", command=f"echo OPENAI_API_KEY={key} | wc -c").way().widgets[0]
    assert key not in str(group.title) and all(key not in str(step._command) + str(step._body.content) for step in group.steps())


def test_a_picture_is_shown_when_it_looks_different(tmp_path):
    played = Played(tmp_path)
    light, dark = played.files.picture(PNG + b"light", "home"), played.files.picture(PNG + b"dark", "home")
    for words, picture in (("밝게.", light), ("다시.", light), ("어둡게.", dark), ("되돌림.", light)):
        played.did("render_page", "Rendered", words, pictures=[picture], target="a.html")
    assert [w for w in played.shows() if isinstance(w, list)] == [["home"]] * 3


def test_a_question_of_the_agent_stands_in_front_of_its_answer(tmp_path):
    played = Played(tmp_path).did("ask_user", "The user has answered", question="어디에 저장할까요?", options=[])
    played.log.user("어디에 저장할까요?\n→ SQLite")
    played.did("ask_user", "The user has passed the question over without an answer", question="이름은?", options=[])
    assert played.did("write_file", "Created: db.py", path="db.py").shows()[:4] == ["Static", "이름은?", "Static", "⏺ 쓰기 · db.py  ⎿ 됨 · 0s"]


def test_a_question_that_was_open_when_koda_was_closed_was_not_skipped(tmp_path):
    played = Played(tmp_path).did("ask_user", "", "봅니다.", ok=False, fate="cut", question="어디에 저장할까요?", options=[])
    assert played.shows() == ["봅니다.", "어디에 저장할까요?"]


def test_changes_alone_have_no_line_that_folds_nothing(tmp_path):
    played = Played(tmp_path)
    for name in ("a.py", "b.py"):
        played.did("edit_file", f"Edited: {name}:1 (+1/-1)", diff="@@ -1 +1 @@\n-x\n+y", path=name)
    assert played.shows() == ["DiffBlock", "DiffBlock"]


def test_a_change_stands_there_again_when_the_session_is_opened_later(tmp_path):
    long = "@@ -1 +1,60 @@\n" + "\n".join(f"+line {n}" for n in range(60))
    played = Played(tmp_path).did("read_file", "1| x", path="a.py").did("edit_file", "Edited: a.py:1 (+1/-1)", diff="@@ -1 +1 @@\n-x\n+y", path="a.py").did("write_file", "Created: b.py", diff=long, path="b.py")
    group, short, whole, line = played.did("edit_file", "Error: old was not found in c.py", ok=False, path="c.py").way().widgets[:2] + played.way().widgets[2:3] + played.way().widgets[-1:]
    assert str(group.title).startswith("⏺ 탐색 · 읽기 a.py") or "읽기" in str(group.title)
    assert short.title == "수정 · a.py +1 -1" and short._whole and whole.title == "쓰기 · b.py +60" and not whole._whole          # a long one is folded, as any that has been read
    assert "읽기 1 · 수정 2 · 쓰기 1 · 실패 1" in line._says and short not in line._way


def test_steps_are_drawn_when_somebody_opens_them(tmp_path, monkeypatch):
    # Of a session with thousands of steps koda stood still for ten seconds, to count them and throw their widgets away.
    played, made, real = Played(tmp_path), [], StepLine.__init__
    monkeypatch.setattr(StepLine, "__init__", lambda self, *a, **k: made.append(1) or real(self, *a, **k))
    for n in range(100):
        played.did("run_command", "exit_code=0", command=f"make {n}")
    *groups, line = played.way().widgets
    assert [len(g.steps()) for g in groups[1:]] == [40, 20] and len(made) == 60 and line._says == "작업 과정 · 명령 100"


def test_what_was_said_counts_by_its_lines(tmp_path):
    # The window can only hold so many, and a list of forty lines is no single piece.
    long, short = (Played(tmp_path).did("read_file", "1| x", words, path="a.py").way().lines for words in ("\n".join(f"- {i}" for i in range(40)), "봅니다."))
    assert long - short == 39 and short < 12


# --- on the screen ---

def talk(*requests):
    """An agent that plays these requests: lists of what it says, in between numbers for edits with so many lines, and 0 for a look."""
    played = iter(requests)

    async def fake(task, ws, approver, on_token, on_phase, **kw):
        post, parts = kw["extra_callbacks"][0]._post, next(played)
        for n, part in enumerate(parts):
            if part == 0:
                post(ToolStart(f"{task}{n}", "read_file", "a.py"))
                post(ToolEnd(f"{task}{n}", "1| x", name="read_file"))
            elif isinstance(part, int):
                post(ToolStart(f"{task}{n}", "edit_file", "a.py"))
                post(ToolEnd(f"{task}{n}", "Edited: a.py:1", name="edit_file", diff="@@ -1 +1 @@\n" + "\n".join(f"+{i}" for i in range(part))))
            else:
                on_token(part)
        return _result(final=next(p for p in reversed(parts) if isinstance(p, str)))
    return fake


def test_an_answer_that_was_said_before_the_last_step_stands_behind_the_line(tmp_path):
    # The model says nothing more after an objection, or its server is gone, and koda takes what it had said before.
    async def go():
        app = _make_app(tmp_path, talk(["고칩니다.", 3, "바꿨습니다.", 3]))
        async with app.run_test(size=(120, 40)) as pilot:
            await _submit(pilot, "고쳐줘")
            assert await _wait(pilot, _turn_done(app))
            *_, line, answer, footer = app._active.conv.children
            assert isinstance(line, WorkLine) and answer.source == "바꿨습니다." and "완료" in _static_text(footer)
    asyncio.run(go())


def test_older_requests_fold_their_way_and_the_newest_stay_open(tmp_path):
    async def go():
        app = _make_app(tmp_path, talk(*([f"{n} 을 봅니다.", 0, 2, f"{n} 을 했습니다."] for n in range(4)), ["네."]))
        async with app.run_test(size=(120, 40)) as pilot:
            for n in range(4):
                await _submit(pilot, f"{n} 번")
                assert await _wait(pilot, lambda: len(app.query(WorkLine)) == n + 1 and _turn_done(app)())
            opened = lambda: [line._way[0].display for line in app.query(WorkLine)]
            assert opened() == [False, True, True, True] and A._OPEN == 2
            assert all(md.display for md in app.query("Markdown.answer") if "했습니다" in md.source)       # what was answered stays
            app.query(WorkLine).first().action_turn()
            await _submit(pilot, "고마워")          # and what somebody has opened themself does so too
            assert await _wait(pilot, lambda: len(app.query(".turn-footer")) == 5 and _turn_done(app)())
            assert opened() == [True, False, True, True]
    asyncio.run(go())


def test_a_long_change_folds_at_the_next_request_whatever_came_between(tmp_path):
    async def go():
        app = _make_app(tmp_path, talk(["고칩니다.", 30, "고쳤습니다."], ["네."]))
        async with app.run_test(size=(120, 40)) as pilot:
            await _submit(pilot, "고쳐줘")
            assert await _wait(pilot, _turn_done(app))
            change = app.query_one(DiffBlock)
            assert change._whole
            app._begin(app._active, "되돌리는 중")          # /undo and /compact are work of their own
            app._end_turn(app._active)
            await _submit(pilot, "다음")
            assert await _wait(pilot, lambda: not change._whole)
            await pilot.click(change, offset=(3, change.region.height - 1))         # any row of the title opens it
            assert change._whole
    asyncio.run(go())


def test_folding_keeps_the_place_of_the_reader(tmp_path):
    answer = "\n\n".join(f"답 {n} 번째 문단입니다." for n in range(40))

    async def go():
        app = _make_app(tmp_path, talk([*(part for n in range(8) for part in (f"{n} 을 봅니다.\n\n둘째 줄.", 2)), 60, answer]))
        async with app.run_test(size=(120, 30)) as pilot:
            await _submit(pilot, "고쳐줘")
            assert await _wait(pilot, _turn_done(app))
            conv, line, change = app._active.conv, app.query_one(WorkLine), app.query(DiffBlock).last()
            conv.release_anchor()
            conv.scroll_to(y=line.virtual_region.y - 10, animate=False)
            await pilot.pause()
            row = line.region.y
            for _ in range(2):
                await pilot.click(line)
                await pilot.pause()
                await pilot.pause()
                assert line.region.y == row
            conv.scroll_to(y=change.virtual_region.y + 30, animate=False)       # in the middle of a long change, its title is out of sight
            await pilot.pause()
            change.focus(scroll_visible=False)
            await pilot.press("enter")
            await pilot.pause()
            await pilot.pause()
            assert not change._whole and app.query_one("#talk").region.contains_region(change.region) and isinstance(conv, VerticalScroll)
    asyncio.run(go())


def test_folding_keeps_the_place_also_near_the_end(tmp_path):
    # The conversation gets shorter than where it has been scrolled to, so Textual scrolls as well, before anything is drawn.
    way = [part for n in range(20) for part in (f"{n} 을 봅니다.\n\n둘째 줄.", 2)]

    async def go():
        app = _make_app(tmp_path, talk(["\n\n".join(f"앞의 답 {n}" for n in range(60))], [*way, "\n\n".join(f"답 {n}" for n in range(8))]))
        async with app.run_test(size=(120, 40)) as pilot:
            for n in (1, 2):
                await _submit(pilot, "해줘")
                assert await _wait(pilot, lambda: len(app.query(".turn-footer")) == n and _turn_done(app)())
            conv, line = app._active.conv, app.query_one(WorkLine)
            for up in (3, 9, 0):
                conv.anchor()
                await pilot.pause()
                conv.scroll_relative(y=-up, animate=False)
                await pilot.pause()
                row = line.region.y
                for _ in range(2):
                    await pilot.click(line)
                    await pilot.pause()
                    await pilot.pause()
                    assert line.region.y == row, up
    asyncio.run(go())


def test_a_call_requires_a_description_and_keeps_its_line_lazy():
    from koda.tui.crew import _Call
    from koda.tui.past import Call, _Past

    class Incomplete(Call):
        pass

    with pytest.raises(TypeError, match="start"):
        Incomplete("0", "read_file")
    for call in (_Call(ToolStart("0", "read_file", "x")), _Past(0, "read_file", {"path": "x"}, None)):
        assert call.start().name == "read_file" and call.line is None


@pytest.mark.parametrize("ok", [False, True])
def test_a_saved_tool_result_can_be_a_list_of_content_blocks(tmp_path, ok):
    played = Played(tmp_path)
    log = played.log
    log.ai(calls(("read_file", {"path": "x"})))
    log.add("tool", call=log.entries[-1].data["calls"][0]["id"], ok=ok,
            content=[{"type": "text", "text": "saved answer"}, {"type": "image_url", "image_url": {"url": "image"}}])
    log.ai(says("done"))
    log.end()
    played.session.transcript = type(log).load(log.path)
    group, = played.way().widgets
    step, = group.steps()
    assert "saved answer" in str(step._body.content) and bool(step.failures) is not ok
