"""The lines of the sub-agents: who is at work, on what, what came of it, and who needs the person."""
from __future__ import annotations

import asyncio
import threading
import time
from types import SimpleNamespace

import pytest

pytest.importorskip("textual")

from harness import Run, calls, says
from rich.cells import cell_len
from test_tui import _drawn, _make_app, _no_memory_llm, _no_pause_for_a_person, _result, _static_text, _submit, _turn_done, _wait  # noqa: F401

from koda.notes import agent_event
from koda.tui.crew import AgentRow, CrewGroup
from koda.tui.model import ReplyStart, ToolEnd, ToolOutput, ToolStart
from koda.tui.question import Question
from koda.tui.widgets import ProcessGroup, StepLine, WorkLine


@pytest.fixture(autouse=True)
def _at_once(monkeypatch):
    monkeypatch.setattr("koda.tui.app._TYPING_PAUSE_S", 0.05)


class Crew:
    """What the agent tells of its sub-agents, one event after the other."""

    def __init__(self, on_phase, post, titles) -> None:
        self._tell, self._post, self._titles = on_phase, post, titles

    def __getattr__(self, state):
        def told(key, **more):
            if state in ("ends", "breaks", "stopped"):
                more = {"calls": 0, "seconds": 9, "files": [], "how": "done", "why": "", "words": ""} | more
            self._tell(agent_event(state, key, self._titles[key], **more))
        return told

    def set_to_work(self, *keys, tool="delegate", task="할 일") -> None:
        for key in keys:
            self._post(ToolStart(key, tool, self._titles[key], starts=key, task=task))

    def call(self, key, n, tool="run_command", about="테스트", output="exit_code=0\nok", ends=True) -> None:
        self._post(ToolStart(f"{key}-{n}", tool, about, agent=key))
        if ends:
            self._post(ToolEnd(f"{key}-{n}", output, name=tool, agent=key))


def played(tmp_path, titles, play, look, size=(120, 34), answer="다 했습니다."):
    """play(crew, reply, wait): the agent, which goes on past wait() when the test has looked. look(app, pilot, go_on): the test."""
    steps = [threading.Event() for _ in range(5)]

    async def fake(task, ws, approver, on_token, on_phase, **kw):
        post, left = kw["extra_callbacks"][0]._post, iter(steps)
        await play(Crew(on_phase, post, titles), lambda: post(ReplyStart()), lambda: asyncio.to_thread(next(left).wait))
        on_token(answer)
        return _result(answer)

    async def go():
        app, left = _make_app(tmp_path, fake), iter(steps)
        async with app.run_test(size=size) as pilot:
            try:
                await _submit(pilot, "고쳐줘")
                await look(app, pilot, lambda: next(left).set())
            finally:
                for step in steps:
                    step.set()
    asyncio.run(go())


def rows(app) -> list[str]:
    """The lines of the group on the screen, without the frame."""
    crew = app._active.conv.query_one(CrewGroup).region
    screen = ["".join(s.text for s in strip) for strip in app.screen._compositor.render_strips()][crew.y:crew.bottom]
    left = app._active.conv.region.x + 1
    return [" ".join(line[left:].strip(" │▏").split()) for line in screen if line[left:].strip(" │▏")]


NAMES = {"a": "fileutils 버그 6건", "b": "주소와 적립금 문의 화면을 모바일에서도 보이게 고치고 테스트까지", "c": "Clean up the error responses of the server and write tests", "d": "문서", "e": "CLI 도움말"}


async def five(crew, reply, wait):
    """One in each state."""
    crew.set_to_work(*NAMES)
    for key in "abcd":
        crew.begins(key)
    crew.waits("e")
    crew.call("a", 1, about="단위 테스트 실행", ends=False)
    crew.call("b", 1, about="의존성 설치", ends=False)
    crew.asks("b", what="npm install")
    crew.breaks("c", how="broken", why="서버 연결이 끊김\n주소를 확인하세요", files=["a.py"])
    crew.ends("d", files=["a.py", "b.py"], seconds=41)
    await wait()


@pytest.mark.parametrize("width", [60, 80, 120])
def test_every_state_can_be_told_in_one_line_and_without_its_colour(tmp_path, width):
    async def look(app, pilot, go_on):
        assert await _wait(pilot, lambda: len(app.query(AgentRow)) == 5 and [r.state for r in app.query(AgentRow)] == ["works", "asks", "failed", "done", "waits"])
        await pilot.pause()
        head, *lines = rows(app)
        assert all(row.size.height == 1 for row in app.query(AgentRow)) and len(lines) == 5
        assert all(cell_len(line.rstrip()) <= width for line in _drawn(app).splitlines())
        for line, (glyph, text) in zip(lines, [("●⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏", "명령 · 단위"), ("?", "승인을 기다리는"), ("✗", "서버 연결이"), ("✓", "파일 2개 수정"), ("○", "차례를 기다리는")]):
            assert line[0] in glyph and text in line
        for line, name in zip(lines, NAMES.values()):       # 14 cells of a name at least, which are 7 Korean letters
            assert line[2:].startswith(name[:7])
        assert "1 승인 대기" in head and "1 실패" in head and head.startswith("▾ 하위 에이전트 5 · ")          # these are the last that would go
        assert lines[3].endswith("41s") and lines[2].endswith("9s") and not lines[4].endswith("s")
    played(tmp_path, NAMES, five, look, (width, 40))


def test_a_line_says_what_goes_on_now_and_not_what_is_over(tmp_path):
    async def play(crew, reply, wait):
        crew.set_to_work("a")
        crew.begins("a")
        crew.call("a", 1, about="하나", ends=False)
        crew.call("a", 2, about="둘")            # beside the first, and over before it
        await wait()
        crew._post(ToolEnd("a-1", "ok", name="run_command", agent="a"))
        await wait()
        crew.ends("a", calls=2)

    async def look(app, pilot, go_on):
        says = lambda text: lambda: app.query(AgentRow) and text in app.query_one(AgentRow).says
        assert await _wait(pilot, lambda: app.query(AgentRow) and app.query_one(AgentRow).used == 2) and says("명령 · 하나")()
        assert await _wait(pilot, lambda: len(rows(app)) == 1) and not app.query_one(".crew-line").display          # a single one needs nobody to count it
        assert await _wait(pilot, lambda: "하위 에이전트 1개 진행" in _static_text(app.query_one("#activity")))
        go_on()
        assert await _wait(pilot, says("생각하는 중"))
        go_on()
        assert await _wait(pilot, says("끝남"))
    played(tmp_path, NAMES, play, look)


def test_a_group_folds_when_the_agent_goes_on_but_for_those_that_need_a_look(tmp_path):
    async def play(crew, reply, wait):
        crew.set_to_work("a", "b", "c")
        for key in "abc":
            crew.begins(key)
        crew.ends("a", files=["1", "2", "3", "4", "5", "./6"], seconds=130)
        crew.breaks("b", how="silent", why="보고를 남기지 않음")
        crew.ends("c", how="limit", seconds=5, files=["6"])           # a file that two have changed is one
        await wait()
        reply()
        await wait()
        crew.set_to_work("d")           # in the next reply, so it is no part of these
        crew.begins("d")
        crew.ends("d")

    async def look(app, pilot, go_on):
        assert await _wait(pilot, lambda: app.query(AgentRow) and all(r.ended for r in app.query(AgentRow)) and len(rows(app)) == 4)
        assert "호출 한도에 걸려 여기까지" in rows(app)[3] and rows(app)[0] == "▾ 하위 에이전트 3 · 2 완료 · 1 실패 · 파일 6개 수정 · 2m 10s"      # all have ended, but more can come
        go_on()
        assert await _wait(pilot, lambda: len(rows(app)) == 2)
        head, line = rows(app)
        assert head == "▸ 하위 에이전트 3 · 2 완료 · 1 실패 · 파일 6개 수정 · 2m 10s" and line.startswith("✗ 주소와 적립금") and "보고를 남기지 않음" in line
        app.query_one(".crew-line").action_turn()
        await pilot.pause()
        assert len(rows(app)) == 4
        go_on()
        assert await _wait(pilot, _turn_done(app)) and len(app.query(CrewGroup)) == 2 and len(rows(app)) == 4         # by hand, so it stays
        line = app.query_one(WorkLine)
        assert "하위 에이전트 4 · 실패 1" in _static_text(line)
        line.on_click()
        assert not any(crew.display for crew in app.query(CrewGroup))
    played(tmp_path, NAMES, play, look, (160, 40))


def test_what_somebody_has_opened_stays_and_says_why_it_broke_off(tmp_path):
    async def play(crew, reply, wait):
        crew.set_to_work("a", "b")
        crew.begins("a")
        crew.begins("b")
        crew.ends("a", words="## 보고\n\n" + "\n\n".join(f"문단 {n}" for n in range(60)))
        crew.breaks("b", how="broken", why="모델 서버의 답 400: this model takes 32768 tokens\n서버를 --max-model-len 65536 으로 켜세요", words="여기까지")
        await wait()
        reply()

    async def look(app, pilot, go_on):
        assert await _wait(pilot, lambda: app.query(AgentRow) and all(r.ended for r in app.query(AgentRow)))
        first, second = app.query(AgentRow)
        await second._head.action_turn()
        assert await _wait(pilot, lambda: len(second.query(".agent-body")) == 3) and "--max-model-len" in _static_text(second.query(".agent-body")[1]) and "--max-model-len" not in second.says
        await second._head.action_turn()
        await first._head.action_turn()
        await pilot.pause(0.2)
        seen = lambda: app._active.conv.region.contains_region(first._head.region) and "문단 3" in _drawn(app) and "문단 59" not in _drawn(app)
        assert await _wait(pilot, seen)         # read from its beginning
        go_on()
        assert await _wait(pilot, lambda: app.query_one(CrewGroup)._folded)
        await pilot.pause()
        assert first.display and first.query("Markdown")
        await first._head.action_turn()
        app.query_one(CrewGroup).counts()
        assert not first.display
    played(tmp_path, NAMES, play, look)


def test_it_waits_for_the_person_until_every_question_has_its_answer(tmp_path):
    async def play(crew, reply, wait):
        crew.set_to_work("a", "b")
        crew.begins("a")
        crew.asks("a", what="cat x")
        crew.asks("a", what="cat y")
        crew.call("a", 1, "read_file", "a.py")          # beside it, in the same reply
        await wait()
        crew.goes_on("a")
        await wait()
        crew.goes_on("a")
        await wait()

    async def look(app, pilot, go_on):
        assert await _wait(pilot, lambda: app.query(AgentRow) and app.query(AgentRow)[0].calls)
        row = app.query(AgentRow)[0]
        assert row.state == "asks" and "cat y" in row.says
        go_on()
        await pilot.pause(0.1)
        assert row.state == "asks"
        go_on()
        assert await _wait(pilot, lambda: row.state == "works")
        go_on()
    played(tmp_path, NAMES, play, look)


def test_the_columns_have_room_for_all_that_stand_together(tmp_path):
    async def play(crew, reply, wait):
        crew.set_to_work("d")
        crew.begins("d")
        for n in range(3):
            crew.call("d", n)
        crew.ends("d", calls=3, seconds=125)
        await wait()
        crew.set_to_work("a")
        crew.begins("a")
        for n in range(1001):
            crew.call("a", n)
        await wait()

    async def look(app, pilot, go_on):
        assert await _wait(pilot, lambda: app.query(AgentRow) and app.query_one(AgentRow).ended)
        assert rows(app)[0].endswith("2m 05s")
        go_on()
        assert await _wait(pilot, lambda: len(rows(app)) == 3 and app.query(AgentRow)[1].used == 1001)
        await pilot.pause(0.3)
        lines = [line for line in _drawn(app).splitlines() if "도구" in line]
        assert "도구 1001번" in lines[1] and lines[1].rstrip().endswith("s") and lines[0].rstrip().endswith("2m 05s")
        assert [cell_len(line[:line.index("도구") + len(line[line.index("도구"):].split("번")[0])]) for line in lines][0] == [cell_len(line[:line.index("도구") + len(line[line.index("도구"):].split("번")[0])]) for line in lines][1]          # one below the other
        go_on()
    played(tmp_path, NAMES, play, look, (150, 34))


def test_from_nine_on_those_that_are_done_are_only_counted(tmp_path):
    titles = {str(n): f"일 {n}" for n in range(12)}

    async def play(crew, reply, wait):
        crew.set_to_work(*titles, tool="explore")
        for key in titles:
            crew.begins(key)
        for key in "012":
            crew.ends(key)
        crew.breaks("3", why="오류")
        await wait()

    async def look(app, pilot, go_on):
        assert await _wait(pilot, lambda: len(app.query(AgentRow)) == 12 and app.query(AgentRow)[3].ended)
        await pilot.pause()
        assert rows(app)[0] == "▾ 하위 에이전트 12 · 8 진행 · 3 완료 · 1 실패" and [line.split(" ")[2] for line in rows(app)[1:]] == [str(n) for n in range(3, 12)]
        app.query_one(".crew-line").action_turn()
        await pilot.pause()
        assert len(rows(app)) == 13
    played(tmp_path, titles, play, look, (120, 50))


def test_an_opened_line_shows_the_task_the_report_and_the_steps_in_one_line(tmp_path):
    async def play(crew, reply, wait):
        crew.set_to_work("a", task="a.py 의 x 를 2 로 바꿔라")
        crew.begins("a")
        crew.call("a", 0, "read_file", "a.py", "1| x")
        for n in range(1, 60):
            crew.call("a", n, about=f"테스트 {n}", output="exit_code=1\n1 failed" if n == 7 else "exit_code=0\nok")
        crew.ends("a", calls=60, words="**바꿨다**")

    async def look(app, pilot, go_on):
        assert await _wait(pilot, _turn_done(app))
        row = app.query_one(AgentRow)
        assert not row.query("Markdown, ProcessGroup, StepLine") and len(row.calls) == 40           # nothing is drawn before somebody wants to see it
        row._head.focus()
        await pilot.press("enter")
        assert await _wait(pilot, lambda: row.query(ProcessGroup))
        await pilot.pause(0.1)
        task, report, steps = row.query(".agent-body")
        assert "x 를 2 로" in _static_text(task) and report.source == "**바꿨다**" and str(steps.title) == "읽기 1 · 명령 59 · 실패 1 · 9s" and steps.collapsed
        steps.collapsed = False
        assert await _wait(pilot, lambda: len(steps.query(StepLine)) == 40) and "앞의 20번" in _static_text(steps.query(".agent-task").first())
        await pilot.press("enter")
        assert await _wait(pilot, lambda: not row.query(".agent-body"))
    played(tmp_path, NAMES, play, look)


def test_the_steps_of_one_at_work_are_opened_in_the_middle_of_its_only_command(tmp_path, monkeypatch):
    clock = [100.0]
    for module in ("koda.tui.widgets.time", "koda.tui.crew.time"):
        monkeypatch.setattr(module, SimpleNamespace(monotonic=lambda: clock[0], time=time.time))

    async def play(crew, reply, wait):
        crew.set_to_work("a")
        crew.begins("a")
        crew.call("a", 1, about="빌드", ends=False)
        crew._post(ToolOutput("a-1", "resolving\ncompiling", agent="a"))
        await wait()
        crew._post(ToolEnd("a-1", "exit_code=0\nbuilt", name="run_command", agent="a"))
        await wait()
        crew.ends("a", calls=1, words="했다")

    async def look(app, pilot, go_on):
        assert await _wait(pilot, lambda: app.query(AgentRow) and app.query_one(AgentRow).used)
        clock[0] += 7
        row = app.query_one(AgentRow)
        row.turn()
        assert await _wait(pilot, lambda: row.query("_Steps Contents"))
        row.query_one(ProcessGroup).collapsed = False
        line = lambda: str(row.query_one(StepLine).title)
        assert await _wait(pilot, lambda: row.query(StepLine) and line() == "⏺ 명령 · 빌드 · 7s\n  ⎿ resolving\n    compiling")       # since it began, and with what was printed before anybody looked
        clock[0] += 4           # it prints nothing meanwhile
        assert await _wait(pilot, lambda: "· 11s" in line() and str(row.query_one(ProcessGroup).title).endswith("· 11s"))
        go_on()
        assert await _wait(pilot, lambda: line() == "⏺ 명령 · 빌드  ⎿ built")
        go_on()
        await _wait(pilot, _turn_done(app))
    played(tmp_path, NAMES, play, look)


def test_an_opened_line_goes_on_with_the_work(tmp_path):
    async def play(crew, reply, wait):
        crew.set_to_work("a", task="맡은 일")
        crew.begins("a")
        await wait()
        crew.call("a", 1, "read_file", "a.py", "1| x")
        crew.call("a", 2, "read_file", "b.py", "1| y")
        crew.call("a", 3, about="빌드", ends=False)
        await wait()
        crew._post(ToolEnd("a-3", "exit_code=2\nbroken", name="run_command", agent="a"))
        for n in range(4, 46):
            crew.call("a", n, about=f"테스트 {n}")
        crew.call("a", 46, about="마지막", ends=False)
        await wait()
        crew.stopped("a", calls=46, how="stopped", words="여기까지 봤다")

    async def look(app, pilot, go_on):
        assert await _wait(pilot, lambda: app.query(AgentRow))
        row = app.query_one(AgentRow)
        row.turn()          # before it has done anything
        await pilot.pause()
        assert _static_text(row.query_one(".agent-body")) == "맡은 일" and not row.query(ProcessGroup)
        go_on()
        assert await _wait(pilot, lambda: row.query(ProcessGroup) and str(row.query_one(ProcessGroup).title).startswith("읽기 2 · 명령 1 · "))
        steps = row.query_one(ProcessGroup)
        steps.collapsed = False
        assert await _wait(pilot, lambda: [str(s.title) for s in steps.query(StepLine)] == ["⏺ 탐색 · 읽기 a.py, b.py", "⏺ 명령 · 빌드"])
        app.post_message(ToolOutput("a-3", "compiling a\ncompiling b\ncompiling c", agent="a"))
        assert await _wait(pilot, lambda: str(list(steps.query(StepLine))[-1].title).endswith("  ⎿ compiling b\n    compiling c")) and "compiling" not in rows(app)[0]
        go_on()
        assert await _wait(pilot, lambda: len(row.gone) == 6 and str(list(steps.query(StepLine))[-1].title) == "⏺ 명령 · 마지막")
        await pilot.pause(0.1)
        assert len(steps.query(StepLine)) == 40 and "앞의 6번" in _static_text(steps.query(".agent-task").first()) and str(steps.title).startswith("읽기 2 · 명령 44 · 실패 1 · ")
        go_on()
        assert await _wait(pilot, lambda: row.state == "stopped" and row.query("Markdown"))
        await pilot.pause(0.1)
        assert [type(w).__name__ for w in row.query(".agent-body")] == ["Static", "Markdown", "_Steps"] and "중단됨" in str(list(steps.query(StepLine))[-1].title)
        row.turn()
        assert await _wait(pilot, lambda: len(row.children) == 1)
    played(tmp_path, NAMES, play, look, (120, 60))


# --- with the agent itself ---

def koda(model, **more):
    """The agent of koda in the app. model(messages): what it answers."""
    async def play(task, ws, approver, on_token, on_phase, **kw):
        run = Run(ws.root, [model], approver, task=task, callbacks=kw["extra_callbacks"], on_token=on_token, on_phase=on_phase, **more)
        return _result((await run.go())["answer"])
    return play


def test_two_with_the_same_task_have_a_line_each_and_the_question_says_whose_it_is(tmp_path):
    same, commands, begun = ("delegate", {"title": "같은 일", "task": "해라"}), iter(["touch one", "touch two"]), {}

    def model(messages):
        if "해라" in messages[1].text:
            return says(f"했다 {begun[id(messages[1])]}") if messages[-1].type == "tool" else calls(("run_command", {"command": begun.setdefault(id(messages[1]), next(commands))}))
        return says("끝") if messages[-1].type == "tool" else calls(same, same)

    async def go():
        app = _make_app(tmp_path, koda(model))
        async with app.run_test(size=(120, 40)) as pilot:
            await _submit(pilot, "둘 다 해줘")
            assert await _wait(pilot, lambda: app._active.question is not None and [r.state for r in app.query(AgentRow)] == ["asks", "asks"])          # one question at a time, and both wait
            await pilot.pause()
            assert "2 승인 대기" in rows(app)[0] and {line.split(" · ")[-1].split(" ")[1] for line in rows(app)[1:]} == {"one", "two"}
            assert str(app._active.question.border_title) == "승인 필요 · 명령 · 같은 일" and _static_text(app.query_one(".question-body")).startswith("$ touch ")
            assert await _wait(pilot, lambda: "위 카드에 답해 주세요" in _static_text(app.query_one("#activity")))
            for left in (1, 0):
                await pilot.press("y", "enter")
                assert await _wait(pilot, lambda: sum(r.state == "asks" for r in app.query(AgentRow)) == left and bool(app.query(Question)) == bool(left))
                await pilot.pause(0.1)
            assert await _wait(pilot, _turn_done(app))
            assert [r.used for r in app.query(AgentRow)] == [1, 1] and all(r.state == "done" for r in app.query(AgentRow))
            assert {r.calls[0].start().command for r in app.query(AgentRow)} == {"touch one", "touch two"} and (tmp_path / "one").exists() and (tmp_path / "two").exists()
    asyncio.run(go())


def test_after_a_stop_no_line_says_that_it_works_or_has_failed(tmp_path):
    def model(messages):
        if "느린" in messages[1].text:
            return calls(("run_command", {"command": "sleep 30"}))
        if "빠른" in messages[1].text:
            return says("했다")
        return calls(("delegate", {"title": "느리다", "task": "느린 일"}), ("delegate", {"title": "빠르다", "task": "빠른 일"}), ("delegate", {"title": "묻는다", "task": "느린 일"}))

    async def go():
        app = _make_app(tmp_path, koda(model))
        async with app.run_test(size=(120, 40)) as pilot:
            await _submit(pilot, "해줘")
            assert await _wait(pilot, lambda: app._active.question is not None and sorted(r.state for r in app.query(AgentRow)) == ["asks", "asks", "done"])
            await pilot.press("y", "enter")
            assert await _wait(pilot, lambda: sorted(r.state for r in app.query(AgentRow)) == ["asks", "done", "works"])
            await pilot.press("ctrl+c")
            assert await _wait(pilot, lambda: not app._active.busy)
            await pilot.pause()
            assert sorted(r.state for r in app.query(AgentRow)) == ["done", "stopped", "stopped"] and sum("■" in line and "중단됨" in line for line in rows(app)) == 2
            assert "2 중단" in rows(app)[0] and "실패" not in _drawn(app) and "진행" not in _drawn(app)
    asyncio.run(go())
