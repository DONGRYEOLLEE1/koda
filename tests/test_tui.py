from __future__ import annotations

import asyncio
import io
import json
import re
import threading
import time

import pytest
from harness import PNG
from langchain_core.messages import AIMessage, ToolMessage

pytest.importorskip("textual")

from rich.console import Console, Group
from textual.events import Key
from textual.widget import Widget
from textual.widgets import Static
from textual.widgets.text_area import Selection

import koda.tui.runner as turn_mod
import koda.tui.runner as runner_mod
from koda.agent.calls import in_thread         # as the agent asks. A thread of asyncio would keep the tests from ending when a question gets no answer
from koda.memory import Memory
from koda.config import store_of
from koda.session import Session
from koda.tui.app import KodaTui
from koda.tui.model import PhaseEvent, ReasoningEnd, TokenChunk, ToolEnd, ToolOutput, ToolStart, TurnFailed
from koda.tui.past import cut_step
from koda.approvals import preview
from koda.diffs import unified
from koda.tui.question import Question
from koda.tui.tool_handler import ToolActivityHandler, about, title_of
from koda.tui.widgets import (
    DiffBlock,
    McpAddScreen,
    ExploreStep,
    ProcessGroup,
    PromptArea,
    ReasoningStep,
    StepLine,
    TurnEnd,
    Welcome,
    WorkLine,
    gist,
)
from koda.workspace import Workspace


def _result(final="완료", **kw):
    base = {"final": final, "route": "read", "verdict": None, "verify_detail": "",
            "empty_final": not final.strip(), "empty_reason": "", "empty_retries": 0,
            "retries": 0, "trace_url": ""}
    base.update(kw)
    return base


def _make_app(tmp_path, run_task_fn, auto_yes=False, session=None, mcp_tools=None):
    session = session or Session(tmp_path)
    app = KodaTui(Workspace(tmp_path), session, Memory(tmp_path), None, auto_yes=auto_yes,
                  run_task_fn=run_task_fn)
    if mcp_tools is not None:
        app._mcp_tools = mcp_tools
    return app


async def _wait(pilot, cond, timeout=10.0):
    """조건 폴링. pilot.pause 대신 asyncio.sleep 사용 — app.exit() 후에도 멈춘 메시지 펌프를 기다리며 영구 블록하지 않는다."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if cond():
            return True
        await asyncio.sleep(0.05)
    return cond()


async def _submit(pilot, text):
    inp = pilot.app.query_one("#prompt")
    await _wait(pilot, lambda: not inp.disabled)
    inp.focus()
    await pilot.pause()
    inp.text = text
    await pilot.press("enter")


async def _asked(pilot, part=".choice"):
    """Waits for a question, or for a dialog. It is there before its parts are and have their place."""
    assert await _wait(pilot, lambda: any(w.region for w in pilot.app.screen.query(part)))
    await pilot.pause()


async def _click(pilot, button):
    await _asked(pilot, button)
    assert await pilot.click(f"{button} .choice-title")


def _static_text(widget) -> str:
    r = widget.render()
    if isinstance(r, Group):
        console = Console(width=200, file=io.StringIO())
        console.print(r)
        return console.file.getvalue().rstrip("\n")
    return getattr(r, "plain", None) or str(r)


def _fixed(app) -> int:
    return sum(tok for _, tok, _, _ in app._static_rows())


def _written(run) -> str:
    """What the model has said in a conversation, as far as it still stands there."""
    return "".join(md.source for md in run.conv.query("Markdown.answer"))


def _turn_done(app):
    return lambda: not app._active.busy and bool(app._active.conv.query(".turn-footer"))


def _footers(app) -> list[str]:
    """The last line of each request, without the time it has taken."""
    return [re.sub(r" · (?:\d+m )?\d+s\b", "", _static_text(w), count=1) for w in app._active.conv.query(".turn-footer")]


@pytest.fixture(autouse=True)
def _no_pause_for_a_person(monkeypatch):
    """See test_question.py for the tests that are about it."""
    monkeypatch.setattr("koda.tui.question.A_MOMENT_S", 0)


@pytest.fixture(autouse=True)
def _no_memory_llm(monkeypatch):
    # 조용할 때 도는 메모리 검토는 LLM 호출이라 기본으로 막는다. 필요한 테스트만 다시 패치한다.
    async def nothing(session, memory, settings=None):
        return []
    monkeypatch.setattr(turn_mod, "review_session", nothing)


# --- AC 4: 앱이 뜨고 입력을 받을 수 있다 (headless) ---

def test_boot_widgets_exist(tmp_path):
    async def go():
        app = _make_app(tmp_path, run_task_fn=None)
        async with app.run_test():
            assert app.query_one("#prompt") is not None
            assert app._active.conv is not None
            assert app.query_one("#statusline") is not None
            assert "컨텍스트" in _static_text(app.query_one("#statusline"))
    asyncio.run(go())


# --- AC 5: token stream 이 conversation 영역에 누적된다 ---

def test_token_stream_accumulates(tmp_path):
    async def fake(task, ws, approver, on_token, on_phase, **kw):
        on_phase("read")
        on_token("# 제목\n\n")
        on_token("본문 문단")
        return _result(final="# 제목\n\n본문 문단")

    async def go():
        app = _make_app(tmp_path, fake)
        async with app.run_test() as pilot:
            await _submit(pilot, "설명해줘")
            assert await _wait(pilot, _turn_done(app))
            assert _written(app._active) == "# 제목\n\n본문 문단"
            # 대화 영역에 user 턴 + Markdown 위젯 + footer 가 순서대로 쌓인다
            conv = app._active.conv
            texts = [_static_text(w) for w in conv.query(".user-turn")]
            assert any("설명해줘" in t for t in texts)
            footers = [_static_text(w) for w in conv.query(".turn-footer")]
            assert footers == ["  ✓ 완료"]          # what helps to find a fault does not stand below the answer
    asyncio.run(go())


@pytest.mark.parametrize("theme", ["koda-dark", "textual-light", "ansi-dark"])
def test_a_question_stands_in_a_box_of_its_own_color(tmp_path, theme):
    async def fake(task, ws, approver, on_token, on_phase, **kw):
        on_token("답")
        return _result(final="답")

    async def go():
        app = _make_app(tmp_path, fake)
        async with app.run_test() as pilot:
            app.theme = theme
            await _submit(pilot, "첫 줄\n둘째 줄")
            assert await _wait(pilot, _turn_done(app))
            box, answer = app._active.conv.query_one(".user-turn"), app._active.conv.query(".turn-footer").last()
            assert _static_text(box) == "첫 줄\n둘째 줄" and box.size.height == 2 and box.outer_size.height == 4          # an empty line above and below
            conv = app._active.conv
            assert box.styles.background.rgb != conv.styles.background.rgb and box.background_colors[1] != answer.background_colors[1]
            assert box.region.width == conv.scrollable_content_region.width
    asyncio.run(go())


# --- AC 6: 이벤트가 올바른 영역에 표시된다 (+ retry 리셋, think/heartbeat 는 status 전용) ---

def test_events_routed(tmp_path):
    async def fake(task, ws, approver, on_token, on_phase, **kw):
        on_phase("edit")
        on_token("버릴 부분")                     # retry 전 부분 스트림 → 폐기 대상
        on_phase("think:5")
        on_phase("heartbeat:30s")
        on_phase("tool:write_file")
        on_phase("sent_back:empty")
        on_token("다시 쓴 본문")
        return _result(final="다시 쓴 본문", route="edit", verdict="pass",
                       verify_detail="테스트 근거", trace_url="http://lf/t/1")

    async def go():
        app = _make_app(tmp_path, fake)
        async with app.run_test() as pilot:
            await _submit(pilot, "수정해줘")
            assert await _wait(pilot, _turn_done(app))
            # 툴 이벤트는 활동바 롤업 tally 로 누적된다 (workspace_ 접두 제거)
            assert app._active.turn.detail == "쓰기"
            assert _written(app._active) == "다시 쓴 본문"             # retry 가 1차 부분 스트림 폐기
            # 검증 결과·판정 근거·trace 는 우측 패널 폐지 후 턴 footer 에 인라인된다
            footer = "\n".join(_footers(app))
            assert footer == "▸ ✓ 완료 · 검증 통과"         # all is well, so the reasons wait for whoever wants them
            app.query_one(TurnEnd).focus()
            await pilot.press("enter")
            assert _footers(app) == ["▾ ✓ 완료 · 검증 통과\n    테스트 근거"]
    asyncio.run(go())


def test_answer_koda_falls_back_on_is_on_the_screen(tmp_path):
    async def fake(task, ws, approver, on_token, on_phase, **kw):
        kw["extra_callbacks"][0].on_chat_model_start({}, [[]], run_id="1")
        on_token("빌드를 고쳤습니다.")
        on_phase("sent_back:job")                     # a command still ran, so this answer does not count
        kw["extra_callbacks"][0].on_chat_model_start({}, [[]], run_id="2")
        on_token("빌드가 끝났으니 확인하겠습니다.")
        on_phase("tool:run_command")
        return _result(final="빌드를 고쳤습니다.", verdict="unverified", taken_back=True)          # and then the server was gone

    async def go():
        app = _make_app(tmp_path, fake)
        async with app.run_test() as pilot:
            await _submit(pilot, "고쳐줘")
            assert await _wait(pilot, _turn_done(app))
            shown = [md.source for md in app.query("Markdown.answer")]
            assert shown == ["빌드가 끝났으니 확인하겠습니다.", "빌드를 고쳤습니다."]
    asyncio.run(go())


# --- AC 7: approval modal — approve=True / deny·close=False / timeout=False ---

def _approval_fake(record):
    async def fake(task, ws, approver, on_token, on_phase, **kw):
        ok = approver("run_command", {"command": "pytest -q"})
        record.append(ok)
        return _result(final=f"approved={ok}")
    return fake


# --- AC 8: --yolo 는 auto 승인(.auto=True) — confirm 등급 차단은 middleware 계약이 담당 ---

def test_auto_yes_flag(tmp_path):
    app = _make_app(tmp_path, None, auto_yes=True)
    assert getattr(app.runner.approver, "auto", False) is True
    app2 = _make_app(tmp_path, None, auto_yes=False)
    assert getattr(app2.runner.approver, "auto", False) is False  # 대화형 승인으로 취급


# --- AC 9: empty final 은 세션 히스토리에 저장하지 않는다 ---

def test_empty_final_not_saved(tmp_path):
    async def fake(task, ws, approver, on_token, on_phase, **kw):
        on_token("부분만 나오고")
        return _result(final="", empty_final=True, empty_reason="length_truncation")

    async def go():
        session = Session(tmp_path)
        app = _make_app(tmp_path, fake, session=session)
        async with app.run_test() as pilot:
            await _submit(pilot, "질문")
            assert await _wait(pilot, _turn_done(app))
            assert session.turns == []
            assert not session.path.exists()
            footer = "\n".join(_footers(app))
            assert "답이 비어 있음" in footer and "length_truncation" in footer
    asyncio.run(go())


# --- AC 10 + Phase 3 parity: MCP 세션당 1회 · run_id=session.id · 히스토리 누적 · 저장 ---

def test_turn_parity_and_session_save(tmp_path):
    calls = []

    async def fake(task, ws, approver, on_token, on_phase, **kw):
        calls.append({"task": task, "before": [dict(t) for t in kw["session"].turns], "mcp_tools": kw["mcp_tools"], "session": kw["session"]})
        on_token(f"답변 {len(calls)}")
        return _result(final=f"답변 {len(calls)}", route="read")

    async def go():
        session = Session(tmp_path)
        mcp_tools = [object()]  # 사전 로드된 도구 목록 (정체성 비교용)
        app = _make_app(tmp_path, fake, session=session, mcp_tools=mcp_tools)
        async with app.run_test() as pilot:
            await _submit(pilot, "첫 질문")
            assert await _wait(pilot, _turn_done(app))
            await _submit(pilot, "둘째 질문")
            assert await _wait(pilot, lambda: not app._active.busy and len(app._active.conv.query(".turn-footer")) == 2)

        assert [c["task"] for c in calls] == ["첫 질문", "둘째 질문"]
        assert calls[0]["mcp_tools"] is mcp_tools and calls[1]["mcp_tools"] is mcp_tools
        assert calls[0]["session"] is session is calls[1]["session"]
        assert [(t["task"], t.get("answer")) for t in calls[1]["before"]] == [("첫 질문", "답변 1"), ("둘째 질문", None)]          # with the one that is running
        assert session.path.exists() and len(session.turns) == 2
        loaded = Session.load(tmp_path, session.id)
        assert (loaded.turns[-1]["task"], loaded.turns[-1]["answer"]) == ("둘째 질문", "답변 2")
    asyncio.run(go())


# --- 턴 실패: 예외 → 안내 후 입력 재활성화 (chat '턴 실패' 동등) ---

def test_a_key_that_comes_while_koda_closes_does_no_harm(tmp_path):
    from textual.css.query import NoMatches
    from textual.widgets import TextArea

    async def go():
        app = _make_app(tmp_path, None)
        async with app.run_test():
            prompt = app.query_one("#prompt")
            late = TextArea.SelectionChanged(prompt.selection, prompt)
            app._running = False            # Textual says so before it takes the widgets away
            await prompt.remove()
            await app._on_message(late)
            with pytest.raises(NoMatches):
                app._refresh_picker()
    asyncio.run(go())


def test_the_language_of_the_screen_is_kept_for_the_next_start(tmp_path, home, monkeypatch):
    from koda.words import saved

    async def go():
        app = _make_app(tmp_path, None)
        told = []
        async with app.run_test(size=(120, 30)) as pilot:
            monkeypatch.setattr(app, "notify", lambda text, **kw: told.append(text))
            for command in ("/lang", "/lang EN", "/lang fr"):
                await _submit(pilot, command)
                await _wait(pilot, lambda: app.query_one("#prompt").text == "")
                await pilot.pause()
            monkeypatch.delenv("KODA_LANG")
            await _submit(pilot, "/lang en")
            assert await _wait(pilot, lambda: len(told) == 4)
        assert told == ["화면의 언어: 한국어 (바꾸기: /lang en)", "저장했지만 환경변수 KODA_LANG=ko 가 먼저입니다. 그것을 지워야 바뀝니다.", "없는 언어입니다: fr. 고를 수 있는 것: en, ko", "화면의 언어: 영어. 다음에 켤 때부터 적용됩니다."] and saved() == "en"
    asyncio.run(go())


def test_turn_failed_recovers(tmp_path):
    async def fake(task, ws, approver, on_token, on_phase, **kw):
        raise RuntimeError("boom")

    async def go():
        app = _make_app(tmp_path, fake)
        async with app.run_test() as pilot:
            await _submit(pilot, "질문")
            assert await _wait(pilot, _turn_done(app))
            footer = "\n".join(_footers(app))
            assert "✗ 실패" in footer and "RuntimeError: boom" in footer
            assert not app.query_one("#prompt").disabled
            assert not _said(app, "boom")           # it stands in front of the person, and a notice would hide the prompt
            await app._active.conv.mount(Static("\n".join(map(str, range(90)))), before=0)
            await _submit(pilot, "한 번 더")
            assert await _wait(pilot, lambda: len(_footers(app)) == 2)
            app._active.conv.scroll_home(animate=False)
            await pilot.pause()
            app._active.conv.release_anchor()
            app._active.runner.post(TurnFailed("boom"))
            assert await _wait(pilot, lambda: _said(app, "boom"))           # who reads further up hears of it
    asyncio.run(go())


def test_the_conversation_is_paged_from_the_prompt(tmp_path):
    async def go():
        app = _make_app(tmp_path, None)
        async with app.run_test(size=(90, 24)) as pilot:
            conv, prompt = app._active.conv, app.query_one("#prompt", PromptArea)
            await conv.mount(Static("\n".join(f"line {n}" for n in range(100))))
            conv.anchor()
            await pilot.pause()
            end, page, line = conv.scroll_offset.y, conv.size.height - 2, app.query_one("#activity")
            assert not line.display
            await pilot.press("pageup")
            await pilot.pause()
            assert end - conv.scroll_offset.y == page and not app._follows(conv) and prompt.has_focus and "↓ 맨 아래로 · End" in _static_text(line)
            await app._put(app._active, Static("more"))
            app._show_activity()
            assert "↓ 아래에 새 글 · End" in _static_text(line)
            await pilot.press("pageup", "pagedown", "pagedown", "pagedown")
            await pilot.pause()
            assert conv.scroll_offset.y == conv.max_scroll_y and app._follows(conv) and not line.display         # at the end it is followed again
            for key, goal in (("home", 0), ("end", conv.max_scroll_y)):
                await pilot.press(key)
                await pilot.pause()
                assert conv.scroll_offset.y == goal
            assert app._follows(conv)
            prompt.text = "\n".join(map(str, range(40)))
            await pilot.pause()
            stands = conv.scroll_offset.y
            await pilot.press("pageup")             # a long text has pages of its own
            await pilot.pause()
            assert conv.scroll_offset.y == stands
    asyncio.run(go())


# --- 턴 완료마다 메모리 판정 → 저장 알림. /exit 는 세션 저장만 ---

def test_quiet_session_is_looked_through_for_memory_once(tmp_path, monkeypatch):
    import koda.tui.app as A
    monkeypatch.setattr(A, "_REVIEW_AFTER_S", 0.2)
    reviews = []

    async def review(session, memory, settings=None):
        reviews.append(len(session.turns))
        session.reviewed = len(session.turns)
        memory.remember("함수명은 snake_case")
        return [("project", "함수명은 snake_case")]

    monkeypatch.setattr(turn_mod, "review_session", review)

    async def fake(task, ws, approver, on_token, on_phase, **kw):
        return _result(final="답변")

    async def go():
        session = Session(tmp_path)
        app = _make_app(tmp_path, fake, session=session)
        async with app.run_test() as pilot:
            await _submit(pilot, "앞으로 함수명은 snake_case 로 써")
            assert await _wait(pilot, lambda: Memory(tmp_path).items("project") == ["함수명은 snake_case"])
            assert await _wait(pilot, lambda: any("snake_case" in n.message for n in app._notifications))      # the user sees what is kept
            await asyncio.sleep(0.5)
            assert reviews == [1]
            await _submit(pilot, "/remember user 답변은 표로")
            await pilot.pause()
            assert Memory(tmp_path).items("user") == ["답변은 표로"]
            await _submit(pilot, "/exit")
            assert await _wait(pilot, lambda: app.return_value is not None)
        assert app.return_value is True and Session.load(tmp_path, session.id).reviewed == 1
    asyncio.run(go())


def test_next_request_ends_a_review(tmp_path, monkeypatch):
    import koda.tui.app as A
    monkeypatch.setattr(A, "_REVIEW_AFTER_S", 0.1)
    state = []

    async def slow(session, memory, settings=None):
        state.append("start")
        try:
            await asyncio.sleep(30)
        except asyncio.CancelledError:
            state.append("cancelled")
            raise

    monkeypatch.setattr(turn_mod, "review_session", slow)

    async def fake(task, ws, approver, on_token, on_phase, **kw):
        return _result(final="답")

    async def go():
        app = _make_app(tmp_path, fake)
        async with app.run_test(size=(120, 30)) as pilot:
            await _submit(pilot, "하나")
            assert await _wait(pilot, lambda: state == ["start"])
            assert not app._active.busy
            await _submit(pilot, "둘")
            assert await _wait(pilot, lambda: len(app._active.session.turns) == 2 and "cancelled" in state)
    asyncio.run(go())


def test_empty_answer_with_tool_calls_is_recorded(tmp_path):
    """실제로 도구를 돌린 턴은 최종 응답이 비어도 히스토리에 남는다. 안 그러면 그 작업이 통째로 사라져 다음 턴이 맥락을 잃는다."""
    async def fake(task, ws, approver, on_token, on_phase, **kw):
        kw["tool_log"].calls.append(("run_command", "python3 -m http.server 8001", True, "exit_code=1"))
        return _result(final="", empty_final=True, empty_reason="no_content", tool_calls=1)

    async def go():
        session = Session(tmp_path)
        app = _make_app(tmp_path, fake, session=session)
        async with app.run_test() as pilot:
            await _submit(pilot, "다른 포트로 서버 띄워줘")
            assert await _wait(pilot, _turn_done(app))
            assert len(session.turns) == 1                                  # 실행한 턴은 기록된다
            assert session.turns[0]["task"] == "다른 포트로 서버 띄워줘"
            assert "python3 -m http.server 8001" in session.turns[0]["record"] and "python3 -m http.server 8001" in _footers(app)[0]
            assert session.path.exists()
    asyncio.run(go())


def test_empty_answer_without_tool_calls_is_not_recorded(tmp_path):
    """도구도 안 돌고 응답도 없으면 남길 것이 없다(기존 오염 방지 유지)."""
    async def fake(task, ws, approver, on_token, on_phase, **kw):
        return _result(final="", empty_final=True, empty_reason="length_truncation", tool_calls=0)

    async def go():
        session = Session(tmp_path)
        app = _make_app(tmp_path, fake, session=session)
        async with app.run_test() as pilot:
            await _submit(pilot, "질문")
            assert await _wait(pilot, _turn_done(app))
            assert session.turns == [] and not session.path.exists()
    asyncio.run(go())


def test_failed_verdict_is_marked_in_history(tmp_path):
    """검증 실패 턴의 답변은 히스토리에 실패 표시와 함께 남아, 다음 턴이 사실로 오해하지 않는다."""
    async def fake(task, ws, approver, on_token, on_phase, **kw):
        on_token("완료했습니다. kill 로 전부 종료했습니다.")
        return _result(final="완료했습니다. kill 로 전부 종료했습니다.", route="edit", verdict="fail",
                       verify_detail="실행된 도구가 없다", tool_calls=0)

    async def go():
        session = Session(tmp_path)
        app = _make_app(tmp_path, fake, session=session)
        async with app.run_test() as pilot:
            await _submit(pilot, "프론트 백엔드 다 죽여줘")
            assert await _wait(pilot, _turn_done(app))
            assert session.turns[0]["answer"].startswith("완료했습니다.") and session.turns[0]["verdict"] == "fail"
            assert _footers(app) == ["▸ ✗ 검증을 통과하지 못함\n    실행된 도구가 없다"]
            await app._replay_history(app._active)              # and so it is when the session is opened again
            assert len(set(_footers(app))) == 1 and len(_footers(app)) == 2
    asyncio.run(go())


# --- 승인 args 미리보기 — 길이 제한 + run_command 명령 표시 + secret redaction ---

def testpreview():
    assert preview("run_command", {"command": "make build"}) == "$ make build"
    assert preview("write_file", {"path": "a", "diff": unified("", "x" * 30_000)}) == "a\n1 + " + "x" * 30_000        # nobody can agree to what is left out
    # A token goes by its shape, and what only is called a key has to be seen by whoever is asked.
    shown = preview("some_mcp_tool", {"api_key": "sk-live-a1b2c3d4e5f6g7h8", "issueKey": "PROJ-1234", "max_tokens": 4096})
    assert "a1b2c3" not in shown and "[REDACTED]" in shown and "PROJ-1234" in shown and "4096" in shown


# --- 텍스트 선택 활성 + 마크다운 표 클릭 안전 (과거 textual 8.2.8 크래시 회귀 감시) ---

def test_select_enabled_and_table_click_safe(tmp_path):
    """선택을 켠 상태에서 표 셀 클릭이 앱을 죽이지 않아야 한다. 과거 이 경로가 고아 위젯 hit-test 로 죽어 선택을 껐던 적이 있다."""
    assert KodaTui.ALLOW_SELECT is True

    # 뷰포트(100x40) 안에 표 전체가 보이는 크기 — 스크롤 밖 셀은 pilot.click 이 OutOfBounds
    table_md = "| 항목 | 값 |\n| --- | --- |\n" + "\n".join(f"| r{i} | {i} |" for i in range(4))

    async def fake(task, ws, approver, on_token, on_phase, **kw):
        on_token(table_md)
        return _result(final=table_md)

    async def go():
        app = _make_app(tmp_path, fake)
        async with app.run_test(size=(100, 40)) as pilot:
            await _submit(pilot, "표로 정리해줘")
            assert await _wait(pilot, _turn_done(app))
            cells = app.query(".cell")
            assert cells, "마크다운 표 셀이 렌더링되어야 한다"
            await pilot.click(".cell")   # 선택 활성 상태에서 표 클릭이 안전해야 한다
            await pilot.pause()
            assert not app.query_one("#prompt").disabled  # 앱 생존 확인
    asyncio.run(go())


# --- 슬래시 커맨드 디스패치 ---

def test_slash_commands_do_not_trigger_turn(tmp_path):
    """/help·알 수 없는 명령은 run_task(턴)를 실행하지 않고, 일반 텍스트만 턴을 돈다."""
    calls = {"n": 0}

    async def fake(task, ws, approver, on_token, on_phase, **kw):
        calls["n"] += 1
        on_token("답")
        return _result("완료")

    async def go():
        app = _make_app(tmp_path, fake)
        async with app.run_test() as pilot:
            await _submit(pilot, "/help")
            await pilot.pause()
            await pilot.press("escape")
            await _submit(pilot, "/nope")          # 알 수 없는 명령
            await pilot.pause()
            assert calls["n"] == 0                  # 슬래시 커맨드는 턴을 실행하지 않는다
            assert app.query_one("#prompt").text == "/nope"     # nothing that was typed gets lost
            await _submit(pilot, "안녕")             # 일반 텍스트 → 턴
            assert await _wait(pilot, _turn_done(app))
            assert calls["n"] == 1

    asyncio.run(go())


def test_words_a_command_cannot_use_are_not_passed_over(tmp_path):
    async def go():
        app = _make_app(tmp_path, None)
        async with app.run_test() as pilot:
            for line, why in (("/undo 최근 두 개", "skip 만"), ("/clear 하고 새로 만들어줘", "쓰지 않습니다"), ("/thinking on", "show 또는 hide 만")):
                sessions = len(app._runs)
                await _submit(pilot, line)
                assert await _wait(pilot, lambda: any(why in n.message for n in app._notifications))
                assert app.query_one("#prompt").text == line and len(app._runs) == sessions         # nothing was done, and nothing that was typed gets lost
                app.query_one("#prompt").text = ""
            await _submit(pilot, "/thinking hide")
            assert await _wait(pilot, lambda: not app._thinking_visible)

    asyncio.run(go())


def test_request_that_begins_with_a_path_is_no_command(tmp_path):
    from textual.events import Paste
    seen = []

    async def fake(task, ws, approver, on_token, on_phase, **kw):
        seen.append(task)
        return _result("답")

    async def go():
        app = _make_app(tmp_path, fake)
        async with app.run_test() as pilot:
            prompt = app.query_one("#prompt")
            prompt.focus()
            await pilot.pause()
            app.post_message(Paste("/Users/me/Desktop/screenshot.png"))         # a file dropped on the terminal
            await pilot.pause()
            await pilot.press("space", "a", "enter")
            assert await _wait(pilot, lambda: seen == ["/Users/me/Desktop/screenshot.png a"])
    asyncio.run(go())


def test_slash_clear_starts_new_thread(tmp_path):
    """/clear 는 새 스레드로 진입한다: 화면·세션 히스토리 초기화 + 새 세션 id. 이전 세션은 --resume 로 복구 가능."""

    async def fake(task, ws, approver, on_token, on_phase, **kw):
        on_phase("read")
        on_token("답변")
        return _result("완료")

    async def go():
        app = _make_app(tmp_path, fake)
        async with app.run_test() as pilot:
            await _submit(pilot, "안녕")
            assert await _wait(pilot, _turn_done(app))
            old_id = app.runner.session.id
            assert app.runner.session.turns                      # 턴 후 기록 존재
            conv = app._active.conv
            assert len(conv.children) > 0
            await _submit(pilot, "/clear")
            assert await _wait(pilot, lambda: app._active.conv is not conv)   # 새 세션은 자기 대화 영역을 갖는다
            assert not _conv_types(app)
            assert app.runner.session.id != old_id               # 새 세션(스레드)
            assert app.runner.session.turns == []                # 대화 맥락 초기화
            assert Session.load(tmp_path, old_id).turns           # 이전 세션은 저장됨(복구 가능)
            empty = app._active_id
            await _submit(pilot, "/clear")                       # nothing has been said here yet, so this one is as good as a new one
            await pilot.pause()
            assert app._active_id == empty and len(app._runs) == 2

    asyncio.run(go())


# --- 과정 가시화 (제목 템플릿 · 콜백 핸들러 · 스텝 줄 렌더) ---

def test_a_call_is_told_by_its_tool_and_what_it_is_about():
    line = lambda tool, args: title_of(tool, about(tool, args))
    assert line("read_file", {"path": "a.py", "limit": 3}) == "읽기 · a.py"
    assert line("run_command", {"command": "pytest\n  -q"}) == "명령 · pytest -q"
    assert line("run_command", {"command": "pytest -q", "description": "전체 테스트"}) == "명령 · 전체 테스트"
    assert line("some_server_tool", {"limit": 3, "query": "koda", "lang": "ko"}) == "some_server_tool · koda"
    assert line("read_file", {}) == "읽기" and line("some_server_tool", {}) == "some_server_tool"


def test_tool_step_mounts_in_group_and_finishes(tmp_path):
    # ToolStart → ProcessGroup 안에 StepLine(진행 -run) mount, ToolEnd → 같은 줄 finish(-ok + 요약 ⎿ + 출력).
    async def go():
        app = _make_app(tmp_path, None)
        async with app.run_test() as pilot:
            app.post_message(ToolStart("r1", "run_command", "pytest -q"))
            assert await _wait(pilot, lambda: bool(app.query(StepLine)))
            step = app.query_one(StepLine)
            assert step.parent.parent is app.query_one(ProcessGroup) and not app.query_one(ProcessGroup).collapsed
            assert "⏺ 명령 · pytest -q" in step.title.plain and step.has_class("-run") and step.collapsed
            app.post_message(ToolEnd("r1", "exit_code=0\n3 passed\n", ok=True, name="run_command"))
            assert await _wait(pilot, lambda: app.query_one(StepLine).has_class("-ok"))
            assert "⎿ 3 passed" in step.title.plain and "3 passed" in _static_text(step._body)
            assert gist("exit_code=0\n..      [100%]\n") == ".. [100%]"   # 공백 정규화
            assert gist("exit_code=1\ncollected 2 items\n\n1 failed, 1 passed\n(koda: this command was started before the edits above)") == "exit_code=1 · 1 failed, 1 passed"        # a program says at its end how it went
            assert gist("exit_code=0\n# Tips\n```\nsplit\n```\n") == "split"
            assert app._active.turn.steps == {}                  # 매칭 후 dict 에서 pop
    asyncio.run(go())


def test_tool_end_unknown_run_id_ignored(tmp_path):
    # 매칭되는 start 가 없는 ToolEnd 는 예외 없이 무시된다(.pop(id, None) 방어).
    async def go():
        app = _make_app(tmp_path, None)
        async with app.run_test() as pilot:
            app.post_message(ToolEnd("no-such-id", "출력", ok=True))
            await pilot.pause()
            assert not app.query(StepLine) and not app.query(ProcessGroup)   # 유령 위젯·크래시 없음
            assert not app._close_requested               # 앱 생존
    asyncio.run(go())


def test_orphan_steps_finished_on_turn_end(tmp_path):
    # 턴이 툴 도중 죽어 ToolEnd 가 안 오면(_end_turn) 미완 스텝(단독·탐색 병합 모두)을 '중단됨' 실패로 마감한다.
    async def go():
        app = _make_app(tmp_path, None)
        async with app.run_test() as pilot:
            app.post_message(ToolStart("r1", "run_command", "pytest"))
            app.post_message(ToolStart("r2", "read_file", "a.py"))
            assert await _wait(pilot, lambda: len(app.query(StepLine)) == 2)
            assert all(st.has_class("-run") for st in app.query(StepLine))
            app._end_turn(app._active)                                     # 턴 종료 공통 경로
            await pilot.pause()
            for st in app.query(StepLine):
                assert st.has_class("-fail") and "중단됨" in _static_text(st._body)
            assert app._active.turn.steps == {}
    asyncio.run(go())


def test_the_screen_masks_keys_and_leaves_code_as_it_is():
    posted: list = []
    ToolActivityHandler(posted.append).on_tool_end("@@ -1 +1 @@\n-API_KEY=sk-secret123\n+API_KEY=sk-secret456\n+max_tokens: int = 4096\n", run_id="r")
    assert "sk-secret" not in posted[0].output and posted[0].output.endswith("+max_tokens: int = 4096\n")


def test_output_with_many_empty_lines_does_not_hold_up_the_screen():
    # A pattern runs without letting go of the interpreter, so while it does the whole TUI stands still, Ctrl+C included.
    posted: list = []
    start = time.process_time()
    ToolActivityHandler(posted.append).on_tool_end("start\n" + "\n" * 12_000 + "end\n", run_id="r")
    ToolActivityHandler(posted.append).on_tool_end("API_KEY=sk-secret123\n" + "x" * 20_000_000, run_id="r")
    assert time.process_time() - start < 0.5
    assert all("sk-secret123" not in m.output and len(m.output) < 20_100 for m in posted) and "API_KEY=[REDACTED]" in posted[1].output


# --- 세그먼트 스트림: 산문↔툴 시간순 인터리브 ---

def _conv_types(app):
    return [type(c).__name__ for c in app._active.conv.children if not isinstance(c, Welcome)]


def test_prose_tool_interleave_order(tmp_path):
    # 산문① → 툴 → 산문② 순으로 이벤트가 오면 대화가 [Markdown, ProcessGroup, Markdown] 으로 쌓인다.
    async def go():
        app = _make_app(tmp_path, None)
        async with app.run_test() as pilot:
            app.post_message(TokenChunk("산문①"))
            assert await _wait(pilot, lambda: bool(app._active.conv.query("Markdown")))
            app.post_message(ToolStart("r1", "read_file", "a.py"))
            assert await _wait(pilot, lambda: bool(app.query(StepLine)))
            app.post_message(ToolEnd("r1", "출력", ok=True))
            app.post_message(TokenChunk("산문②"))
            assert await _wait(pilot, lambda: len(app._active.conv.query("Markdown")) == 2)
            assert _conv_types(app) == ["Markdown", "ProcessGroup", "Markdown"]
            assert await _wait(pilot, lambda: _written(app._active) == "산문①산문②")
    asyncio.run(go())


def test_retry_drops_the_text_and_keeps_the_steps(tmp_path):
    # The agent goes on in the same conversation, so what its tools did stays on screen. Only the reply that does not count goes away.
    async def go():
        app = _make_app(tmp_path, None)
        async with app.run_test() as pilot:
            app.post_message(ToolStart("r1", "read_file", "a.py"))
            app.post_message(TokenChunk("버릴 산문"))
            assert await _wait(pilot, lambda: bool(app._active.conv.query("Markdown")))
            app.post_message(PhaseEvent("sent_back:no_work"))
            assert await _wait(pilot, lambda: not app._active.conv.query("Markdown"))
            assert app.query(ProcessGroup) and _written(app._active) == ""
            assert "r1" in app._active.turn.steps                 # its result can still arrive
            app.post_message(ToolEnd("r1", "ok"))
            assert await _wait(pilot, lambda: not app._active.turn.steps)
    asyncio.run(go())


# --- 질의 입력창: 다중행(Alt+Enter 줄바꿈)·Enter 제출·maximize 차단 (#21·#22) ---

def test_prompt_newline_keys_insert_no_submit(tmp_path):
    # Alt+Enter·Shift+Enter·Ctrl+J 는 제출이 아니라 줄바꿈 — 턴이 시작되지 않고 개행만 들어간다.
    async def go():
        app = _make_app(tmp_path, run_task_fn=None)
        async with app.run_test() as pilot:
            inp = app.query_one("#prompt", PromptArea)
            for key in ("alt+enter", "shift+enter", "ctrl+j"):
                inp.focus()
                inp.text = "x"
                await pilot.pause()
                await pilot.press(key)
                await pilot.pause()
                assert "\n" in inp.text, key       # 줄바꿈 삽입
                assert not app._active.busy               # 제출 안 됨(턴 미시작)
            assert not app._active.conv.query(".turn-footer")
    asyncio.run(go())


def test_prompt_enter_submits_multiline(tmp_path):
    # Enter 는 개행 포함 다중행 원문을 그대로 제출한다.
    seen = {}

    async def fake(task, ws, approver, on_token, on_phase, **kw):
        seen["task"] = task
        on_token("ok")
        return _result(final="ok")

    async def go():
        app = _make_app(tmp_path, fake)
        async with app.run_test() as pilot:
            inp = app.query_one("#prompt", PromptArea)
            inp.focus()
            await pilot.pause()
            inp.text = "첫 줄\n둘째 줄"
            await pilot.press("enter")
            assert await _wait(pilot, _turn_done(app))
            assert seen["task"] == "첫 줄\n둘째 줄"
            assert inp.text == ""            # 제출 후 입력창 비움
    asyncio.run(go())


def test_ctrl_p_finds_all_commands_by_what_they_do(tmp_path):
    async def go():
        app = _make_app(tmp_path, None)
        async with app.run_test(size=(120, 40)) as pilot:
            names = [name for name, *_ in app.finds]
            assert {"/undo", "/model", "/theme", "/help", "/exit"} <= set(names) and "/quit" not in names and len(set(names)) == len(names)         # nothing that puts one widget over the whole window (#21)
            await pilot.press("ctrl+p", *"모델")
            found = app.screen.query_one("CommandList")
            assert await _wait(pilot, lambda: "/model" in [option.hit.text for option in found.options])
            await pilot.press("escape", "escape")
            await _wait(pilot, lambda: len(app.screen_stack) == 1)
            app.takes("/rename")            # one that needs words stops at the prompt
            assert app.query_one("#prompt").text == "/rename "
            app.query_one("#prompt").clear()
            app.takes("/status")
            assert await _wait(pilot, lambda: type(app.screen).__name__ == "InfoScreen")
    asyncio.run(go())


def test_prompt_autogrows_capped(tmp_path):
    # 내용에 따라 높이 자동 성장하되 max-height 로 상한(초과분 내부 스크롤).
    async def go():
        app = _make_app(tmp_path, run_task_fn=None)
        async with app.run_test(size=(80, 30)) as pilot:
            inp = app.query_one("#prompt", PromptArea)
            inp.text = "한 줄"
            await pilot.pause()
            h1 = inp.outer_size.height
            inp.text = "\n".join(f"줄 {i}" for i in range(20))
            await pilot.pause()
            h20 = inp.outer_size.height
            assert h20 > h1        # 성장
            assert h20 <= 10       # max-height 상한
    asyncio.run(go())


def test_ctrl_c_once_cancels_turn_twice_exits(tmp_path):
    # Ctrl+C 1회: 진행 중인 턴을 끊고(부분 답변 미저장) 앱은 살아 있다. 2초 안에 2회: 세션 저장 후 종료.
    cancelled = []

    async def fake(task, ws, approver, on_token, on_phase, **kw):
        if task == "빠른 질문":
            on_token("답변")
            return _result(final="답변")
        on_token("긴 답변 시작")
        try:
            await asyncio.sleep(30)
        except asyncio.CancelledError:
            cancelled.append(task)
            raise
        return _result(final="끝")

    async def go():
        session = Session(tmp_path)
        app = _make_app(tmp_path, fake, session=session)
        async with app.run_test(size=(100, 30)) as pilot:
            await _submit(pilot, "빠른 질문")
            assert await _wait(pilot, _turn_done(app))
            await _submit(pilot, "긴 질문")
            assert await _wait(pilot, lambda: app._active.busy and app.runner._turn is not None and "긴 답변" in _written(app._active))
            inp = app.query_one("#prompt", PromptArea)
            inp.text = "hi"
            inp.selection = Selection((0, 0), (0, 2))
            await pilot.press("ctrl+c")         # copies what is selected, as docs/tui.md says of all that is dragged over
            assert app._active.busy and app.clipboard == "hi" and not inp.selected_text
            await pilot.press("ctrl+c")
            assert await _wait(pilot, lambda: not app._active.busy and cancelled == ["긴 질문"])
            footers = _footers(app)
            assert any("■ 중단함" in f for f in footers) and not app._exit
            assert len(session.turns) == 1                      # 중단된 턴은 히스토리에 없다
            await asyncio.sleep(2.2)                            # 연타 창이 지난 뒤
            await pilot.press("ctrl+c")                         # 대기 중 1회: 예고만
            await pilot.pause()
            assert not app._exit
            await pilot.press("ctrl+c")                         # 2초 안에 2회: 종료
            assert await _wait(pilot, lambda: app.return_value is not None)
        assert app.return_value is True and session.path.exists()
    asyncio.run(go())


def test_esc_pressed_twice_stops_the_answer_and_never_koda(tmp_path):
    async def fake(task, ws, approver, on_token, on_phase, **kw):
        on_token("긴 답변")
        await asyncio.sleep(60)

    async def go():
        app = _make_app(tmp_path, fake, session=Session(tmp_path))
        async with app.run_test(size=(100, 30)) as pilot:
            await _submit(pilot, "긴 질문")
            assert await _wait(pilot, lambda: app._active.busy and app.runner._turn is not None and "긴 답변" in _written(app._active))
            await pilot.press("escape")
            assert await _wait(pilot, lambda: "한 번 더 Esc: 중단" in _static_text(app.query_one("#activity"))) and app._active.busy and not app._notifications
            await pilot.press("escape")
            assert await _wait(pilot, lambda: not app._active.busy) and any("■ 중단함" in f for f in _footers(app))
            for _ in range(3):          # with nothing to stop it does nothing
                await pilot.press("escape")
            assert not app._exit and app.return_value is None
    asyncio.run(go())


@pytest.mark.parametrize("how", ["/exit", "/clear", "ctrl+c"])
def test_session_that_was_only_opened_is_not_written_back(tmp_path, how):
    saved = Session(tmp_path)
    saved.add_turn("월요일", "답")
    saved.save()

    async def go():
        app = _make_app(tmp_path, None)
        async with app.run_test(size=(120, 30)) as pilot:
            await app._switch_to(saved.id)
            other = Session.load(tmp_path, saved.id)        # another window goes on with it
            other.add_turn("화요일", "답")
            other.save()
            if how == "ctrl+c":
                await pilot.press("ctrl+c", "ctrl+c")
            else:
                await _submit(pilot, how)
            assert await _wait(pilot, lambda: app.return_value is not None or app._active_id != saved.id)
    asyncio.run(go())
    assert [t["task"] for t in Session.load(tmp_path, saved.id).turns] == ["월요일", "화요일"]


def test_turn_that_could_not_be_saved_is_tried_again_at_the_end(tmp_path, monkeypatch):
    save = Session.save
    broken = {"disk": True}

    def full(self):
        if broken["disk"] and not self.begun:
            raise OSError("disk full")
        return save(self)

    async def fake(task, ws, approver, on_token, on_phase, **kw):
        return _result(final="답")

    async def go():
        monkeypatch.setattr(Session, "save", full)
        session = Session(tmp_path)
        app = _make_app(tmp_path, fake, session=session)
        async with app.run_test(size=(120, 30)) as pilot:
            await _submit(pilot, "하나")
            assert await _wait(pilot, _turn_done(app)) and Session.load(tmp_path, session.id).begun
            broken["disk"] = False
            await _submit(pilot, "/exit")
            assert await _wait(pilot, lambda: app.return_value is not None)
        assert [t["answer"] for t in Session.load(tmp_path, session.id).turns] == ["답"]
    asyncio.run(go())


@pytest.mark.parametrize("unsaved", [False, True])
def test_the_end_says_whether_the_session_was_saved(tmp_path, monkeypatch, capsys, unsaved):
    from types import SimpleNamespace

    import koda.config
    import koda.tui.app as A

    def no_settings():
        raise ValueError        # nothing here may look for a server

    def run(self):
        self.runner.session.add_turn("하나", "답")
        self.runner.unsaved = unsaved

    monkeypatch.setattr(koda.config, "load_model_settings", no_settings)
    monkeypatch.setattr(A.KodaTui, "run", run)
    assert A.run_tui(SimpleNamespace(workspace=str(tmp_path), resume=None, go_on=False, no_mcp=True, mcps_dir=None, yolo=False)) == 0
    said = capsys.readouterr().err
    assert ("저장하지 못했습니다" in said) is unsaved and ("세션 저장됨" in said) is not unsaved


def test_closing_does_not_wait_for_a_review_or_a_server(tmp_path, monkeypatch):
    import koda.tui.app as A
    monkeypatch.setattr(A, "_REVIEW_AFTER_S", 0.05)
    state = []

    async def slow(*a, **k):
        state.append(1)
        await asyncio.sleep(20)

    monkeypatch.setattr(turn_mod, "review_session", slow)
    monkeypatch.setattr(A, "connect_mcp", slow)

    async def fake(task, ws, approver, on_token, on_phase, **kw):
        return _result(final="답")

    async def pilot(p):
        await _submit(p, "하나")
        assert await _wait(p, lambda: len(state) == 2)
        state.append(time.monotonic())
        await p.press("ctrl+q")

    app = KodaTui(Workspace(tmp_path), Session(tmp_path), Memory(tmp_path), [tmp_path], auto_yes=True, run_task_fn=fake)
    app.run(headless=True, auto_pilot=pilot)            # returns when every thread of the app has ended
    assert time.monotonic() - state[-1] < 5


# --- 편집 도구 diff 색상 렌더 + name 전파 + redaction (TUI_DIFF_RENDER) ---

def _body_content(block):
    return block._body._Static__content   # Static 이 update() 로 받은 원본 renderable


def test_tool_diff_render_branch_and_name(tmp_path):
    # 편집 도구 성공 diff → Group(요약 Text + Syntax), 비편집/실패 → 평문. name 이 렌더 분기를 가른다.
    async def go():
        app = _make_app(tmp_path, run_task_fn=None)
        async with app.run_test() as pilot:
            b = StepLine("수정 · a.py", "edit_file")           # as below the line of a sub-agent
            await app._active.conv.mount(b)
            b.finish("Edited: a.py (+1/-1)", True, "@@ -1 +1 @@\n-x = 1\n+x = 10")
            assert type(_body_content(b)).__name__ == "Diff" and "⎿ +1 -1" in b.title.plain

            # 비편집 도구: 내용에 @@ 가 있어도 이름으로 차단 → 평문(false positive 방지)
            app.post_message(ToolStart("r2", "run_command", "git diff"))
            assert await _wait(pilot, lambda: len(app.query(StepLine)) == 2)
            b2 = app.query(StepLine)[1]
            app.post_message(ToolEnd("r2", "내용\n@@ 이건 diff 아님", ok=True, name="run_command"))
            await pilot.pause()
            assert isinstance(_body_content(b2), str)

            # 편집 도구지만 실패 메시지(비diff) → 평문
            app.post_message(ToolStart("r3", "edit_file", "b"))
            app.post_message(ToolEnd("r3", "오류: old was not found in b.\nMost similar lines:", ok=False, name="edit_file"))
            assert await _wait(pilot, lambda: len(app.query(StepLine)) == 3)
            b3 = app.query(StepLine)[2]
            assert isinstance(_body_content(b3), str)
    asyncio.run(go())


# --- /resume: 저장된 세션으로 교체 + 이력 재생 ---

def test_resume_command_replays_history_and_switches_session(tmp_path):
    saved = Session(tmp_path, session_id="old1")
    saved.add_turn("이전 질문", "이전 답변")
    saved.save()

    async def fake_run_task(task, ws, approver, on_token, on_phase=None, **kw):
        return _result(final="새 답")

    app = _make_app(tmp_path, fake_run_task)

    async def run():
        async with app.run_test() as pilot:
            await _submit(pilot, "/resume old1")
            assert await _wait(pilot, lambda: app.runner.session.id == "old1")
            conv = app._active.conv
            texts = [_static_text(w) for w in conv.query(".user-turn")]
            assert texts == ["이전 질문"]                      # 이전 user 턴이 화면에 재생됨
            assert len(conv.query(".answer")) == 1               # assistant 답변도 재생됨
            assert app.runner.session.id == "old1"
            # 이어서 대화하면 재개한 세션에 턴이 쌓인다
            await _submit(pilot, "이어서")
            assert await _wait(pilot, lambda: len(app.runner.session.turns) == 2 and not app._active.busy)         # a turn is on record from its start
            assert app.runner.session.turns[-1]["answer"] == "새 답"

    asyncio.run(run())


def test_resume_unknown_id_keeps_current_session(tmp_path):
    app = _make_app(tmp_path, None)
    cur = app.runner.session.id

    async def run():
        async with app.run_test() as pilot:
            await _submit(pilot, "/resume nope")
            await pilot.pause()
            assert app.runner.session.id == cur and not app._active.busy

    asyncio.run(run())


# --- 드래그 선택 → 클립보드 복사 ---

def test_drag_selection_copies_to_clipboard(tmp_path):
    async def fake(task, ws, approver, on_token, on_phase, **kw):
        on_token("복사대상텍스트")
        return _result("복사대상텍스트")

    copied: list[str] = []

    async def go():
        app = _make_app(tmp_path, fake)
        app.copy_to_clipboard = copied.append          # OSC 52 대신 기록만
        async with app.run_test(size=(100, 30)) as pilot:
            await _submit(pilot, "질문")
            assert await _wait(pilot, _turn_done(app))
            md, places = app._active.conv.query(".answer").first(), []
            assert await _wait(pilot, lambda: places.append(md.region) or len(places) > 3 and len(set(places[-3:])) == 1 and md.region.height > 0)         # where it stays
            r = md.region
            await pilot.mouse_down(offset=(r.x, r.y))
            await pilot.hover(offset=(r.x + 6, r.y))
            await pilot.mouse_up(offset=(r.x + 6, r.y))
            assert await _wait(pilot, lambda: bool(copied))
            # 드래그 구간만큼(한글은 2셀/자) 앞에서부터 잘린 텍스트가 복사된다
            assert copied[0] and "복사대상텍스트".startswith(copied[0])
            # Ctrl+C: 선택이 남아 있으면 복사(종료 아님)
            n = len(copied)
            await pilot.press("ctrl+c")
            await pilot.pause()
            assert len(copied) == n + 1 and not app._close_requested
    asyncio.run(go())


# --- 사고 블록: LLM 호출 완료 시 접힌 블록을 본문 앞에 ---

def test_reasoning_step_lands_in_group_before_open_prose(tmp_path):
    async def fake(task, ws, approver, on_token, on_phase, **kw):
        on_token("본문")
        await asyncio.sleep(0.6)      # 단락이 열린 채로 사고가 도착하는 창을 확보한다
        return _result("본문")

    async def go():
        app = _make_app(tmp_path, fake)
        async with app.run_test(size=(100, 30)) as pilot:
            await _submit(pilot, "질문")
            assert await _wait(pilot, lambda: app._active.turn.prose_md is not None)   # 산문 세그먼트가 열린 뒤
            app.post_message(ReasoningEnd("이 질문은 단순하다. 바로 답한다."))
            assert await _wait(pilot, lambda: bool(app.query(ReasoningStep)))   # 메시지 처리 완료까지
            assert await _wait(pilot, _turn_done(app))
            kinds = _conv_types(app)
            assert kinds.index("ProcessGroup") < kinds.index("Markdown")        # 사고 그룹이 본문보다 앞
            step = app.query_one(ReasoningStep)
            assert step.collapsed and step.title.plain == "∙ 이 질문은 단순하다. 바로 답한다."
            assert "바로 답한다" in _static_text(step._body)
            group = app.query_one(ProcessGroup)
            assert group.collapsed and str(group.title).startswith("생각 1 · ")   # 완료 후 접힘

    asyncio.run(go())


def test_tool_activity_handler_posts_reasoning_on_llm_end():
    from types import SimpleNamespace
    posted = []
    h = ToolActivityHandler(posted.append)
    msg = SimpleNamespace(additional_kwargs={"reasoning_content": "  생각 중  "})
    h.on_llm_end(SimpleNamespace(generations=[[SimpleNamespace(message=msg)]]), run_id="r1")
    h.on_llm_end(SimpleNamespace(generations=[[SimpleNamespace(message=SimpleNamespace(additional_kwargs={}))]]), run_id="r2")
    assert len(posted) == 1 and isinstance(posted[0], ReasoningEnd) and posted[0].text == "생각 중"


def test_reasoning_step_of_next_turn_stays_in_that_turn(tmp_path):
    # 3턴의 사고 블록이 2턴 단락 앞에 끼어들던 버그: 턴 시작·단락 종료 때 기준점을 비워야 한다.
    calls = {"n": 0}

    async def fake(task, ws, approver, on_token, on_phase, **kw):
        calls["n"] += 1
        if calls["n"] == 2:
            await asyncio.sleep(0.3)   # 2턴: 본문 토큰 전에 사고가 먼저 도착하는 상황을 만든다
        on_token(f"본문{calls['n']}")
        return _result(f"본문{calls['n']}")

    async def go():
        app = _make_app(tmp_path, fake)
        async with app.run_test(size=(100, 40)) as pilot:
            await _submit(pilot, "첫 질문")
            assert await _wait(pilot, _turn_done(app))
            await _submit(pilot, "둘째 질문")
            assert await _wait(pilot, lambda: app._active.busy)
            app.post_message(ReasoningEnd("둘째 턴의 사고"))      # 아직 본문 토큰 없음
            assert await _wait(pilot, lambda: bool(app.query(ReasoningStep)))
            assert await _wait(pilot, _turn_done(app))
            conv = app._active.conv
            kinds = _conv_types(app)
            i_q2 = [i for i, w in enumerate(w for w in conv.children if not isinstance(w, Welcome)) if "둘째 질문" in _static_text(w)][0]
            i_group = kinds.index("ProcessGroup")
            assert i_group > i_q2, kinds                      # 둘째 질의 뒤 = 둘째 턴 영역
            assert kinds[i_group:].count("Markdown") == 1     # 그 뒤에 둘째 턴 본문만 온다

    asyncio.run(go())


def test_explore_merge_and_split_rules(tmp_path):
    # 연속 탐색은 한 줄에 누적되고, 편집 도구가 오면 새 줄이 된다. 실패는 세기만 한다.
    async def go():
        app = _make_app(tmp_path, None)
        async with app.run_test(size=(120, 40)) as pilot:
            app.post_message(ToolStart("r1", "read_file", "a.py"))
            app.post_message(ToolStart("r2", "read_file", "b.py"))
            app.post_message(ToolStart("r3", "search_text", "add"))
            app.post_message(ToolStart("r4", "run_readonly_command", "ls -la"))
            assert await _wait(pilot, lambda: app.query(ExploreStep) and len(app.query_one(ExploreStep).labels) == 4)
            ex = app.query_one(ExploreStep)
            assert ex.title.plain == "⏺ 탐색 · 읽기 a.py, b.py · 검색 add · 명령 ls -la"
            for rid in ("r1", "r2", "r3", "r4"):
                app.post_message(ToolEnd(rid, f"{rid} 출력", ok=True))
            assert await _wait(pilot, lambda: ex.has_class("-ok"))
            assert "--- 읽기 · b.py\nr2 출력" in _static_text(ex._body)

            app.post_message(ToolStart("r5", "edit_file", "a.py"))          # 편집은 병합을 끊는다
            app.post_message(ToolEnd("r5", "Edited: a.py", ok=True, name="edit_file"))
            app.post_message(ToolStart("r6", "read_file", "c.py"))
            assert await _wait(pilot, lambda: len(app.query(StepLine)) == 3)
            steps = list(app.query(StepLine))
            assert [type(s).__name__ for s in steps] == ["ExploreStep", "StepLine", "ExploreStep"]
            app.post_message(ToolEnd("r6", "오류: No such file: c.py.", ok=False))                 # a look that failed is counted, and nothing else
            assert await _wait(pilot, lambda: steps[2].has_class("-ok")) and steps[2].failures == 1
            app.post_message(ReasoningEnd("다음 라운드"))                  # 사고(새 LLM 라운드)도 병합을 끊는다
            app.post_message(ToolStart("r8", "read_file", "e.py"))
            assert await _wait(pilot, lambda: len(app.query(ExploreStep)) == 3)
            assert [type(s).__name__ for s in app.query(StepLine)][-3:] == ["ExploreStep", "ReasoningStep", "ExploreStep"]
            assert len(app.query(ProcessGroup)) == 1                          # 그룹은 스텝 구간당 하나
    asyncio.run(go())


def test_older_steps_of_a_long_turn_fold_while_it_goes_on(tmp_path):
    async def go():
        app = _make_app(tmp_path, None)
        async with app.run_test(size=(120, 40)) as pilot:
            for i in range(ProcessGroup.FULL + 3):
                app.post_message(ToolStart(f"r{i}", "run_command", f"pytest tests/test_{i}.py"))
                if i != ProcessGroup.FULL - 1:                      # one is still running when the group is full
                    app.post_message(ToolEnd(f"r{i}", "exit_code=0", name="run_command"))
            app.post_message(ToolEnd(f"r{ProcessGroup.FULL - 1}", "exit_code=0", name="run_command"))
            app.post_message(ToolStart("last", "run_command", "make"))
            assert await _wait(pilot, lambda: len(app.query(StepLine)) == ProcessGroup.FULL + 4)
            first, second = app.query(ProcessGroup)
            assert first.collapsed and str(first.title).startswith(f"명령 {ProcessGroup.FULL + 3} · ")
            assert not second.collapsed and [s.title.plain for s in second.query(StepLine)] == ["⏺ 명령 · make"]
    asyncio.run(go())


def test_thinking_toggle_hides_reasoning_steps(tmp_path):
    async def go():
        app = _make_app(tmp_path, None)
        async with app.run_test() as pilot:
            app.post_message(ReasoningEnd("첫 사고"))
            assert await _wait(pilot, lambda: bool(app.query(ReasoningStep)))
            await _submit(pilot, "/thinking hide")
            assert await _wait(pilot, lambda: not app.query_one(ReasoningStep).display)
            app.post_message(ReasoningEnd("둘째 사고"))
            await pilot.pause()
            assert len(app.query(ReasoningStep)) == 1                         # 끈 동안은 만들지 않는다
            await _submit(pilot, "/thinking")                                 # 인자 없으면 토글
            assert await _wait(pilot, lambda: app.query_one(ReasoningStep).display)
            assert "/thinking" in app._commands
    asyncio.run(go())


def test_click_on_detached_paragraph_does_not_crash(tmp_path):
    # 스트리밍 재렌더로 떼어진 문단이 컴포지터 맵에 남은 채 클릭되면 textual 선택 코드가 parent=None 으로 죽는다. koda 화면은 그 클릭을 버린다.
    from textual import events

    async def go():
        app = _make_app(tmp_path, None)
        async with app.run_test(size=(100, 30)) as pilot:
            for n in range(3, 9):
                app.post_message(TokenChunk(f"문단 {n}입니다.\n\n둘째 문단입니다.\n\n"))
                assert await _wait(pilot, lambda: len(app.query("MarkdownParagraph")) >= 2)
                await pilot.pause()
                para = app.query("MarkdownParagraph")[-1]
                region = app.screen.find_widget(para).region
                x, y = region.x + 2, region.y
                await para.remove()
                hit, _ = app.screen.get_widget_and_offset_at(x, y)
                if hit is para and not hit.is_attached:                 # 전제: 맵이 아직 옛 문단을 가리킨다. 느린 기계에서는 그 사이에 다시 그려질 때가 있다
                    break
            else:
                raise AssertionError("the screen was always redrawn in time")
            app.screen._forward_event(events.MouseDown(None, x=x, y=y, delta_x=0, delta_y=0, button=1,
                                                       shift=False, meta=False, ctrl=False, screen_x=x, screen_y=y))
            await pilot.pause()
            assert app.screen._select_state is None and not app._exit    # 크래시 없음
    asyncio.run(go())


def test_mcp_connects_in_background_and_panel_toggles(tmp_path, monkeypatch):
    # 시작 시 stderr 로그 없이 백그라운드로 붙고, 상태줄에 도구 수가 뜨며, /mcp 화면에서 Space 로 끄면 다음 턴의 도구 목록에서 빠진다.
    from types import SimpleNamespace

    import koda.tui.app as A
    from koda.mcp import McpServer

    async def fake_connect(dirs, timeout=20.0, cwd=None, **kw):
        return [McpServer("ctx", "project", {"url": "http://c", "transport": "streamable_http"},
                          tools=[SimpleNamespace(name="query-docs", description="문서 조회")]),
                McpServer("bad", "user", {"url": "http://b", "transport": "streamable_http"}, error="TimeoutError: 20s")]

    monkeypatch.setattr(A, "connect_mcp", fake_connect)

    async def fake_connect_server(server, timeout=20.0):
        server.tools, server.error = [SimpleNamespace(name="query-docs", description="문서 조회")], ""
        return server

    async def fake_disconnect(server):
        server.tools = []
        return server

    monkeypatch.setattr(A, "connect_server", fake_connect_server)
    monkeypatch.setattr(A, "disconnect_server", fake_disconnect)

    async def go():
        app = KodaTui(Workspace(tmp_path), Session(tmp_path), Memory(tmp_path), [tmp_path / "mcps"], auto_yes=True)
        async with app.run_test(size=(110, 35)) as pilot:
            assert await _wait(pilot, lambda: not app._mcp_connecting)
            assert len(app.runner.mcp_tools) == 1
            assert "mcp 1 (실패 1)" in _static_text(app.query_one("#statusline"))
            await _submit(pilot, "/mcp")
            assert await _wait(pilot, lambda: type(app.screen).__name__ == "McpScreen")
            assert "query-docs" in _static_text(app.screen.query_one("#mcp_detail"))   # 강조된 첫 서버의 도구
            await pilot.press("space")                                                    # ctx 끄기
            await pilot.pause()
            assert app.runner.mcp_tools == [] and "mcp 0" in _static_text(app.query_one("#statusline"))
            assert await _wait(pilot, lambda: not app.workers)                            # 해제 워커 완료(목록 다시 그림)
            await pilot.press("space")                                                    # 다시 켜기 → 재연결
            assert await _wait(pilot, lambda: len(app.runner.mcp_tools) == 1)
            assert "mcp 1 (실패 1)" in _static_text(app.query_one("#statusline"))
            await pilot.press("escape")
            assert await _wait(pilot, lambda: type(app.screen).__name__ != "McpScreen")
    asyncio.run(go())


def test_at_path_picker_completes_and_does_not_submit(tmp_path):
    # @ 뒤 입력에 맞는 파일·폴더 후보가 입력창 위에 뜨고, Tab/Enter 는 제출 대신 경로를 채운다. Esc 는 닫는다.
    (tmp_path / "mcps").mkdir()
    (tmp_path / "mcps" / "exa.json").write_text("{}")
    (tmp_path / "README.md").write_text("x")
    submitted = []

    async def fake(task, ws, approver, on_token, on_phase, **kw):
        submitted.append(task)
        return _result("ok")

    async def go():
        app = _make_app(tmp_path, fake)
        async with app.run_test(size=(100, 30)) as pilot:
            inp = app.query_one("#prompt", PromptArea)
            picker = app.query_one("#path_picker")
            inp.focus()
            await pilot.press(*"보고서 @mc")
            assert await _wait(pilot, lambda: picker.display)
            assert [str(o.id) for o in picker._options][:2] == ["@mcps/", "@mcps/exa.json "]
            await pilot.press("enter")                                   # 폴더 선택: @mcps/ 로 채우고 목록은 하위로 이어짐
            assert await _wait(pilot, lambda: inp.text == "보고서 @mcps/")
            assert submitted == [] and picker.display
            await pilot.press("tab")                                     # 파일 선택: 공백까지 붙이고 목록 닫힘
            assert await _wait(pilot, lambda: inp.text == "보고서 @mcps/exa.json ")
            assert not picker.display and not inp.picker_open
            await pilot.press(*"@RE")
            assert await _wait(pilot, lambda: picker.display)
            await pilot.press("escape")
            assert await _wait(pilot, lambda: not picker.display)
            await pilot.press("enter")                                   # 목록이 닫힌 뒤 Enter 는 제출
            assert await _wait(pilot, lambda: submitted == ["보고서 @mcps/exa.json @RE"])
    asyncio.run(go())


def test_slash_command_picker_completes_and_full_command_submits(tmp_path):
    # / 로 시작하면 입력 중인 접두에 맞는 명령이 설명과 함께 뜨고 Tab/Enter 로 채운다. 다 친 명령은 후보에 없어 Enter 가 바로 실행된다.
    async def go():
        app = _make_app(tmp_path, None)
        async with app.run_test(size=(100, 30)) as pilot:
            inp = app.query_one("#prompt", PromptArea)
            picker = app.query_one("#path_picker")
            inp.focus()
            await pilot.press(*"/re")
            assert await _wait(pilot, lambda: picker.display)
            assert [str(o.id) for o in picker._options] == ["/resume ", "/rename ", "/remember "]
            await pilot.press("down", "down", "enter")
            assert await _wait(pilot, lambda: inp.text == "/remember " and not picker.display)
            inp.clear()
            await pilot.press(*"/help")
            await pilot.pause()
            assert not picker.display                                    # 정확히 일치하는 명령은 후보가 아니다
            await pilot.press("enter")                                   # 그대로 실행됨(입력창 비워짐)
            assert await _wait(pilot, lambda: inp.text == "")
    asyncio.run(go())


def test_statusline_context_usage_status_and_model_switch(tmp_path, monkeypatch):
    # The gauge includes the system prompt and tool schemas as well as the conversation.
    from koda.config import ModelSettings
    from koda.tui.app import _GRID_CELLS
    from langchain_core.messages import AIMessage

    st = ModelSettings(_env_file=None, model="deepseek-v4-flash", deepseek_api_key="dk", context_budget_tokens=20000)
    assert ModelSettings(_env_file=None).context_budget_tokens == 122_000

    def pct(app):
        return int(_static_text(app.query_one("#statusline")).rsplit(" ", 1)[-1].rstrip("%"))

    async def go():
        session = Session(tmp_path)
        app = KodaTui(Workspace(tmp_path), session, Memory(tmp_path), None, auto_yes=True,
                      run_task_fn=None, model_name="deepseek-v4-flash", settings=st)
        async with app.run_test(size=(120, 30)) as pilot:
            line = _static_text(app.query_one("#statusline"))
            assert line.startswith("deepseek-v4-flash · 묻지 않음 (yolo)") and "컨텍스트" in line
            assert "대기 중" not in line and "koda" not in line     # Activity has its own bar.
            base = _fixed(app)
            assert base > 0
            assert pct(app) == min(100, round(base / 20000 * 100))

            session.transcript.user("질문 " * 3000)
            app._refresh_statusline()
            await pilot.pause()
            assert pct(app) > round(base / 20000 * 100)

            session.transcript.ai(AIMessage("답", usage_metadata={"input_tokens": 18000, "output_tokens": 1000, "total_tokens": 19000}), meter=app._meter)
            app._refresh_statusline()                                # Only the current model can measure its prompt.
            assert pct(app) == 95

            await _submit(pilot, "/status")
            assert await _wait(pilot, lambda: type(app.screen).__name__ == "InfoScreen")
            body = _static_text(app.screen.query_one("#info_body"))
            assert "deepseek-v4-flash (deepseek)" in body
            assert "세션" in body and "모델" in body and "환경" in body
            # Detailed counts belong in /context.
            assert "19k / 20k 토큰" not in body and "줄이기까지" not in body
            assert "/context" in body
            await pilot.press("escape")
            assert await _wait(pilot, lambda: type(app.screen).__name__ != "InfoScreen")

            await _submit(pilot, "/context")
            assert await _wait(pilot, lambda: type(app.screen).__name__ == "InfoScreen")
            ctx = _static_text(app.screen.query_one("#info_body"))
            assert "19k / 20k 토큰" in ctx and "서버가 마지막 답에서 센 값" in ctx
            for name in ("시스템 프롬프트", "내장 도구", "MCP 도구", "스킬", "메모리", "대화", "남은 공간"):
                assert name in ctx
            assert ctx.count("█") + ctx.count("░") >= _GRID_CELLS
            assert "한 칸 = " in ctx
            assert "/mcp" in ctx and "/compact" in ctx
            await pilot.press("escape")
            assert await _wait(pilot, lambda: type(app.screen).__name__ != "InfoScreen")
            await _submit(pilot, "/model gpt-5.6 key=ok")
            assert await _wait(pilot, lambda: app.runner.settings.model == "gpt-5.6")
            assert app.runner.settings.api_key == "ok" and app.runner.settings.use_responses_api is True
            assert _static_text(app.query_one("#statusline")).startswith("gpt-5.6 · 묻지 않음 (yolo)")
            assert session.transcript.counted_by(app._meter) == 0 and app._ctx_tokens(app._active) != 19000
    asyncio.run(go())


def test_bar_and_gauge_follow_a_long_turn(tmp_path):
    """What the agent does is played step by step, the way its callbacks and phases report it."""
    from langchain_core.messages import AIMessage

    from koda.config import ModelSettings
    state = {"step": 0}

    async def fake(task, ws, approver, on_token, on_phase, **kw):
        transcript, handler = kw["session"].transcript, kw["extra_callbacks"][0]

        async def look(n):
            while state["step"] < n:
                await asyncio.sleep(0.01)

        def reply(used):
            handler.on_chat_model_start({}, [[]], run_id="m")
            transcript.ai(AIMessage("", tool_calls=[{"name": "read_file", "args": {}, "id": str(used)}], usage_metadata={"input_tokens": used, "output_tokens": 0, "total_tokens": used}), meter=state["meter"])

        transcript.user(task)
        for n, used in enumerate((20_000, 60_000), 1):
            reply(used)
            await look(n)
        on_phase("wait:memo")
        await look(2.5)
        on_phase("note:shortened")
        transcript.add("short", limits={})
        await look(3)
        reply(30_000)
        await look(4)
        on_phase("think:7")
        on_phase("tool:run_command")
        handler.on_tool_start({"name": "run_command"}, "", run_id="t", inputs={"command": "sleep 60"})
        await look(5)
        for _ in range(2):              # every try begins like a reply, and none gets a word out of the server
            on_phase("lost:unreached")
            handler.on_chat_model_start({}, [[]], run_id="m")
        await look(6)
        on_token("답")
        await look(7)
        return _result(final="답")

    async def go():
        app = KodaTui(Workspace(tmp_path), Session(tmp_path), Memory(tmp_path), None, auto_yes=True, run_task_fn=fake,
                      settings=ModelSettings(_env_file=None, api_key="k", context_budget_tokens=100_000))
        async with app.run_test(size=(120, 30)) as pilot:
            def shows(bar="", gauge=""):
                return lambda: bar in _static_text(app.query_one("#activity")) and _static_text(app.query_one("#statusline")).endswith(gauge)

            state["meter"] = app._meter
            await _submit(pilot, "로그를 다 읽어줘")
            for n, seen in ((1, shows("작업 중", " 20%")), (2, shows("작업 중", " 60%")), (2.5, shows("적는 중")), (3, lambda: _said(app, "오래된 도구 결과를 줄임")), (4, shows("작업 중", " 30%"))):
                assert await _wait(pilot, seen), n
                state["step"] = n
            assert await _wait(pilot, lambda: bool(app.query(StepLine)))
            assert await _wait(pilot, shows("명령 · sleep 60"))
            assert "생각 중" not in _static_text(app.query_one("#activity"))       # the thinking is over, the command runs
            state["step"] = 5
            assert await _wait(pilot, shows("모델 서버를 기다리는 중"))
            await asyncio.sleep(0.3)
            assert shows("모델 서버를 기다리는 중")() and sum("연결하지 못해" in n.message for n in app._notifications) == 1
            state["step"] = 6
            assert await _wait(pilot, shows("작업 중"))
            state["step"] = 7
            assert await _wait(pilot, _turn_done(app))
    asyncio.run(go())


@pytest.mark.parametrize("given, effort, said, status", [
    ("", "", "", "모델이 정한 대로"), ("high", "", "", "effort=high ·"), ("high", "off", "생각하지 않게 했습니다", "생각하지 않음"),
    ("", "ultra", "생각의 강도: ultra", "effort=ultra ·"),             # whatever a model calls it
])
def test_an_effort_somebody_names_is_used(tmp_path, given, effort, said, status):
    from koda.config import ModelSettings
    settings = ModelSettings(_env_file=None, api_key="k", reasoning_effort=given)

    async def go():
        app = KodaTui(Workspace(tmp_path), Session(tmp_path), Memory(tmp_path), None, auto_yes=True, settings=settings, model_name=settings.model)
        async with app.run_test(size=(140, 40)) as pilot:
            if effort:
                await _submit(pilot, f"/model effort={effort}")
                assert await _wait(pilot, lambda: _said(app, said))
            await _submit(pilot, "/status")
            assert await _wait(pilot, lambda: bool(app.screen.query("#info_body"))) and status in _static_text(app.screen.query_one("#info_body"))
    asyncio.run(go())


def test_steps_fold_into_a_sentence_when_the_agent_speaks(tmp_path):
    from koda.tui.model import ToolEnd, ToolStart

    async def fake(task, ws, approver, on_token, on_phase, **kw):
        post = kw["extra_callbacks"][0]._post
        for i, (name, args, out) in enumerate([("read_file", {"path": "a.py"}, "1| x"), ("read_file", {"path": "b.py"}, "1| y"), ("search_text", {"query": "x"}, "a.py:1:x"), ("run_command", {"command": "pytest -q"}, "exit_code=1\n1 failed"), ("run_command", {"command": "git status"}, "exit_code=0\n")]):
            post(ToolStart(str(i), name, about(name, args)))
            post(ToolEnd(str(i), out, name=name))
        on_token("a.py 가 원인입니다. 고치겠습니다.")
        for i, out in (("8", "exit_code=0\n12 passed"), ("9", None)):
            post(ToolStart(i, "run_command", "pytest -q"))
            if out:
                post(ToolEnd(i, out, name="run_command"))
                on_token("\n통과했습니다.")
        await asyncio.sleep(60)

    async def go():
        app = _make_app(tmp_path, fake)
        async with app.run_test(size=(120, 40)) as pilot:
            await _submit(pilot, "고쳐줘")
            assert await _wait(pilot, lambda: len(app.query(ProcessGroup)) == 3)
            first, second, third = app.query(ProcessGroup)
            assert first.collapsed and str(first.title).startswith("읽기 2 · 검색 1 · 명령 2 · 실패 1 · ")
            assert second.collapsed and str(second.title).startswith("⏺ 명령 · pytest -q  ⎿ 12 passed · ")       # one alone says it by itself
            assert not third.collapsed and str(third.title) == "실행 중"
            first.collapsed = False
            first.summarize()
            assert not first.collapsed          # whoever has opened it is reading it
            await pilot.press("ctrl+c")
            assert await _wait(pilot, lambda: not app._active.busy) and third.collapsed and "(중단됨)" in str(third.title)
    asyncio.run(go())


def test_the_end_of_what_a_running_command_prints_stands_below_its_line(tmp_path, monkeypatch):
    from types import SimpleNamespace

    clock = [100.0]
    monkeypatch.setattr("koda.tui.widgets.time", SimpleNamespace(monotonic=lambda: clock[0], time=time.time))

    async def go():
        app = _make_app(tmp_path, None)
        async with app.run_test(size=(100, 34)) as pilot:
            row = lambda: [line.strip() for line in _drawn(app).splitlines()]
            app._begin(app._active)
            app.post_message(ToolStart("1", "run_command", "전체 테스트", "pytest"))
            assert await _wait(pilot, lambda: row() and row()[-1] == "⏺ 명령 · 전체 테스트")          # one that is over in a moment shows nothing else
            clock[0] += 3
            assert await _wait(pilot, lambda: row()[-1] == "⏺ 명령 · 전체 테스트 · 3s")
            text = "\n".join(f"tests/test_{i}.py .... [ {i}0%]" for i in range(8)) + "\n\n"
            app.post_message(ToolOutput("1", text))
            assert await _wait(pilot, lambda: len(row()) >= 6 and row()[-6] == "⏺ 명령 · 전체 테스트 · 3s")
            assert row()[-5:] == ["⎿ tests/test_3.py .... [ 30%]", *(f"tests/test_{i}.py .... [ {i}0%]" for i in range(4, 8))]
            step = app.query_one(StepLine)
            step.collapsed = False              # whoever opens it sees all there is, once
            assert await _wait(pilot, lambda: _static_text(step._body) == f"$ pytest\n{text}" and "\n" not in str(step.title))
            app.post_message(ToolOutput("1", text + "more [bold]x[/]"))
            assert await _wait(pilot, lambda: _static_text(step._body).endswith("more [bold]x[/]"))
            step.collapsed = True
            assert await _wait(pilot, lambda: row()[-1] == "more [bold]x[/]")
            app.post_message(ToolEnd("1", "exit_code=1\n2 failed", name="run_command"))
            assert await _wait(pilot, lambda: row()[-1] == "⏺ 명령 · 전체 테스트  ⎿ exit_code=1 · 2 failed") and step.size.height == 1
            app.post_message(ToolOutput("1", "late"))
            await pilot.pause()
            assert "late" not in _drawn(app)
            app.post_message(ToolStart("3", "run_command", "점검"))
            assert await _wait(pilot, lambda: row()[-1] == "⏺ 명령 · 점검")
            app.post_message(ToolOutput("3", "." * 400 + "F"))
            assert await _wait(pilot, lambda: row()[-1].endswith(".F")) and row()[-1].startswith("⎿ …")          # of a line without an end what comes last
            cut_step(app._active.turn.steps.pop("3"), "3")
            assert await _wait(pilot, lambda: row()[-1] == "⏺ 명령 · 점검  ⎿ (중단됨)") and _static_text(app.query(StepLine).last()._body).endswith(".F")       # why it was stopped can still be read
            await pilot.resize_terminal(100, 16)            # where not everything can stand at once
            app.post_message(ToolStart("2", "job", ""))
            app.post_message(ToolOutput("2", text))
            assert await _wait(pilot, lambda: row()[-1].startswith("tests/test_7.py")) and row()[-3].startswith("⏺ 뒤에서 도는 명령 확인")
    asyncio.run(go())


def test_what_a_command_prints_is_seen_however_the_layout_falls(tmp_path):
    async def go():
        app = _make_app(tmp_path, None)
        async with app.run_test(size=(100, 34)) as pilot:
            step = StepLine("명령 · 테스트", "run_command", "⏺", "pytest")
            await app._active.conv.mount(step)
            await pilot.pause()
            step.prints("eins", 5)
            for _ in range(3):          # other things on the screen have changed, and are laid out before Textual gets to this one
                for widget in filter(lambda it: isinstance(it, Widget), step.ancestors_with_self):
                    widget._clear_arrangement_cache()
                app.screen._refresh_layout(app.screen.size)
            step.prints("eins\nzwei\ndrei", 5)
            await pilot.pause()
            assert step.region.height == 4 and _drawn(app).splitlines()[-1].strip() == "drei"
    asyncio.run(go())


def test_looks_that_run_side_by_side_keep_apart_what_they_print(tmp_path, monkeypatch):
    from types import SimpleNamespace
    clock = [100.0]
    monkeypatch.setattr("koda.tui.widgets.time", SimpleNamespace(monotonic=lambda: clock[0], time=time.time))

    async def go():
        app = _make_app(tmp_path, None)
        async with app.run_test(size=(100, 34)) as pilot:
            row = lambda: [line.strip() for line in _drawn(app).splitlines()]
            app._begin(app._active)
            for n, name in enumerate(("하나", "둘", "셋")):
                app.post_message(ToolStart(str(n), "run_readonly_command", name, f"cat {n}"))
            app.post_message(ToolEnd("2", "exit_code=0\n답은 42", name="run_readonly_command"))
            app.post_message(ToolOutput("0", "alpha 1\nalpha 2"))
            assert await _wait(pilot, lambda: row()[-2:] == ["⎿ alpha 1", "alpha 2"])
            app.post_message(ToolOutput("1", "beta 1"))
            assert await _wait(pilot, lambda: row()[-2:] == ["⎿ 하나: alpha 2", "둘: beta 1"])
            step = app.query_one(ExploreStep)
            step.collapsed = False
            await pilot.pause()
            body = _static_text(step._body)
            assert body.index("alpha 2") < body.index("beta 1") < body.index("답은 42")          # what is there already can be read
            step.collapsed = True
            for n in "01":
                app.post_message(ToolEnd(n, "exit_code=0\nx", name="run_readonly_command"))
            assert await _wait(pilot, lambda: step.ended and row()[-1].endswith("명령 하나, 둘, 셋"))
            clock[0] += 9           # a look that joins later has a time of its own
            app.post_message(ToolStart("3", "read_file", "a.py"))
            clock[0] += 1
            await pilot.pause(0.3)
            assert row()[-1].endswith("읽기 a.py")
    asyncio.run(go())


@pytest.mark.parametrize("up", [0, 1])
def test_the_view_stays_where_somebody_reads_when_a_command_ends(tmp_path, up):
    async def go():
        app = _make_app(tmp_path, None)
        async with app.run_test(size=(90, 24)) as pilot:
            conv = app._active.conv
            await conv.mount(Static("\n".join(f"line {n}" for n in range(60))))
            app._begin(app._active)
            app.post_message(ToolStart("1", "run_command", "테스트"))
            app.post_message(ToolOutput("1", "a\nb\nc\nd\ne"))
            assert await _wait(pilot, lambda: "⎿ a" in _drawn(app))
            conv.scroll_end(animate=False)
            await pilot.pause()
            if up:
                conv.release_anchor()
                conv.scroll_relative(y=-up, animate=False)
                await pilot.pause()
            before = conv.scroll_offset.y
            app.post_message(ToolEnd("1", "exit_code=0\nok", name="run_command"))
            assert await _wait(pilot, lambda: "⎿ ok" in _drawn(app))
            await pilot.pause()
            assert (conv.scroll_offset.y == before) == bool(up) and conv.is_vertical_scroll_end == (not up)
    asyncio.run(go())


def test_a_running_command_that_is_opened_shows_its_newest_lines(tmp_path):
    async def go():
        app = _make_app(tmp_path, None)
        async with app.run_test(size=(90, 24)) as pilot:
            await app._active.conv.mount(Static("\n".join(f"line {n}" for n in range(60))))
            app._active.conv.anchor()
            app._begin(app._active)
            app.post_message(ToolStart("1", "run_command", "빌드"))
            app.post_message(ToolOutput("1", "\n".join(f"step {n}" for n in range(80))))
            assert await _wait(pilot, lambda: "step 79" in _drawn(app))
            await pilot.click(app.query_one(StepLine).query_one("CollapsibleTitle"), offset=(6, 0))
            await pilot.pause(0.3)
            assert not app.query_one(StepLine).collapsed and "step 79" in _drawn(app) and "step 70" in _drawn(app)
    asyncio.run(go())


def test_a_line_is_cut_where_the_window_ends(tmp_path):
    async def fake(task, ws, approver, on_token, on_phase, **kw):
        kw["extra_callbacks"][0]._post(ToolStart("1", "run_command", "주소와 적립금 문의를 고친 뒤에 회귀 테스트까지 모두 다시 실행하기"))
        await asyncio.sleep(3)
        return _result(final="끝")

    async def go():
        app = _make_app(tmp_path, fake)
        async with app.run_test(size=(70, 30)) as pilot:
            await _submit(pilot, "고쳐줘")
            row = lambda: next((r for r in _drawn(app).splitlines() if "⏺" in r), "")
            assert await _wait(pilot, lambda: "주소와" in row() and row().endswith("…")) and app.query_one(StepLine).size.height == 1
            await pilot.resize_terminal(170, 30)
            assert await _wait(pilot, lambda: row().endswith("명령 · 주소와 적립금 문의를 고친 뒤에 회귀 테스트까지 모두 다시 실행하기"))
    asyncio.run(go())


def test_what_was_said_on_the_way_stays_until_somebody_folds_it(tmp_path):
    from koda.tui.model import ToolEnd, ToolStart
    from koda.tui.widgets import DiffBlock, WorkLine

    async def fake(task, ws, approver, on_token, on_phase, **kw):
        post = kw["extra_callbacks"][0]._post
        if task == "짧은 질문":
            return _result(final="답")
        post(ToolStart("1", "read_file", "a.py"))
        post(ToolEnd("1", "1| x", name="read_file"))
        on_token("a.py 를 고치겠습니다.")
        post(ToolStart("2", "edit_file", "a.py"))
        post(ToolEnd("2", "Edited: a.py", name="edit_file", diff="@@ -1 +1 @@\n-x\n+y"))
        post(ToolStart("3", "delegate", "화면 고치기", starts="3"))
        post(ToolEnd("3", "고쳤다", name="delegate"))
        on_token("모두 고쳤습니다.")
        return _result(final="모두 고쳤습니다.")

    async def go():
        app = _make_app(tmp_path, fake)
        async with app.run_test(size=(140, 40)) as pilot:
            await _submit(pilot, "고쳐줘")
            assert await _wait(pilot, _turn_done(app))
            line = app.query_one(WorkLine)
            assert "작업 과정 · 읽기 1 · 수정 1 · 하위 에이전트 1" in _static_text(line)
            assert _conv_types(app) == ["Static", "ProcessGroup", "Markdown", "DiffBlock", "CrewGroup", "WorkLine", "Markdown", "TurnEnd"]       # in front of the answer
            hidden = lambda: [type(w).__name__ for w in app._active.conv.children if not w.display]
            assert not hidden()
            await _submit(pilot, "짧은 질문")
            assert await _wait(pilot, lambda: len(_footers(app)) == 2 and not app._active.busy)
            assert not hidden() and len(app.query(WorkLine)) == 1       # the short one needs none
            line.on_click()
            assert hidden() == ["ProcessGroup", "Markdown", "CrewGroup"]          # what it has changed and its answer stay
            assert app.query_one(DiffBlock).display and _static_text(line).startswith("▸ ")
            line.on_click()
            assert not hidden()
    asyncio.run(go())


def test_a_long_change_folds_when_its_answer_has_been_read(tmp_path):
    from koda.tui.model import ToolEnd, ToolStart

    async def fake(task, ws, approver, on_token, on_phase, **kw):
        post = kw["extra_callbacks"][0]._post
        for n, lines in enumerate([3, 40]) if task == "고쳐줘" else ():
            post(ToolStart(str(n), "edit_file", "a.py"))
            post(ToolEnd(str(n), "Edited: a.py", name="edit_file", diff="@@ -1 +1 @@\n" + "\n".join(f"+{i}" for i in range(lines))))
        return _result(final="답")

    async def go():
        app = _make_app(tmp_path, fake)
        async with app.run_test(size=(120, 60)) as pilot:
            await _submit(pilot, "고쳐줘")
            assert await _wait(pilot, _turn_done(app))
            short, long = app.query(DiffBlock)
            assert [w.size.height for w in (short, long)] == [4, 41] and not short.can_focus
            await _submit(pilot, "다음")
            assert await _wait(pilot, lambda: len(_footers(app)) == 2 and not app._active.busy)
            assert await _wait(pilot, lambda: [w.size.height for w in (short, long)] == [4, 1])
            app._active.conv.scroll_to_widget(long, animate=False)
            await pilot.pause()
            await pilot.click(long, offset=(4, 0))
            assert await _wait(pilot, lambda: long.size.height == 41)
            app._active.conv.scroll_to_widget(long, animate=False, top=True)
            await pilot.pause()
            await pilot.click(long, offset=(4, 3))          # a line of it, to select it
            await pilot.pause()
            assert long.size.height == 41
            long.focus()
            await pilot.press("enter")
            assert await _wait(pilot, lambda: long.size.height == 1)
    asyncio.run(go())


def test_a_thought_that_comes_late_stands_in_front_of_its_words(tmp_path):
    async def fake(task, ws, approver, on_token, on_phase, **kw):
        post = kw["extra_callbacks"][0]._post
        on_token("a.py 를 봅니다.")
        await asyncio.sleep(0.2)
        post(ReasoningEnd("a.py 부터 봐야 한다"))           # models send it when the reply is complete
        post(ToolStart("1", "read_file", "a.py"))
        post(ToolEnd("1", "1| x", name="read_file"))
        on_token("봤습니다.")
        return _result(final="봤습니다.")

    async def go():
        app = _make_app(tmp_path, fake)
        async with app.run_test(size=(140, 40)) as pilot:
            await _submit(pilot, "봐줘")
            assert await _wait(pilot, _turn_done(app))
            assert _conv_types(app)[1:6] == ["ProcessGroup", "Markdown", "ProcessGroup", "WorkLine", "Markdown"]
    asyncio.run(go())


def test_pictures_stand_below_the_steps_that_made_them(tmp_path):
    from koda.tui.model import ToolEnd, ToolStart
    from koda.tui.pictures import Pictures
    drawn = [tmp_path / f"{name}.png" for name in ("home", "phone", "dark")]
    for path in drawn:
        path.write_bytes(b"")

    async def fake(task, ws, approver, on_token, on_phase, **kw):
        post = kw["extra_callbacks"][0]._post
        for words, made in (("그려 봅니다.", [0, 1, 0]), ("어두운 화면도 봅니다.", [2, 0])):       # one of them has been shown
            on_token(words)
            for n in made:
                post(ToolStart(f"{words}{n}", "render_page", "a.html"))
                post(ToolEnd(f"{words}{n}", "Rendered", name="render_page"))
                on_phase(f"picture:{drawn[n]}")
        on_token("좋습니다.")
        return _result(final="좋습니다.")

    async def go():
        app = _make_app(tmp_path, fake)
        async with app.run_test(size=(120, 40)) as pilot:
            await _submit(pilot, "화면 봐줘")
            assert await _wait(pilot, _turn_done(app))
            assert _conv_types(app) == ["Static", *["Markdown", "ProcessGroup", "Pictures"] * 2, "WorkLine", "Markdown", "TurnEnd"]
            assert [[s.path.stem for s in p.shown] for p in app.query(Pictures)] == [["home", "phone"], ["dark"]]
            app.query_one(WorkLine).action_turn()
            assert not any(p.display for p in app.query(Pictures))
    asyncio.run(go())


def test_the_terminal_may_let_go_of_all_pictures_before_koda_leaves_the_screen(tmp_path, monkeypatch):
    from koda.tui import pictures
    told = []
    monkeypatch.setattr(pictures, "drawn_by", lambda app: True)
    monkeypatch.setattr(pictures, "_tell", lambda app, sequence: told.append((sequence[3:6], app._exit)))
    drawn = tmp_path / "home.png"
    drawn.write_bytes(PNG + bytes([0, 0, 0, 13]) + b"IHDR" + bytes([0, 0, 2, 0, 0, 0, 1, 0]) + b"IEND\xaeB`\x82")

    async def fake(task, ws, approver, on_token, on_phase, **kw):
        on_phase(f"picture:{drawn}")
        return _result(final="끝")

    async def go():
        app = _make_app(tmp_path, fake)
        async with app.run_test(size=(120, 40)) as pilot:
            for _ in range(2):          # one of them in a session that is not on the screen any more
                await _submit(pilot, "그려줘")
                assert await _wait(pilot, _turn_done(app))
                await _submit(pilot, "/clear")
                assert await _wait(pilot, lambda: not app._active.session.turns)
            await _submit(pilot, "/status")
            await _asked(pilot, "#info_dialog")
            await pilot.press("ctrl+q")
            assert await _wait(pilot, lambda: app.return_value is not None)
    asyncio.run(go())
    assert [t for t in told if t[0]] == [("a=T", False)] * 2 + [("a=d", False)] * 2


def test_a_session_is_opened_again_with_what_was_said_and_done_on_the_way(tmp_path):
    from koda.artifacts import ArtifactStore
    from koda.tui.pictures import Pictures

    session = Session(tmp_path)
    kept = ArtifactStore(tmp_path, session.id).picture(PNG, "home")
    log = session.transcript

    def turn(task, *entries, answer):
        session.begin(task)
        log.user(task)
        for words, name, args, result, more in entries:
            log.ai(AIMessage(words, tool_calls=[{"name": name, "args": args, "id": f"c{len(log.entries)}"}]))
            log.tool(ToolMessage(result, tool_call_id=f"c{len(log.entries) - 1}", name=name, additional_kwargs=more))
        log.ai(AIMessage(answer))
        session.add_turn(task, answer)
        log.end()

    turn("화면 고쳐줘", ("먼저 읽겠습니다.", "read_file", {"path": "a.py"}, "1| x", {}), ("", "read_file", {"path": "b.py"}, "1| y", {}),
         ("", "todo_write", {"todos": []}, "List cleared.", {}), ("고쳤고, 그려 봅니다.", "render_page", {"target": "a.html"}, "Rendered", {"pictures": [str(kept)]}), answer="고쳤습니다.")
    turn("고마워", answer="네.")
    session.turns.append({"task": "옛 koda 의 요청", "answer": "옛 답"})        # it kept no log
    session.save()

    async def go():
        app = _make_app(tmp_path, None, session=Session.load(tmp_path, session.id))
        async with app.run_test(size=(120, 40)) as pilot:
            assert await _wait(pilot, lambda: len(app.query(".user-turn")) == 3)
            assert _conv_types(app) == ["Static", "Markdown", "ProcessGroup", "Markdown", "ProcessGroup", "Pictures", "WorkLine", "Markdown", "TurnEnd", *["Static", "Markdown", "TurnEnd"] * 2]
            assert "작업 과정 · 읽기 2 · 페이지 그리기 1" in _static_text(app.query_one(WorkLine))
            assert [w.source for w in app.query(".answer")] == ["먼저 읽겠습니다.", "고쳤고, 그려 봅니다.", "고쳤습니다.", "네.", "옛 답"]
            groups = app.query(ProcessGroup)
            assert [str(g.title) for g in groups] == ["읽기 2 · 0s", "⏺ 페이지 그리기 · a.html  ⎿ 됨 · 0s"] and not app.query(StepLine)
            assert app.query_one(Pictures).shown[0].path == kept
            groups[0].collapsed = False         # what is folded is drawn when somebody opens it
            assert await _wait(pilot, lambda: "읽기 a.py, b.py" in "".join(str(s.title) for s in app.query(StepLine)))
    asyncio.run(go())


def test_no_part_of_the_answer_folds_away(tmp_path):
    from koda.tui.model import Delivered, ReplyStart, ToolEnd, ToolStart

    async def fake(task, ws, approver, on_token, on_phase, **kw):
        post = kw["extra_callbacks"][0]._post
        if task == "다음":
            return _result(final="답")
        post(ToolStart("1", "read_file", "a.py"))
        post(ToolEnd("1", "1| x", name="read_file"))
        on_token("원인은 a.py 의 첫 줄입니다.")
        post(Delivered(["파일이 몇 개인지도 알려줘"]))
        post(ToolStart("2", "list_files", "."))
        post(ToolEnd("2", "a.py", name="list_files"))
        post(ReplyStart())
        on_token("## 보고\n\n파일은 하나입니다.")
        return _result(final="원인은 a.py 의 첫 줄입니다.\n\n## 보고\n\n파일은 하나입니다.")

    async def go():
        app = _make_app(tmp_path, fake)
        async with app.run_test(size=(120, 40)) as pilot:
            await _submit(pilot, "찾아줘")
            assert await _wait(pilot, _turn_done(app))
            app.query_one(WorkLine).action_turn()
            await _submit(pilot, "다음")
            assert await _wait(pilot, lambda: len(_footers(app)) == 2 and not app._active.busy)
            assert [w.source for w in app.query("Markdown.answer") if w.display] == ["원인은 a.py 의 첫 줄입니다.", "## 보고\n\n파일은 하나입니다.", "답"]
            assert not any(g.display for g in app.query(ProcessGroup))
    asyncio.run(go())


def test_the_list_takes_a_row_for_each_item_and_goes_with_the_turn(tmp_path):
    async def fake(task, ws, approver, on_token, on_phase, **kw):
        kw["extra_callbacks"][0].on_tool_start({"name": "todo_write"}, "", run_id="1", inputs={"todos": [{"content": "가" * 60 + str(i), "status": "pending"} for i in range(8)]})
        await asyncio.sleep(1.5)
        return _result(final="끝")

    async def go():
        app = _make_app(tmp_path, fake)
        async with app.run_test(size=(80, 24)) as pilot:
            await _submit(pilot, "고쳐줘")
            box = app.query_one("#todo")
            assert await _wait(pilot, lambda: box.display) and box.size.height <= 8 and app._active.conv.size.height >= 8
            assert await _wait(pilot, _turn_done(app)) and not box.display
    asyncio.run(go())


def test_the_list_of_things_to_do_stands_there_while_the_agent_works(tmp_path):
    import threading

    from koda.tui.widgets import todo_text
    go_on = threading.Event()

    async def fake(task, ws, approver, on_token, on_phase, **kw):
        handler = kw["extra_callbacks"][0]
        handler.on_tool_start({"name": "todo_write"}, "", run_id="1", inputs={"todos": [{"content": "읽기", "status": "completed"}, {"content": "고치기", "status": "in_progress"}, {"content": "확인", "status": "pending"}]})
        handler.on_tool_end("List updated", run_id="1")
        await asyncio.to_thread(go_on.wait)
        return _result(final="끝")

    async def go():
        app = _make_app(tmp_path, fake)
        try:
            async with app.run_test(size=(120, 40)) as pilot:
                box = app.query_one("#todo")
                assert not box.display
                await _submit(pilot, "고쳐줘")
                assert await _wait(pilot, lambda: box.display)
                assert _static_text(box) == "할 일 1/3\n ✓ 읽기\n ▸ 고치기\n ○ 확인" and not app.query(StepLine)
                go_on.set()
                assert await _wait(pilot, _turn_done(app)) and not box.display
        finally:
            go_on.set()
    asyncio.run(go())
    long = [{"content": f"일 {i}", "status": "completed" if i < 7 else "in_progress" if i == 7 else "pending"} for i in range(20)]
    assert todo_text(long).plain.splitlines() == ["할 일 7/20", " ✓ 일 5", " ✓ 일 6", " ▸ 일 7", " ○ 일 8", " ○ 일 9", " ○ 일 10", "   외 14개"]


def test_tool_cost_follows_image_support_on_startup_and_after_a_switch(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from koda.agent.context import schema_tokens
    from koda.agent.run import tools_of
    from koda.config import ModelSettings
    from koda.llm import Served
    import koda.tui.app as A

    settings = ModelSettings(_env_file=None, primary="local", local_model="m")
    monkeypatch.setattr("koda.config.load_model_settings", lambda *a: settings)
    monkeypatch.setattr(A, "match_local_server", lambda s: (s, Served("m", text_only=True), ""))
    monkeypatch.setattr(A.KodaTui, "_refresh_statusline", lambda self: None)
    seen = []

    def run(app):
        monkeypatch.setattr(app, "call_from_thread", lambda f, *a: f(*a))
        without = schema_tokens(tools_of(app.runner.session, app._ws, images=False))
        all_tools = schema_tokens(tools_of(app.runner.session, app._ws))
        seen.append(app._static_rows()[1][1])
        monkeypatch.setattr(A, "match_local_server", lambda s: (s, Served("m"), ""))
        app._check_model(settings, switched=False)
        assert seen == [without] and app._static_rows()[1][1] == all_tools > without
        app._model_is(settings.model_copy(), "old", 8000, False)
        assert app._static_rows()[1][1] == all_tools

    monkeypatch.setattr(A.KodaTui, "run", run)
    assert A.run_tui(SimpleNamespace(workspace=str(tmp_path), resume=None, go_on=False, no_mcp=True, mcps_dir=None, yolo=True)) == 0
    assert seen


def test_window_of_the_served_model_ends_with_that_model(tmp_path, monkeypatch):
    from types import SimpleNamespace

    import koda.config
    import koda.tui.app as A
    from koda.config import ModelSettings
    from test_wire import Server
    server, given = Server([]), []        # it says that its model m has a window of 100,000 tokens
    settings = ModelSettings(_env_file=None, primary="local", local_base_url=server.url, local_model="m", model="deepseek-v4-flash", deepseek_api_key="dk", context_budget_tokens=122_000)
    monkeypatch.setattr(koda.config, "load_model_settings", lambda *a: settings)

    async def fake(task, ws, approver, on_token, on_phase, **kw):
        given.append(kw["settings"].context_budget_tokens)
        return _result(final="답")

    def run(app):
        async def go():
            app.runner._run_task = fake
            async with app.run_test(size=(120, 30)) as pilot:
                assert app._ctx_budget == 100_000                   # the gauge measures against what the agent finds out for itself
                await _submit(pilot, "/model deepseek-v4-flash provider=deepseek")
                assert await _wait(pilot, lambda: app._ctx_budget == 122_000 and _said(app, "모델 전환"))
                await _submit(pilot, "하나")
                assert await _wait(pilot, _turn_done(app)) and given == [122_000]
                await _submit(pilot, "/model m provider=local")
                assert await _wait(pilot, lambda: app._ctx_budget == 100_000)
                await _submit(pilot, "/model effort=medium")
                assert await _wait(pilot, lambda: _said(app, "생각의 강도: medium"))
                await _submit(pilot, "/model effort=low high")
                assert await _wait(pilot, lambda: _said(app, "사용법")) and app._settings.reasoning_effort == "medium"
                app._window = 0                                     # as if the server had been started after koda
                await _submit(pilot, "둘")
                assert await _wait(pilot, lambda: len(given) == 2 and app._ctx_budget == 100_000)
                app.runner.session.turns.clear()
        asyncio.run(go())

    monkeypatch.setattr(A.KodaTui, "run", run)
    try:
        assert A.run_tui(SimpleNamespace(workspace=str(tmp_path), resume=None, go_on=False, no_mcp=True, mcps_dir=None, yolo=True)) == 0
    finally:
        server.http.shutdown()
        server.http.server_close()


def test_branch_follows_the_work(tmp_path):
    import subprocess

    def git(*args):
        subprocess.run(["git", "-C", str(tmp_path), *args], check=True, capture_output=True)

    git("init", "-b", "main")       # and no commit, as in every new project

    async def fake(task, ws, approver, on_token, on_phase, **kw):
        git("switch", "-c", "feature/login")
        return _result(final="브랜치를 만들었습니다")

    async def go():
        app = _make_app(tmp_path, fake)
        async with app.run_test(size=(120, 30)) as pilot:
            assert "⎇ main" in _static_text(app.query_one("#statusline"))
            await _submit(pilot, "브랜치를 만들어줘")
            assert await _wait(pilot, _turn_done(app))
            assert "⎇ feature/login" in _static_text(app.query_one("#statusline")) and "⎇ feature/login" in _panel_row(app, 0)
            assert Session.load(tmp_path, app.runner.session.id).branch == "feature/login"
    asyncio.run(go())


def test_baseline_includes_tool_schemas_and_refreshes_with_mcp(tmp_path):
    """고정 몫에 도구 스키마가 들어가고, MCP 도구가 붙으면 다시 잰다."""
    from types import SimpleNamespace

    from langchain_core.tools import tool

    @tool(description="이 도구의 설명은 프롬프트에 그대로 실린다. " + "설명 " * 400)
    def 아주긴설명도구(query: str) -> str:
        return ""

    async def go():
        app = _make_app(tmp_path, None)
        async with app.run_test() as pilot:
            base = _fixed(app)
            assert base > 0
            app._mcp = [SimpleNamespace(active_tools=[아주긴설명도구], error="", enabled=True)]
            app._apply_mcp()                       # 도구 목록 변경 → 고정 몫 재계산
            await pilot.pause()
            assert _fixed(app) > base + 200
    asyncio.run(go())


def test_notifications_with_brackets_do_not_crash(tmp_path):
    # /model 안내와 /help 목록엔 [provider=…] 같은 대괄호가 있다. 알림이 Rich 마크업으로 해석되면 MarkupError 로 앱이 죽는다.
    from koda.tui.widgets import Markdown

    async def go():
        app = _make_app(tmp_path, None)
        async with app.run_test(size=(120, 30)) as pilot:
            async def shown(command):
                await _submit(pilot, command)
                await pilot.pause()
                body = app.screen.query_one("#info_body")
                body = body.source if isinstance(body, Markdown) else body.content
                body = "\n".join(str(cell) for column in body.columns for cell in column.cells) if hasattr(body, "columns") else str(body)
                await pilot.press("escape")
                return body
            helped = await shown("/help")
            assert "Ctrl+B" in helped and "PgUp PgDn" in helped         # what the keys do stands there too
            assert "/undo\n" in helped and "/quit" not in helped and "[provider=" in helped      # /model 단축 문법의 [provider=…] 가 목록에 실린다
            app.runner.memory.remember("[대괄호] 가 든 메모리 [b]굵게[/b]")
            assert "[대괄호] 가 든 메모리 [b]굵게[/b]" in await shown("/memory")
            await _submit(pilot, "/rename")
            await _submit(pilot, "/rename [b]이름[/b]")
            await pilot.pause()
            from textual.content import Content
            notes = list(app._notifications)
            assert any("[b]이름[/b]" in n.message for n in notes)
            # 헤드리스에선 토스트가 mount 되지 않으므로 토스트와 같은 방식으로 직접 파싱해 본다(markup=True 면 MarkupError).
            assert all(n.markup is False for n in notes)
            for n in notes:
                Content.from_text(n.message, markup=n.markup)
    asyncio.run(go())


# --- 세션 패널: 목록 · 상태 표시 · 재개/삭제 · 제목 시점 ---

def _panel_ids(app) -> list[str]:
    lst = app.query_one("#sp_list")
    return [str(lst.get_option_at_index(i).id) for i in range(lst.option_count)]


def _panel_row(app, i: int) -> str:
    return app.query_one("#sp_list").get_option_at_index(i).prompt.plain


def test_session_panel_lists_current_first_and_toggles(tmp_path):
    old = Session(tmp_path, session_id="old1")
    old.title = "지난 작업"
    old.add_turn("이전 질문", "이전 답변")
    old.save()

    async def go():
        app = _make_app(tmp_path, None)
        async with app.run_test(size=(120, 30)) as pilot:
            panel = app.query_one("#session_panel")
            assert not panel.has_class("-hidden")                       # 100열 이상이면 펼친 채 시작
            title = _static_text(app.query_one("#sp_title"))
            assert title.startswith("📁") and title.endswith(tmp_path.name[-12:])   # 머리글에 워크스페이스 이름(길면 앞을 자름)
            assert _panel_ids(app) == [app.runner.session.id, "old1"]   # 미저장 현재 세션이 맨 앞
            assert "○ 새 세션" in _panel_row(app, 0) and "지난 작업" in _panel_row(app, 1)
            lst, hint, prompt = app.query_one("#sp_list"), app.query_one("#sp_hint"), app.query_one("#prompt")
            assert prompt.has_focus and _static_text(hint) == "^B 목록으로"             # no keys are named that would do nothing
            await pilot.press("ctrl+b")
            assert await _wait(pilot, lambda: lst.has_focus and "d 삭제" in _static_text(hint)) and not panel.has_class("-hidden")
            await pilot.press("down")
            assert lst.highlighted == 1
            await pilot.press("escape")
            assert await _wait(pilot, lambda: prompt.has_focus and lst.highlighted == 0 and _static_text(hint) == "^B 목록으로")          # the colored row is the session on the screen again
            await pilot.press("ctrl+b", "ctrl+b")
            assert await _wait(pilot, lambda: panel.has_class("-hidden") and prompt.has_focus)
            await pilot.press("ctrl+b")
            assert await _wait(pilot, lambda: not panel.has_class("-hidden") and lst.has_focus)
            await pilot.press(*"make it".replace(" ", "_"))         # no letter but its own is lost there
            assert await _wait(pilot, lambda: prompt.has_focus and prompt.text == "make_it")
    asyncio.run(go())


def test_panel_starts_hidden_on_narrow_terminal(tmp_path):
    async def go():
        app = _make_app(tmp_path, None)
        async with app.run_test(size=(90, 30)):
            assert app.query_one("#session_panel").has_class("-hidden")
    asyncio.run(go())


def test_panel_resume_and_delete_with_confirm(tmp_path):
    for sid in ("old1", "old2"):
        s = Session(tmp_path, session_id=sid)
        s.title = f"작업 {sid}"
        s.add_turn(f"{sid} 질문", f"{sid} 답변")
        s.save()

    async def go():
        app = _make_app(tmp_path, None)
        async with app.run_test(size=(120, 30)) as pilot:
            lst = app.query_one("#sp_list")
            lst.focus()
            await pilot.pause()
            lst.highlighted = _panel_ids(app).index("old1")
            await pilot.press("enter")                                   # 패널에서 재개
            assert await _wait(pilot, lambda: app.runner.session.id == "old1")
            assert any("old1 질문" in _static_text(w) for w in app.query(".user-turn"))
            lst.focus()
            await pilot.pause()
            lst.highlighted = _panel_ids(app).index("old1")
            await pilot.press("d")                                       # 현재 세션 삭제는 거부
            await pilot.pause()
            assert (store_of(tmp_path) / "sessions" / "old1.json").exists()
            lst.highlighted = _panel_ids(app).index("old2")
            await pilot.press("d")                                       # 다른 세션은 확인 모달 뒤 삭제
            await _click(pilot, "#confirm_yes")
            assert await _wait(pilot, lambda: not (store_of(tmp_path) / "sessions" / "old2.json").exists())
            assert "old2" not in _panel_ids(app)
    asyncio.run(go())


def test_what_a_deleted_session_has_running_ends_with_it(tmp_path):
    from koda import proc
    from koda.tui.widgets import SessionPanel

    async def fake(task, ws, approver, on_token, on_phase, **kw):
        jobs = kw["session"].jobs
        await in_thread(jobs.start, "sleep 42.17", ["sleep", "42.17"], ws.root, {})
        await jobs.run("sleep 42.18 & echo up", ["sh", "-c", "sleep 42.18 & echo up"], ws.root, {"PATH": "/usr/bin:/bin"}, 5)
        await in_thread(jobs.start, "sleep 42.19 &", ["sh", "-c", "sleep 42.19 &"], ws.root, {"PATH": "/usr/bin:/bin"})        # its shell is gone at once
        return _result(final="켜 두었습니다")

    async def go():
        app = _make_app(tmp_path, fake)
        async with app.run_test(size=(120, 30)) as pilot:
            session = app.runner.session
            await _submit(pilot, "서버 켜줘")
            assert await _wait(pilot, lambda: session.path.exists() and not app._active.busy) and sorted(proc.still_up()) == ["sleep 42.17", "sleep 42.18 & echo up", "sleep 42.19 &"]
            await app._cmd_clear("")
            app.post_message(SessionPanel.Delete(session.id))
            await _click(pilot, "#confirm_yes")
            assert await _wait(pilot, lambda: not proc.still_up())
    try:
        asyncio.run(go())
    finally:
        proc._reap()


@pytest.mark.parametrize("review", ["waits", "runs"])
def test_deleted_session_stays_deleted(tmp_path, monkeypatch, review):
    import koda.tui.app as A
    from koda.tui.widgets import SessionPanel
    monkeypatch.setattr(A, "_REVIEW_AFTER_S", 1.5 if review == "waits" else 0.05)
    started, deleted = [], []

    async def slow(session, memory, settings=None):
        started.append(session.id)
        while not deleted:              # the model answers when the session is gone
            await asyncio.sleep(0.02)
        return []

    monkeypatch.setattr(turn_mod, "review_session", slow)

    async def fake(task, ws, approver, on_token, on_phase, **kw):
        return _result(final="답")

    async def go():
        app = _make_app(tmp_path, fake)
        async with app.run_test(size=(120, 30)) as pilot:
            session = app.runner.session
            await _submit(pilot, "하나")
            assert await _wait(pilot, lambda: session.path.exists() and not app._active.busy and (review == "waits" or started))
            await app._cmd_clear("")
            app.post_message(SessionPanel.Delete(session.id))
            await _click(pilot, "#confirm_yes")
            assert await _wait(pilot, lambda: not session.path.exists())
            deleted.append(session.id)
            await asyncio.sleep(1.7 if review == "waits" else 0.5)
            assert not session.path.exists() and session.id not in _panel_ids(app)
            assert started == ([] if review == "waits" else [session.id])
    asyncio.run(go())


def test_title_of_a_turn_reaches_the_panel(tmp_path):
    titles = iter(["", "진짜 제목", "진짜 제목"])

    async def fake(task, ws, approver, on_token, on_phase, **kw):
        on_token("답")
        return _result(final="답", title=next(titles))

    async def go():
        session = Session(tmp_path)
        app = _make_app(tmp_path, fake, session=session)
        async with app.run_test(size=(120, 30)) as pilot:
            await _submit(pilot, "안녕")
            assert await _wait(pilot, _turn_done(app))
            assert session.title == "" and "안녕" in _panel_row(app, 0)   # 제목 전엔 질의 앞부분
            await _submit(pilot, "README 요약해줘")
            assert await _wait(pilot, lambda: not app._active.busy and len(app._active.conv.query(".turn-footer")) == 2)
            assert session.title == "진짜 제목" and "진짜 제목" in _panel_row(app, 0)
    asyncio.run(go())



def test_rename_sets_manual_title(tmp_path):
    async def go():
        app = _make_app(tmp_path, None)
        async with app.run_test(size=(120, 30)) as pilot:
            await _submit(pilot, "/rename 패널 작업")
            await pilot.pause()
            s = app.runner.session
            assert s.title == "패널 작업" and s.title_manual is True
            assert "패널 작업" in _panel_row(app, 0)
    asyncio.run(go())


def test_compact_reports_what_it_saved(tmp_path, monkeypatch):
    sizes = iter([(90_000, 12_000), (3_000, 3_000)])

    async def fake_compact(session, ws, settings=None, mcp_tools=(), on_phase=None):
        return next(sizes)

    monkeypatch.setattr(runner_mod, "compact", fake_compact)

    async def go():
        app = _make_app(tmp_path, None)
        async with app.run_test(size=(120, 30)) as pilot:
            await _submit(pilot, "/compact")
            assert await _wait(pilot, lambda: not app._active.busy and app.query(".trace"))
            assert _static_text(app.query_one(".trace")) == "≡ 모델이 보는 대화의 앞부분을 요약으로 줄였습니다 · 약 90,000 → 12,000 토큰" and not app._notifications
            assert _static_text(app.query_one("#statusline")).endswith("%")
            await _submit(pilot, "/compact")
            assert await _wait(pilot, lambda: _said(app, "줄일 만큼 긴 앞부분이 없습니다")) and len(app.query(".trace")) == 1
    asyncio.run(go())


def test_panel_shows_running_state_during_turn(tmp_path):
    async def fake(task, ws, approver, on_token, on_phase, **kw):
        on_token("진행")
        await asyncio.sleep(0.6)
        return _result(final="진행")

    async def go():
        app = _make_app(tmp_path, fake)
        async with app.run_test(size=(120, 30)) as pilot:
            await _submit(pilot, "질문")
            assert await _wait(pilot, lambda: "작업 중" in _panel_row(app, 0))
            assert await _wait(pilot, _turn_done(app))
            assert "작업 중" not in _panel_row(app, 0)                     # 턴이 끝나면 대기 표시로 복귀
    asyncio.run(go())


async def _panel_key(pilot, key):
    """세션 패널에 포커스를 두고 키를 누른다."""
    lst = pilot.app.query_one("#sp_list")
    lst.focus()
    await pilot.pause()
    await pilot.press(key)
    await pilot.pause()


async def _panel_open(pilot, session_id):
    lst = pilot.app.query_one("#sp_list")
    lst.focus()
    await pilot.pause()
    lst.highlighted = _panel_ids(pilot.app).index(session_id)
    await pilot.press("enter")
    await pilot.pause()


def test_background_turn_continues_while_other_session_answers(tmp_path):
    """세션 A 가 답변하는 도중 패널로 B 를 열어 질의할 수 있고, 두 턴이 각자의 대화 영역에서 나란히 끝난다."""
    go_on = {"A": False, "B": False}

    async def fake(task, ws, approver, on_token, on_phase, **kw):
        who = task[0]
        on_token(f"{who} 답변 시작")
        while not go_on[who]:          # 스레드마다 루프가 달라 asyncio.Event 대신 플래그를 폴링한다
            await asyncio.sleep(0.02)
        return _result(final=f"{who} 답변 시작", title=f"{who} 세션")

    async def go():
        app = _make_app(tmp_path, fake)
        async with app.run_test(size=(120, 30)) as pilot:
            a = app.runner.session.id
            await _submit(pilot, "A 질문")
            assert await _wait(pilot, lambda: app._runs[a].busy and "A 답변" in _written(app._runs[a]))
            await _panel_key(pilot, "n")                          # 답변 중에도 패널로 새 세션을 연다
            assert await _wait(pilot, lambda: app._active_id != a)
            b = app._active_id
            assert app._runs[a].busy and not app._runs[b].busy    # A 는 배경에서 계속 돈다
            await _submit(pilot, "B 질문")
            assert await _wait(pilot, lambda: app._runs[b].busy)
            go_on["B"] = True
            assert await _wait(pilot, lambda: not app._runs[b].busy)
            assert app._runs[a].busy                              # B 가 끝나도 A 는 그대로 진행
            go_on["A"] = True
            assert await _wait(pilot, lambda: not app._runs[a].busy)
            # 각 세션의 답변은 자기 대화 영역에만 쌓인다
            assert _written(app._runs[a]) == "A 답변 시작" and _written(app._runs[b]) == "B 답변 시작"
            assert len(app._runs[a].conv.query(".turn-footer")) == 1
            assert len(app._runs[b].conv.query(".turn-footer")) == 1
            assert app._runs[a].conv.display is False and app._runs[b].conv.display is True
            assert len(app._runs[a].session.turns) == 1 and len(app._runs[b].session.turns) == 1
            assert app._runs[a].session.title == "A 세션" and app._runs[b].session.title == "B 세션"
    asyncio.run(go())


def test_switching_back_to_busy_session_shows_its_screen(tmp_path):
    """답변 중인 세션으로 돌아가면 그 세션의 화면·활동바가 보인다."""
    go_on = {"go": False}

    async def fake(task, ws, approver, on_token, on_phase, **kw):
        on_token("긴 답변")
        while not go_on["go"]:
            await asyncio.sleep(0.02)
        return _result(final="긴 답변")

    async def go():
        app = _make_app(tmp_path, fake)
        async with app.run_test(size=(120, 30)) as pilot:
            a = app.runner.session.id
            await _submit(pilot, "A 질문")
            assert await _wait(pilot, lambda: app._runs[a].busy)
            await _panel_key(pilot, "n")
            assert await _wait(pilot, lambda: app._active_id != a)
            assert not app.query_one("#activity").display          # 새 세션은 조용하다
            await _panel_open(pilot, a)                            # 답변 중인 세션으로 복귀
            assert app._active_id == a and app._active.conv is app._runs[a].conv
            assert app.query_one("#activity").display              # 활동바가 그 세션 기준으로 돌아온다
            go_on["go"] = True
            assert await _wait(pilot, _turn_done(app))
    asyncio.run(go())


def test_panel_state_glyphs_and_branch(tmp_path, monkeypatch):
    """상태 글리프 어휘: 실행 중 스피너 · 승인 대기 ◐ · 실패 ✗ · 안 읽은 답 ● · 하던 일 ◌ · 그 외 ○. 두 번째 줄엔 브랜치와 시각."""
    import koda.tui.app as A

    monkeypatch.setattr(A, "git_ref", lambda root: "feat/x")
    other = Session(tmp_path, session_id="old1")
    other.title = "지난 작업"
    other.branch = "main"
    other.add_turn("q", "a")
    other.save()

    async def boom(task, ws, approver, on_token, on_phase, **kw):
        raise RuntimeError("boom")

    async def go():
        app = _make_app(tmp_path, boom)
        async with app.run_test(size=(120, 30)) as pilot:
            cur = app.runner.session
            assert cur.branch == "feat/x"   # 세션에 브랜치가 새겨진다
            assert "○ " in _panel_row(app, 0) and "⎇ feat/x" in _panel_row(app, 0)
            row_other = _panel_row(app, _panel_ids(app).index("old1"))
            assert row_other.startswith("○ ") and "⎇ main" in row_other
            await _submit(pilot, "실패할 질의")
            assert await _wait(pilot, _turn_done(app))
            assert app._active.state == "failed" and "✗ " in _panel_row(app, 0)
            assert "실패 · " in _panel_row(app, 0)
    asyncio.run(go())


def test_panel_approval_glyph_is_yellow_not_error(tmp_path):
    """승인 대기는 ◐(노랑)이고 빨강 ✗ 는 실패 전용이다."""
    record = []

    async def go():
        app = _make_app(tmp_path, _approval_fake(record))
        async with app.run_test(size=(120, 30)) as pilot:
            await _submit(pilot, "테스트 실행해줘")
            assert await _wait(pilot, lambda: app._active.state == "approval")
            def _row():         # 상태 전환과 패널 갱신 시점이 다르다
                return app.query_one("#sp_list").get_option_at_index(0).prompt
            assert await _wait(pilot, lambda: _row().plain.startswith("◐ "))
            row = _row()
            assert "답해 주세요" in row.plain
            assert any("$text-warning" in str(sp.style) for sp in row.spans) and not any("error" in str(sp.style) for sp in row.spans)
            await _click(pilot, "#approve")
            assert await _wait(pilot, _turn_done(app))
    asyncio.run(go())


def test_panel_time_is_last_answer_and_order_stable_on_switch(tmp_path):
    """패널 시각은 마지막 답변 시각으로 고정되고, 세션을 오가도 순서가 바뀌지 않는다."""
    import time as _t

    old = Session(tmp_path, session_id="old1")
    old.title = "지난 작업"
    old.add_turn("이전 질문", "이전 답변")
    old.updated_at = _t.time() - 3 * 3600          # 3시간 전 답변
    old.save()

    async def fake(task, ws, approver, on_token, on_phase, **kw):
        on_token("답")
        return _result(final="답")

    async def go():
        app = _make_app(tmp_path, fake)
        async with app.run_test(size=(120, 30)) as pilot:
            new_id = app.runner.session.id
            assert "대화 없음" in _panel_row(app, 0)                 # 아직 답변이 없는 세션
            await _submit(pilot, "질문")
            assert await _wait(pilot, _turn_done(app))
            assert _panel_ids(app) == [new_id, "old1"]              # 방금 답변받은 세션이 위
            assert "방금" in _panel_row(app, 0) and "3시간 전" in _panel_row(app, 1)
            await _panel_open(pilot, "old1")                        # 전환은 시각·순서를 바꾸지 않는다
            assert app._active_id == "old1"
            assert _panel_ids(app) == [new_id, "old1"]
            assert "3시간 전" in _panel_row(app, 1) and "방금" in _panel_row(app, 0)
            await _submit(pilot, "이전 세션에 이어서")               # 답변을 받으면 그때 위로 올라온다
            assert await _wait(pilot, _turn_done(app))
            assert _panel_ids(app) == ["old1", new_id]
            assert "방금" in _panel_row(app, 0)
    asyncio.run(go())


def test_model_wizard_picks_provider_then_fills_values(tmp_path, monkeypatch):
    # /model 만 치면 provider 목록 → 선택한 provider 의 모델명·base_url·키 입력 창. 마지막 칸 Enter 로 적용된다.
    from koda.config import ModelSettings

    st = ModelSettings(_env_file=None, model="deepseek-v4-flash", deepseek_api_key="dk", local_model="qwen3.8-27b")

    async def go():
        app = KodaTui(Workspace(tmp_path), Session(tmp_path), Memory(tmp_path), None, auto_yes=True, model_name="deepseek-v4-flash", settings=st)
        async with app.run_test(size=(120, 34)) as pilot:
            await _submit(pilot, "/model")
            assert await _wait(pilot, lambda: type(app.screen).__name__ == "ModelScreen")
            assert not app.screen.query_one("#model_form").display
            names = app.screen.query_one("#model_providers")
            assert names.highlighted == [option.id for option in names.options].index("deepseek")
            assert [str(names.get_option(name).prompt).count("현재: ") for name in ("local", "deepseek", "openai")] == [0, 1, 0]
            names.highlighted = names.get_option_index("openai")
            await pilot.press("enter")
            assert await _wait(pilot, lambda: app.screen.query_one("#model_form").display)
            assert app.screen.query_one("#m_url").value == "https://api.openai.com/v1"    # 프로필 기본값이 미리 채워짐
            assert app.screen.query_one("#m_name").value == ""                            # 다른 provider 라 모델명은 비어 있음
            await pilot.press(*"gpt-5.6", "enter")                                        # 모델명 → 다음 칸
            await pilot.press("enter")                                                    # base_url 그대로 → 다음 칸
            await pilot.press(*"ok", "enter")                                             # 키 → 적용
            assert await _wait(pilot, lambda: app.runner.settings.model == "gpt-5.6")
            assert app.runner.settings.api_key == "ok" and app.runner.settings.primary == "cloud"
            assert _static_text(app.query_one("#statusline")).startswith("gpt-5.6 · 묻지 않음 (yolo)")
            await _submit(pilot, "/model")
            assert await _wait(pilot, lambda: type(app.screen).__name__ == "ModelScreen")
            assert app.screen.query_one("#model_providers").highlighted_option.id == "openai"         # the one in use
            app.screen.query_one("#model_providers").highlighted = 0
            await pilot.press("enter")                                                    # local 선택: 현재 로컬 값이 채워짐
            assert await _wait(pilot, lambda: app.screen.query_one("#model_form").display)
            assert app.screen.query_one("#m_name").value == "qwen3.8-27b"
            await pilot.press("escape")                                                   # 뒤로(목록)
            assert await _wait(pilot, lambda: not app.screen.query_one("#model_form").display)
            await pilot.press("escape")                                                   # 닫기
            assert await _wait(pilot, lambda: type(app.screen).__name__ != "ModelScreen")
            assert app.runner.settings.model == "gpt-5.6"                          # 취소는 설정을 바꾸지 않는다
    asyncio.run(go())


def test_edit_diff_is_shown_in_conversation_not_folded(tmp_path):
    """편집 diff 는 접힌 과정 박스 안이 아니라 대화에 직접 보인다. 이후 스텝은 diff 아래 새 그룹으로 간다."""
    async def go():
        app = _make_app(tmp_path, None)
        async with app.run_test(size=(120, 40)) as pilot:
            app.post_message(ToolStart("r1", "edit_file", "calc.py"))
            app.post_message(ToolEnd("r1", "Edited: calc.py (+1/-1)", name="edit_file", diff="@@ -1 +1 @@\n-x = 1\n+x = 10"))
            assert await _wait(pilot, lambda: _conv_types(app) == ["DiffBlock"])             # which says what the line of a step would say
            block = app.query_one(DiffBlock)
            # 다음 도구는 diff 아래 새 그룹으로 (시간순 유지)
            app.post_message(ToolStart("r2", "read_file", "calc.py"))
            assert await _wait(pilot, lambda: _conv_types(app) == ["DiffBlock", "ProcessGroup"])
            # 턴이 끝나 과정이 접혀도 diff 는 그대로 보인다
            app.post_message(ToolEnd("r2", "내용", ok=True, name="read_file"))
            groups = lambda: [w for w in app._active.turn.widgets if isinstance(w, ProcessGroup)]
            assert await _wait(pilot, groups)           # it stands in the conversation a moment before it belongs to the turn
            for w in groups():
                w.summarize()
            await pilot.pause()
            assert all(g.collapsed for g in app.query(ProcessGroup))
            assert block.display and block.is_attached
    asyncio.run(go())


def test_non_diff_edit_output_stays_in_step(tmp_path):
    """diff 가 아닌 편집 결과(실패 안내 등)는 대화에 별도 블록을 만들지 않는다."""
    async def go():
        app = _make_app(tmp_path, None)
        async with app.run_test(size=(120, 30)) as pilot:
            app.post_message(ToolStart("r1", "edit_file", "b.py"))
            app.post_message(ToolEnd("r1", "오류: old was not found in b.py.\nMost similar lines:", ok=False, name="edit_file"))
            assert await _wait(pilot, lambda: bool(app.query(StepLine)) and app.query_one(StepLine).failures == 1) and not app.query(DiffBlock)
    asyncio.run(go())


def test_mcp_screen_add_delete_and_persist(tmp_path, monkeypatch):
    """/mcp 에서 a 로 붙여넣어 추가하고, p 로 설정에 켜짐/꺼짐을 남기고, d 로 삭제한다. 모두 파일에 반영된다."""
    import json

    import koda.tui.app as A

    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    g = tmp_path / "home" / ".koda" / "mcps"; g.mkdir(parents=True)
    (g / "exa.json").write_text(json.dumps({"mcpServers": {"exa": {"url": "https://mcp.exa.ai/mcp"}}}), encoding="utf-8")

    reloaded = []

    async def fake_connect(dirs, timeout=20.0, cwd=None, **kw):
        reloaded.append(True)
        from koda.mcp import mcp_servers
        return mcp_servers(dirs, cwd)

    monkeypatch.setattr(A, "connect_mcp", fake_connect)

    async def go():
        app = KodaTui(Workspace(tmp_path), Session(tmp_path), Memory(tmp_path), [g], auto_yes=True)
        async with app.run_test(size=(120, 35)) as pilot:
            assert await _wait(pilot, lambda: not app._mcp_connecting)
            assert [s.name for s in app._mcp] == ["exa"]
            await _submit(pilot, "/mcp")
            assert await _wait(pilot, lambda: type(app.screen).__name__ == "McpScreen")

            await pilot.press("a")                                    # 추가 화면
            assert await _wait(pilot, lambda: isinstance(app.screen, McpAddScreen))
            app.screen.query_one("#mcp_add_input").value = "npx @playwright/mcp@latest"
            await pilot.press("enter")                                # it needs a name
            await pilot.pause()
            assert app.screen.focused.id == "mcp_add_name"
            await pilot.press(*"playwright", "enter")
            assert await _wait(pilot, lambda: (g / "playwright.json").exists())
            saved = json.loads((g / "playwright.json").read_text(encoding="utf-8"))
            assert saved["mcpServers"]["playwright"]["command"] == "npx @playwright/mcp@latest"
            assert await _wait(pilot, lambda: {s.name for s in app._mcp} == {"exa", "playwright"})
            # 화면이 열린 채로 목록이 갱신된다
            assert await _wait(pilot, lambda: {s.name for s in app.screen._servers} == {"exa", "playwright"})

            app.screen._selected = "exa"
            await pilot.press("p")
            assert await _wait(pilot, lambda: json.loads((g / "exa.json").read_text())["mcpServers"]["exa"].get("enabled") is False)

            app.screen._selected = "playwright"                       # 삭제
            await pilot.press("d")
            await _click(pilot, "#confirm_yes")
            assert await _wait(pilot, lambda: not (g / "playwright.json").exists())
            assert reloaded                                            # 변경마다 다시 붙는다
    asyncio.run(go())


def test_mcp_add_rejects_garbage(tmp_path, monkeypatch):
    import koda.tui.app as A

    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    g = tmp_path / "home" / ".koda" / "mcps"; g.mkdir(parents=True)

    async def fake_connect(dirs, timeout=20.0, cwd=None, **kw):
        return []

    monkeypatch.setattr(A, "connect_mcp", fake_connect)

    async def go():
        app = KodaTui(Workspace(tmp_path), Session(tmp_path), Memory(tmp_path), [g], auto_yes=True)
        async with app.run_test(size=(120, 35)) as pilot:
            assert await _wait(pilot, lambda: not app._mcp_connecting)
            await _submit(pilot, "/mcp")
            assert await _wait(pilot, lambda: type(app.screen).__name__ == "McpScreen")
            await pilot.press("a")
            assert await _wait(pilot, lambda: isinstance(app.screen, McpAddScreen))
            app.screen.query_one("#mcp_add_input").value = "{망가진 json"
            await pilot.press("enter")
            assert await _wait(pilot, lambda: _said(app, "추가하지 못했습니다: JSON 이 아닙니다: Expecting property name"))
            assert not list(g.glob("*.json"))                          # 아무 파일도 만들지 않는다
    asyncio.run(go())


def test_context_grid_allocation(tmp_path):
    """격자 배분: 토큰이 있으면 최소 한 칸, 총합은 격자 칸 수를 넘지 않는다. 칸당 토큰은 예산에 비례한다."""
    from koda.config import ModelSettings
    from koda.tui.app import _GRID_CELLS

    async def go():
        st = ModelSettings(_env_file=None, model="deepseek-v4-flash", deepseek_api_key="dk",
                           context_budget_tokens=1_000_000)
        session = Session(tmp_path)
        app = KodaTui(Workspace(tmp_path), session, Memory(tmp_path), None, auto_yes=True,
                      run_task_fn=None, model_name="m", settings=st)
        async with app.run_test() as pilot:
            rows = app._context_rows(app._active)
            cells = app._grid_cells(rows)
            assert len(cells) == len(rows)
            assert sum(cells) <= _GRID_CELLS
            # 1M 예산에서는 모든 범주가 칸당 토큰(20k)보다 작지만 사라지지 않는다
            assert all(n >= 1 for n, (_, tok, _, _) in zip(cells, rows) if tok > 0)
            assert app._ctx_budget / _GRID_CELLS == 20_000

            app._settings = ModelSettings(_env_file=None, model="deepseek-v4-flash",
                                          deepseek_api_key="dk", context_budget_tokens=122_000)
            app._baseline = None
            assert app._grid_cells(app._context_rows(app._active))                 # 예산이 줄어도 배분은 성립
            await pilot.pause()
    asyncio.run(go())


def test_context_rows_total_matches_gauge(tmp_path):
    """/context 범주 합계가 상태줄 게이지의 분자와 같다. 두 화면이 다른 값을 말하면 안 된다."""
    from langchain_core.messages import AIMessage

    async def go():
        session = Session(tmp_path)
        app = _make_app(tmp_path, None, session=session)
        async with app.run_test() as pilot:
            session.transcript.user("질문")
            session.transcript.ai(AIMessage("답", usage_metadata={"input_tokens": 90_000, "output_tokens": 500, "total_tokens": 90_500}), meter=app._meter)
            await pilot.pause()
            rows = app._context_rows(app._active)
            assert sum(tok for _, tok, _, _ in rows) == app._ctx_tokens(app._active)
            assert app._ctx_tokens(app._active) == 90_500
    asyncio.run(go())


# --- 답변 중에 보낸 요청: 대기열 ---

def _held(go_on, seen, end=None):
    """run_task stand-in that waits for go_on["go"] and then ends the way end(task, kw) says."""
    async def fake(task, ws, approver, on_token, on_phase, **kw):
        seen.append(task)
        while not go_on.get("go"):
            await asyncio.sleep(0.02)
        if end:
            end(task, kw)
        on_token(f"{task} 답")
        return _result(final=f"{task} 답")
    return fake


def _said(app, text) -> bool:
    return any(text in n.message for n in app._notifications)


def test_slips_do_not_end_koda_and_the_turn_at_work(tmp_path, monkeypatch, home):
    import json

    import koda.tui.app as A
    from koda.config import ModelSettings
    from koda.mcp import mcp_servers
    folder = home / ".koda" / "mcps"
    folder.mkdir(parents=True)
    (folder / "ctx.json").write_text(json.dumps({"mcpServers": {"ctx": {"url": "http://localhost:9/mcp"}}}))
    saved = Session(tmp_path, "5168b737")
    saved.add_turn("하나", "답")
    saved.save()
    (saved.path.parent / "5168b737 2.json").write_text(saved.path.read_text())          # as a sync client leaves a second copy
    (saved.path.parent / "broken.json").write_text("")
    go_on, seen, connect = {}, [], {}

    async def slow_connect(dirs, timeout=20.0, cwd=None, **kw):
        while not connect.get("go"):
            await asyncio.sleep(0.02)
        return mcp_servers(dirs, cwd)

    def read_only(*a, **k):
        raise PermissionError(13, "Permission denied")

    def no_address(settings):
        raise ValueError("Invalid IDNA hostname")

    monkeypatch.setattr(A, "match_local_server", no_address)
    monkeypatch.setattr(A, "connect_mcp", slow_connect)
    monkeypatch.setattr(A, "write_config", read_only)
    monkeypatch.setattr(A, "set_enabled", read_only)
    monkeypatch.setattr(Memory, "remember", read_only)

    async def go():
        app = KodaTui(Workspace(tmp_path), Session(tmp_path), Memory(tmp_path), [folder], auto_yes=True, run_task_fn=_held(go_on, seen), settings=ModelSettings(_env_file=None, api_key="k"))
        async with app.run_test(size=(120, 35)) as pilot:
            at_work = app._active
            await _submit(pilot, "긴 일")
            assert await _wait(pilot, lambda: bool(seen))
            await _submit(pilot, "/mcp")                            # while koda still connects, so the list is empty at first
            assert await _wait(pilot, lambda: type(app.screen).__name__ == "McpScreen")
            connect["go"] = True
            assert await _wait(pilot, lambda: app.screen.query_one("#mcp_list").option_count == 1)
            await pilot.press("a")
            assert await _wait(pilot, lambda: isinstance(app.screen, McpAddScreen))
            app.screen.query_one("#mcp_add_input").value = 'npx -y my-mcp --header "Authorization: Bearer x'
            app.screen.query_one("#mcp_add_name").value = "mine"
            await pilot.press("enter")
            assert await _wait(pilot, lambda: _said(app, "No closing quotation"))
            await pilot.press("p")                                  # settings that another tool manages
            assert await _wait(pilot, lambda: _said(app, "저장 실패"))
            await pilot.press("escape")
            await _submit(pilot, "/remember 테스트는 make check")
            assert await _wait(pilot, lambda: _said(app, "권한 없음") and app.query_one("#prompt").text.startswith("/remember"))
            await _submit(pilot, "/model m provider=local base_url=http://xn--")
            assert await _wait(pilot, lambda: _said(app, "Invalid IDNA hostname"))
            for theme in app.available_themes:                      # /theme lists them all
                app.theme = theme
                app._tick_activity()
                app._refresh_statusline()
                await pilot.pause()
            for name in ("5168b737 2", "broken"):
                await _submit(pilot, f"/resume {name}")
                assert await _wait(pilot, lambda: app._active_id == "5168b737 2" and (name != "broken" or _said(app, "세션 broken 의 파일을 읽지 못했습니다: ")))
            go_on["go"] = True
            assert await _wait(pilot, lambda: not at_work.busy) and [t["task"] for t in at_work.session.turns] == ["긴 일"]
    asyncio.run(go())


def test_a_turn_keeps_the_servers_it_began_with(tmp_path, monkeypatch, home):
    import json

    import koda.mcp as M
    from test_mcp import _fake_adapters
    log, given, said, changed = [], [], [], {}
    _fake_adapters(monkeypatch, log)
    folder = home / ".koda" / "mcps"
    folder.mkdir(parents=True)
    for name in ("db", "web"):
        (folder / f"{name}.json").write_text(json.dumps({"mcpServers": {name: {"url": f"http://{name}"}}}))

    async def fake(task, ws, approver, on_token, on_phase, **kw):
        given.append([t.name for t in kw["mcp_tools"]])
        while not changed:
            await asyncio.sleep(0.02)
        said.append(await kw["mcp_tools"][0].ainvoke({"text": "x"}))
        return _result(final="답")

    async def go():
        app = KodaTui(Workspace(tmp_path), Session(tmp_path), Memory(tmp_path), [folder], auto_yes=True, run_task_fn=fake)
        async with app.run_test(size=(120, 35)) as pilot:
            assert await _wait(pilot, lambda: len(app._mcp_tools) == 2)
            await _submit(pilot, "하나")
            assert await _wait(pilot, lambda: bool(given))
            await _submit(pilot, "/mcp")
            assert await _wait(pilot, lambda: type(app.screen).__name__ == "McpScreen")
            await pilot.press("p")                      # db off for good
            assert await _wait(pilot, lambda: [s.enabled for s in app._mcp] == [False, True])
            await pilot.press("escape")
            changed["now"] = True
            assert await _wait(pilot, _turn_done(app)) and said == ["db:x"]
            assert await _wait(pilot, lambda: [e[1] for e in log if e[0] == "exit"] == ["db"])          # nobody needs it any more
            await _submit(pilot, "둘")
            assert await _wait(pilot, lambda: len(said) == 2) and given[1] == ["mcp__web__echo"]
            assert [e[1] for e in log if e[0] == "enter"] == ["db", "web"]                              # nothing was started anew
    asyncio.run(go())
    M.close_mcp()


def test_requests_typed_during_an_answer_run_in_order(tmp_path):
    go_on, seen = {}, []

    async def go():
        app = _make_app(tmp_path, _held(go_on, seen))
        async with app.run_test(size=(120, 30)) as pilot:
            for text in ("하나", "둘", "셋"):
                await _submit(pilot, text)
                await _wait(pilot, lambda: seen)
            assert await _wait(pilot, lambda: app._active.queue == ["둘", "셋"]) and seen == ["하나"]
            assert await _wait(pilot, lambda: "대기 중인 요청 2건" in _static_text(app.query_one("#activity")))
            go_on["go"] = True
            assert await _wait(pilot, lambda: len(app._active.session.turns) == 3 and not app._active.busy)
            assert seen == ["하나", "둘", "셋"] and app._active.queue == []
    asyncio.run(go())


@pytest.mark.parametrize("failure", [None, RuntimeError("서버 끊김")])
def test_waiting_requests_return_to_the_prompt_when_the_turn_does_not_end_well(tmp_path, failure):
    go_on, seen = {}, []

    def end(task, kw):
        raise failure

    async def go():
        app = _make_app(tmp_path, _held(go_on, seen, end if failure else None))
        async with app.run_test(size=(120, 30)) as pilot:
            await _submit(pilot, "하나")
            assert await _wait(pilot, lambda: seen and app.runner._turn is not None)
            await _submit(pilot, "둘")
            assert await _wait(pilot, lambda: app._active.queue == ["둘"])
            if failure:
                go_on["go"] = True
            else:
                await pilot.press("ctrl+c")
            assert await _wait(pilot, lambda: not app._active.busy)
            await pilot.pause()
            assert app.query_one("#prompt").text == "하나\n둘" and seen == ["하나"]       # nothing was done, so the request itself comes back too
            assert app._active.session.turns == []
    asyncio.run(go())


@pytest.mark.parametrize("did", [False, True])
def test_failed_turn_in_the_background_keeps_the_text_of_its_prompt(tmp_path, did):
    go_on, seen = {}, []

    def end(task, kw):
        if did:
            kw["tool_log"].calls.append(("edit_file", "a.py", True, "Edited: a.py"))
        raise RuntimeError("서버 끊김")

    async def go():
        app = _make_app(tmp_path, _held(go_on, seen, end))
        async with app.run_test(size=(120, 30)) as pilot:
            a, prompt = app._active_id, app.query_one("#prompt")
            await _submit(pilot, "하나")
            assert await _wait(pilot, lambda: bool(seen))
            prompt.text = "쓰던 글"
            await app._cmd_clear("")
            go_on["go"] = True
            assert await _wait(pilot, lambda: not app._runs[a].busy)
            await pilot.pause()
            assert prompt.text == ""
            await app._switch_to(a)
            assert prompt.text == "하나\n쓰던 글"             # no answer has come, whether a tool has run or not
    asyncio.run(go())


@pytest.mark.parametrize("steps, left", [
    (["read", "gone"], "하나\n둘"),                      # 둘 came in the middle of 하나
    (["read", "answer", "wait"], ""),                    # one answer to both, and the judge at work when the user stopped it
    (["chinese", "wait"], "하나"),                       # an answer koda has taken back is none
])
def test_what_has_no_answer_comes_back_to_the_prompt(tmp_path, steps, left):
    from harness import Run, calls, says
    (tmp_path / "a.py").write_text("x = 1\n")
    state = {}

    async def fake(task, ws, approver, on_token, on_phase, **kw):
        def play(step):
            def reply(messages):
                state["asked"] = until = time.monotonic() + 20
                while not state.get("sent") and time.monotonic() < until:            # the second request is there before the first reply is
                    time.sleep(0.01)
                if step == "wait":
                    state["waiting"] = True
                    time.sleep(1.5)
                return {"read": calls(("read_file", {"path": "a.py"})), "gone": RuntimeError("server gone"), "chinese": says("文件已经读完了，没有问题。")}.get(step) or says("답")
            return reply

        run = Run(ws.root, [play(s) for s in steps], work=False, transcript=kw["session"].transcript, log=kw["tool_log"], inbox=kw["inbox"], task=task)
        if steps == ["read", "answer", "wait"]:
            async def judge(stop):
                state["waiting"] = True
                await asyncio.sleep(30)
            run.agent._verified = judge
        run.agent.loop.on_token = on_token
        out = await run.go()
        return _result(final=out["answer"])

    async def go():
        app = _make_app(tmp_path, fake)
        async with app.run_test(size=(120, 30)) as pilot:
            await _submit(pilot, "하나")
            assert await _wait(pilot, lambda: state.get("asked"))           # before that the agent would take the second request along
            if left != "하나":
                await _submit(pilot, "둘")
                assert await _wait(pilot, lambda: app._active.queue == ["둘"])
            state["sent"] = True
            if "wait" in steps:
                assert await _wait(pilot, lambda: state.get("waiting"))
                await pilot.press("ctrl+c")
            assert await _wait(pilot, _turn_done(app)) and not app._active.queue
            await pilot.pause()
            assert app.query_one("#prompt").text == left
    asyncio.run(go())


def test_words_typed_during_the_final_answer_begin_the_next_turn(tmp_path):
    from harness import Run, says
    state, asked = {}, []

    async def fake(task, ws, approver, on_token, on_phase, **kw):
        def answer(messages):
            asked.append(task)
            while not state.get("sent"):
                time.sleep(0.01)
            return says(f"{task}의 답")

        run = Run(ws.root, [answer], work=False, transcript=kw["session"].transcript, log=kw["tool_log"], inbox=kw["inbox"], task=task)
        run.agent.loop.on_token = on_token
        return _result(final=(await run.go())["answer"])

    async def go():
        app = _make_app(tmp_path, fake)
        async with app.run_test(size=(120, 30)) as pilot:
            await _submit(pilot, "하나")
            assert await _wait(pilot, lambda: asked == ["하나"])
            for text in ("둘", "셋"):
                await _submit(pilot, text)
            assert await _wait(pilot, lambda: app._active.queue == ["둘", "셋"])
            state["sent"] = True
            assert await _wait(pilot, lambda: len(app._active.session.turns) == 2 and not app._active.busy)
            assert asked == ["하나", "둘"] and not app._active.queue and app.query_one("#prompt").text == ""
            log = app._active.session.transcript.entries
            assert [e.data["text"] for e in log if e.kind == "user"] == ["하나", "둘", "셋"] == [_static_text(w) for w in app._active.conv.query(".user-turn")]
            assert [t["answer"] for t in app._active.session.turns] == ["하나의 답", "둘의 답"]
    asyncio.run(go())


def test_commands_that_touch_the_running_turn_wait(tmp_path):
    go_on, seen = {}, []

    async def go():
        app = _make_app(tmp_path, _held(go_on, seen))
        async with app.run_test(size=(120, 30)) as pilot:
            await _submit(pilot, "하나")
            assert await _wait(pilot, lambda: bool(seen))
            await _submit(pilot, "/undo")
            await pilot.pause()
            assert app.query_one("#prompt").text == "/undo" and app._active.queue == []
            go_on["go"] = True
            assert await _wait(pilot, _turn_done(app))
    asyncio.run(go())


# --- 끊긴 턴의 기록과 되돌리기 ---

def test_stopped_turn_that_changed_something_is_kept_and_told_to_the_next_turn(tmp_path):
    given = []

    async def fake(task, ws, approver, on_token, on_phase, **kw):
        given.append([m.text for m in kw["session"].transcript.view()])
        if task == "하나":
            kw["tool_log"].calls.append(("edit_file", "a.py", True, "Edited: a.py"))
            await asyncio.sleep(30)
        return _result(final="답")

    async def go():
        app = _make_app(tmp_path, fake)
        async with app.run_test(size=(120, 30)) as pilot:
            await _submit(pilot, "하나")
            assert await _wait(pilot, lambda: given and app.runner._turn is not None)
            await pilot.press("ctrl+c")
            assert await _wait(pilot, lambda: not app._active.busy)
            assert any("수정한 파일: a.py" in f for f in _footers(app))
            assert app.query_one("#prompt").text == "하나"
            await _submit(pilot, "둘")
            assert await _wait(pilot, lambda: len(app._active.session.turns) == 2 and not app._active.busy)
            assert given[0] == [] and "changed files: a.py" in given[1][-1]
    asyncio.run(go())


@pytest.mark.parametrize("second", ["#confirm_yes", "#confirm_no"])
def test_undo_shows_the_files_and_puts_them_back(tmp_path, second):
    from koda.checkpoint import Checkpoints
    (tmp_path / "a.py").write_text("x = 1\n")

    async def fake(task, ws, approver, on_token, on_phase, **kw):
        kw["tool_log"].checkpoint = Checkpoints(tmp_path).take()
        kw["tool_log"].on_tool_start({"name": "edit_file"}, "", run_id="1", inputs={"path": "a.py"})
        (tmp_path / "a.py").write_text("x = 2\n")
        kw["tool_log"].on_tool_end("ok", run_id="1")
        kw["tool_log"].on_tool_start({"name": "run_command"}, "", run_id="2", inputs={"command": "cp a.py b.py"})
        (tmp_path / "b.py").write_text("new\n")
        kw["tool_log"].on_tool_end("exit_code=0\n", run_id="2")
        return _result(final="고침", route="edit", verdict="pass")

    async def go():
        app = _make_app(tmp_path, fake)
        async with app.run_test(size=(120, 30)) as pilot:
            await _submit(pilot, "고쳐줘")
            assert await _wait(pilot, _turn_done(app))
            await _submit(pilot, "/undo")
            await _asked(pilot)
            body = _static_text(app.query_one(".question-body", Static))
            assert "a.py (이전 상태로)" in body and "b.py" not in body
            await _click(pilot, "#confirm_yes")         # what a command has made, or the user, is a question of its own
            assert await _wait(pilot, lambda: "b.py (없앰)" in "".join(map(_static_text, app.query(".question-body"))))
            assert (tmp_path / "a.py").read_text() == "x = 2\n"          # nothing happens before the answer
            await _click(pilot, second)
            # The worker restores the files before it writes the note for the agent.
            assert await _wait(pilot, lambda: not app._active.busy and (tmp_path / "a.py").read_text() == "x = 1\n")
            assert (tmp_path / "b.py").exists() == (second == "#confirm_no")
            assert "/undo" in app._active.session.transcript.view()[-1].text
    asyncio.run(go())


def test_a_second_window_leaves_the_session_of_the_one_at_work_alone(tmp_path):
    from koda.checkpoint import Checkpoints
    from koda.config import ModelSettings
    (tmp_path / "a.py").write_text("x = 1\n")

    async def fake(task, ws, approver, on_token, on_phase, **kw):
        with kw["session"].working():           # as run_task does
            kw["session"].transcript.user(task)
            if task == "고쳐줘":
                kw["tool_log"].checkpoint = Checkpoints(tmp_path).take()
                kw["tool_log"].on_tool_start({"name": "edit_file"}, "", run_id="1", inputs={"path": "a.py"})
                (tmp_path / "a.py").write_text("x = 2\n")
                kw["tool_log"].on_tool_end("ok", run_id="1")
        return _result(final="답")

    async def go():
        session = Session(tmp_path, "s")
        app = KodaTui(Workspace(tmp_path), session, Memory(tmp_path), None, auto_yes=True, run_task_fn=fake, settings=ModelSettings(_env_file=None, api_key="k"))
        async with app.run_test(size=(120, 30)) as pilot:
            await _submit(pilot, "고쳐줘")
            assert await _wait(pilot, _turn_done(app))
            other = Session.load(tmp_path, "s")
            with other.working():
                other.transcript.user("한 시간 걸리는 일")
                before = other.transcript.path.read_bytes(), other.path.read_bytes()
                await _submit(pilot, "어디까지 했어?")
                assert await _wait(pilot, lambda: any("다른 koda 창에서 작업 중" in f for f in _footers(app)))
                await pilot.pause()
                assert app.query_one("#prompt").text == "어디까지 했어?"
                await _submit(pilot, "/undo")
                await _click(pilot, "#confirm_yes")
                assert await _wait(pilot, lambda: _said(app, "되돌리지 못했습니다: 세션 s") and not app._active.busy)
                app.clear_notifications()
                for command in ("/undo skip", "/compact"):
                    await _submit(pilot, command)
                    assert await _wait(pilot, lambda: _said(app, "다른 koda 창에서 작업 중") and not app._active.busy), command
                    app.clear_notifications()
                assert (other.transcript.path.read_bytes(), other.path.read_bytes()) == before and (tmp_path / "a.py").read_text() == "x = 2\n"
            await _submit(pilot, "이제 어때?")
            assert await _wait(pilot, lambda: [t["task"] for t in session.turns] == ["고쳐줘", "한 시간 걸리는 일", "이제 어때?"])        # what the other window did not finish stays too
    asyncio.run(go())


def test_a_turn_ends_with_its_answer_on_the_screen(tmp_path):
    """Its steps are folded then, and Textual moves the view to whatever is folded."""
    edit = ToolMessage("Edited: a.py", artifact="@@ -1 +60 @@\n" + "\n".join(f"+line {i}" for i in range(60)), tool_call_id="1", name="edit_file")

    async def fake(task, ws, approver, on_token, on_phase, **kw):
        handler = next(h for h in kw["extra_callbacks"] if isinstance(h, ToolActivityHandler))
        for i in range(4):
            for name, output in (("read_file", "1| x"), ("edit_file", edit)):
                handler.on_tool_start({"name": name}, "", run_id=f"{name}{i}", inputs={"path": "a.py"})
                handler.on_tool_end(output, run_id=f"{name}{i}")
            await asyncio.sleep(0.05)
        on_token("다 고쳤습니다.")
        return _result(final="다 고쳤습니다.")

    async def go():
        app = _make_app(tmp_path, fake)
        async with app.run_test(size=(120, 40)) as pilot:
            await _submit(pilot, "고쳐줘")
            assert await _wait(pilot, _turn_done(app)) and len(app._active.conv.query(ProcessGroup)) == 4
            for _ in range(8):
                await asyncio.sleep(0.05)
                await pilot.pause()
            assert app._active.conv.max_scroll_y > 100 and app._active.conv.scroll_y == app._active.conv.max_scroll_y
            first = app._active.conv.query(ProcessGroup).first()        # one the user opens or folds is still brought into view
            first.collapsed = False
            assert await _wait(pilot, lambda: app._active.conv.scroll_y < 15)
    asyncio.run(go())


@pytest.mark.parametrize("phase, stays", [("sent_back:no_work", ["돌려 보겠습니다.", "하나가 실패합니다."]), ("lost:cut", ["돌려 보겠습니다.", "모든 테스트가 통하나가 실패합니다."]),
                                          ("edit:빠진 것: 하나", ["돌려 보겠습니다.", "모든 테스트가 통과했습니다.", "하나가 실패합니다."])])
def test_an_objection_takes_every_piece_of_an_answer_a_broken_try_its_own(tmp_path, phase, stays):
    async def fake(task, ws, approver, on_token, on_phase, **kw):
        post = next(h for h in kw["extra_callbacks"] if isinstance(h, ToolActivityHandler))._post
        from koda.tui.model import ReplyStart
        post(ReplyStart())
        on_token("돌려 보겠습니다.")
        post(ToolStart("r1", "run_command", "pytest"))
        post(ToolEnd("r1", "run_command", "exit_code=1", True))
        post(ReplyStart())
        on_token("모든 테스트가 통")            # cut by the output limit
        post(ReplyStart())
        on_token("과했습니다.")
        on_phase(phase)
        post(ReplyStart())
        on_token("하나가 실패합니다.")
        return _result(final="하나가 실패합니다.")

    async def go():
        app = _make_app(tmp_path, fake)
        async with app.run_test(size=(120, 40)) as pilot:
            await _submit(pilot, "돌려줘")
            assert await _wait(pilot, _turn_done(app))
            assert [md.source for md in app._active.conv.query("Markdown.answer")] == stays
            said = [_static_text(w) if w.has_class("trace") else w.source for w in app._active.conv.children if w.has_class("trace") or w.has_class("answer")]
            assert said == (stays[:2] + ["↻ 검증에서 걸려 이어서 고칩니다 · 빠진 것: 하나"] + stays[2:] if phase.startswith("edit") else stays)
    asyncio.run(go())


def _drawn(app) -> str:
    """The rows of the conversation as they stand in the window."""
    region = app._active.conv.region
    rows = ["".join(s.text for s in strip)[region.x:region.right].rstrip() for strip in app.screen._compositor.render_strips()][region.y:region.bottom]
    return "\n".join(row for row in rows if row.strip())


@pytest.mark.parametrize("before, broken, after, rows", [
    ("고친 파일:\n\n- a.py\n- b.py\n- c", ".p", ".py\n- d.py", ["a.py", "b.py", "c.py", "d.py"]),
    ("이렇게 씁니다.\n\n```python\nx = 1\ny = 2\nz", " =", " = 3\n```\n\n끝.", ["x = 1", "y = 2", "z = 3", "끝."]),
    ("| 파일 | 일 |\n|---|---|\n| a.py | 고침 |\n| b.py", " | 지", " | 지움 |\n", ["a.py", "고침", "b.py", "지움"]),
])
def test_a_broken_try_in_the_middle_of_an_answer_takes_no_line_with_it(tmp_path, before, broken, after, rows):
    from koda.tui.model import ReplyStart

    async def fake(task, ws, approver, on_token, on_phase, **kw):
        post = next(h for h in kw["extra_callbacks"] if isinstance(h, ToolActivityHandler))._post
        for piece in (before, broken, after):
            post(ReplyStart())
            for i in range(0, len(piece), 4):
                on_token(piece[i:i + 4])
            await asyncio.sleep(0.05)
            if piece == broken:
                on_phase("lost:cut")
        return _result(final=before + after)

    async def go():
        app = _make_app(tmp_path, fake)
        async with app.run_test(size=(100, 40)) as pilot:
            await _submit(pilot, "알려줘")
            assert await _wait(pilot, _turn_done(app))
            await pilot.pause(0.2)
            seen = _drawn(app)
            assert [md.source for md in app._active.conv.query("Markdown.answer")] == [before + after] and all(seen.count(row) == 1 for row in rows), seen
    asyncio.run(go())


def test_a_sentence_goes_on_after_a_try_that_broke_in_a_call(tmp_path):
    from koda.tui.model import ReplyStart

    async def fake(task, ws, approver, on_token, on_phase, **kw):
        post = next(h for h in kw["extra_callbacks"] if isinstance(h, ToolActivityHandler))._post
        post(ReplyStart())
        on_token("값은 1")            # cut
        post(ReplyStart())
        on_phase("tool:read_file")
        on_phase("lost:cut")
        post(ReplyStart())
        on_token("0 입니다.")
        return _result(final="값은 10 입니다.")

    async def go():
        app = _make_app(tmp_path, fake)
        async with app.run_test(size=(100, 40)) as pilot:
            await _submit(pilot, "값이 뭐야")
            assert await _wait(pilot, _turn_done(app))
            assert [md.source for md in app._active.conv.query("Markdown.answer")] == ["값은 10 입니다."]
    asyncio.run(go())


def test_what_was_said_before_a_refused_call_stays_when_the_next_answer_goes(tmp_path):
    from koda.tui.model import ReplyStart

    async def fake(task, ws, approver, on_token, on_phase, **kw):
        post = next(h for h in kw["extra_callbacks"] if isinstance(h, ToolActivityHandler))._post
        post(ReplyStart())
        on_token("권한을 올려 설치해 보겠습니다.")
        on_phase("tool:run_command")            # the gate refuses it
        post(ReplyStart())
        on_token("설치했습니다.")
        on_phase("sent_back:no_work")
        post(ReplyStart())
        on_token("설치하지 못했습니다.")
        return _result(final="설치하지 못했습니다.")

    async def go():
        app = _make_app(tmp_path, fake)
        async with app.run_test(size=(100, 40)) as pilot:
            await _submit(pilot, "설치해줘")
            assert await _wait(pilot, _turn_done(app))
            assert [md.source for md in app._active.conv.query("Markdown.answer")] == ["권한을 올려 설치해 보겠습니다.", "설치하지 못했습니다."]
    asyncio.run(go())


def test_the_view_follows_an_answer_also_after_a_key_that_asked_for_more(tmp_path):
    step = threading.Event()

    async def fake(task, ws, approver, on_token, on_phase, **kw):
        for i in range(120):
            on_token(f"{i} 번째 줄입니다.\n\n")
            while i == 60 and not step.is_set():
                await asyncio.sleep(0.02)
        return _result(final="끝")

    async def go():
        app = _make_app(tmp_path, fake)
        async with app.run_test(size=(120, 40)) as pilot:
            await _submit(pilot, "길게 써줘")
            at_end = lambda: app._active.conv.scroll_y == app._active.conv.max_scroll_y
            assert await _wait(pilot, lambda: app._active.conv.max_scroll_y > 60 and at_end())
            await pilot.pause(0.3)
            app._active.conv.action_page_down()             # as the wheel, or a key while a step has the focus: more than there is
            app._active.conv.action_scroll_down()
            before = app._active.conv.max_scroll_y
            step.set()
            assert await _wait(pilot, lambda: app._active.conv.max_scroll_y > before + 40) and await _wait(pilot, at_end)
            assert await _wait(pilot, _turn_done(app))
    asyncio.run(go())


@pytest.mark.parametrize("by", ["the prompt", "a step"])
@pytest.mark.parametrize("key", ["pageup", "home"])
def test_a_reader_gets_away_from_the_end_while_an_answer_is_written(tmp_path, key, by):
    stop = threading.Event()

    async def fake(task, ws, approver, on_token, on_phase, **kw):
        for i in range(2000):
            on_token(f"{i} 번째 줄입니다.\n\n")
            if i > 60:
                await asyncio.sleep(0.01)
            if stop.is_set():
                break
        return _result(final="끝")

    async def go():
        app = _make_app(tmp_path, fake)
        async with app.run_test(size=(120, 40)) as pilot:
            await _submit(pilot, "길게 써줘")
            assert await _wait(pilot, lambda: app._active.conv.max_scroll_y > 80)
            await (pilot.press(key) if by == "the prompt" else getattr(app._active.conv, {"pageup": "action_page_up", "home": "action_scroll_home"}[key])() or pilot.pause())         # the way up can be animated, and the next pieces come before it is over
            at = app._active.conv.scroll_y
            assert await _wait(pilot, lambda: app._active.conv.max_scroll_y > at + 60)
            assert app._active.conv.scroll_y <= at + 2 and app._active.conv.scroll_y < app._active.conv.max_scroll_y - 40
            stop.set()
            assert await _wait(pilot, _turn_done(app))
    asyncio.run(go())


def test_what_follows_a_call_that_never_ran_is_a_paragraph_of_its_own(tmp_path):
    from koda.tui.model import ReplyStart

    async def fake(task, ws, approver, on_token, on_phase, **kw):
        post = next(h for h in kw["extra_callbacks"] if isinstance(h, ToolActivityHandler))._post
        post(ReplyStart())
        on_token("left-pad 를 설치하겠습니다.")
        on_phase("tool:run_command")            # the user says no
        post(ReplyStart())
        on_token("## 결과\n- 설치하지 않")            # cut
        post(ReplyStart())
        on_token("았습니다.")
        return _result(final="끝")

    async def go():
        app = _make_app(tmp_path, fake)
        async with app.run_test(size=(100, 40)) as pilot:
            await _submit(pilot, "설치해줘")
            assert await _wait(pilot, _turn_done(app))
            assert [md.source for md in app._active.conv.query("Markdown.answer")] == ["left-pad 를 설치하겠습니다.", "## 결과\n- 설치하지 않았습니다."]
    asyncio.run(go())


def test_who_reads_further_up_during_a_turn_is_left_there(tmp_path):
    go_on, step = threading.Event(), threading.Event()

    async def fake(task, ws, approver, on_token, on_phase, **kw):
        handler = next(h for h in kw["extra_callbacks"] if isinstance(h, ToolActivityHandler))
        done = threading.Event()
        done.set()
        edit = ToolMessage("Edited: a.py", artifact="@@ -1 +60 @@\n" + "\n".join(f"+line {i}" for i in range(60)), tool_call_id="1", name="edit_file")
        for i in range(5):
            while not {2: step, 3: go_on}.get(i, step if i > 2 else done).is_set():
                await asyncio.sleep(0.02)
            handler.on_tool_start({"name": "edit_file"}, "", run_id=f"e{i}", inputs={"path": "a.py"})
            handler.on_tool_end(edit, run_id=f"e{i}")
            await asyncio.sleep(0.05)
        while go_on.is_set():
            await asyncio.sleep(0.02)
        on_token("끝.")
        return _result(final="끝.")

    async def go():
        app = _make_app(tmp_path, fake)
        async with app.run_test(size=(120, 40)) as pilot:
            await _submit(pilot, "고쳐줘")
            assert await _wait(pilot, lambda: len(app._active.conv.query(DiffBlock)) == 2 and app._active.conv.max_scroll_y > 60)
            assert await _wait(pilot, lambda: app._active.conv.scroll_y == app._active.conv.max_scroll_y)       # it follows by itself
            app._active.conv.action_page_down()             # as the wheel, or a key while a step has the focus: more than there is
            app._active.conv.action_scroll_down()
            step.set()
            conv = app._active.conv
            assert await _wait(pilot, lambda: len(conv.query(DiffBlock)) == 3) and await _wait(pilot, lambda: conv.scroll_y == conv.max_scroll_y)
            app._active.conv.scroll_to(y=5, animate=False)
            await pilot.pause()
            go_on.set()
            assert await _wait(pilot, lambda: len(app._active.conv.query(DiffBlock)) == 5)
            await pilot.pause()
            assert app._active.conv.scroll_y == 5
            go_on.clear()
            assert await _wait(pilot, _turn_done(app))
            await pilot.pause(0.3)
            assert app._active.conv.scroll_y == 5 and "End" in _static_text(app.query_one("#activity"))         # also when the answer has come
    asyncio.run(go())


def test_partial_undo_is_visible_on_the_existing_and_the_reopened_turn(tmp_path):
    session = Session(tmp_path)
    session.add_turn("둘 다 수정", "고쳤다", "pass")
    turn = session.turns[0]

    async def go():
        app = _make_app(tmp_path, None, session=session)
        async with app.run_test(size=(120, 30)) as pilot:
            assert await _wait(pilot, lambda: bool(app._active.conv.query(TurnEnd)))
            turn["undo_result"] = {"restored": ["a.py"], "remaining": ["b.py"]}
            app._tell_undone(app._active)
            await app._active.conv.mount(TurnEnd(turn))
            for end in app._active.conv.query(TurnEnd):
                line = _static_text(end)
                assert "일부 되돌림" in line and "a.py" in line and "b.py" in line
            turn["undo_result"] = {"restored": ["a.py", "b.py"], "remaining": []}
            turn["undone"] = True
            app._tell_undone(app._active)
            assert all("되돌림" in _static_text(end) and "일부" not in _static_text(end) for end in app._active.conv.query(TurnEnd))
    asyncio.run(go())


def test_nothing_is_put_back_while_another_session_works(tmp_path):
    """It can have begun after the question had come up."""
    from koda.checkpoint import Checkpoints
    (tmp_path / "a.py").write_text("x = 1\n")
    go_on = []

    async def fake(task, ws, approver, on_token, on_phase, **kw):
        if task == "고쳐줘":
            kw["tool_log"].checkpoint = Checkpoints(tmp_path).take()
            kw["tool_log"].on_tool_start({"name": "edit_file"}, "", run_id="1", inputs={"path": "a.py"})
            (tmp_path / "a.py").write_text("x = 2\n")
            kw["tool_log"].on_tool_end("ok", run_id="1")
        while task != "고쳐줘" and not go_on:
            await asyncio.sleep(0.02)
        return _result(final="끝")

    async def go():
        app = _make_app(tmp_path, fake)
        async with app.run_test(size=(120, 34)) as pilot:
            await _submit(pilot, "고쳐줘")
            assert await _wait(pilot, _turn_done(app))
            a = app._active_id
            await _submit(pilot, "/undo")
            await _asked(pilot)
            await _panel_key(pilot, "n")
            assert await _wait(pilot, lambda: app._active_id != a)
            await _submit(pilot, "오래 걸리는 일")
            assert await _wait(pilot, lambda: app._active.busy)
            await _panel_open(pilot, a)
            await _asked(pilot)
            await pilot.press("y", "enter")
            assert await _wait(pilot, lambda: _said(app, "끝난 뒤에 되돌리세요")) and not app._runs[a].busy and (tmp_path / "a.py").read_text() == "x = 2\n"
            go_on.append(True)
    asyncio.run(go())


def test_undo_of_a_turn_without_a_way_back_says_so(tmp_path):
    async def go():
        app = _make_app(tmp_path, None)
        async with app.run_test(size=(120, 30)) as pilot:
            app._active.session.add_turn("하나", "답", "pass", undo={"why": "스냅샷 저장소를 읽을 수 없다"})
            await _submit(pilot, "/undo")
            assert await _wait(pilot, lambda: any("읽을 수 없다" in n.message and "/undo skip" in n.message for n in app._notifications))
            assert not app.query(Question)
            await _submit(pilot, "/undo skip")
            assert await _wait(pilot, lambda: app._active.session.turns[0].get("skipped"))
            await _submit(pilot, "/undo")
            assert await _wait(pilot, lambda: any("되돌릴 수정이 없습니다" in n.message for n in app._notifications))
    asyncio.run(go())


# --- 끝난 답을 지키기, 섞이지 않는 요청 ---




def test_failure_to_save_does_not_offer_the_finished_request_again(tmp_path, monkeypatch):
    def full(self, save=Session.save):
        if not self.begun:
            raise OSError("disk full")
        return save(self)

    async def fake(task, ws, approver, on_token, on_phase, **kw):
        on_token("배포했다")
        return _result(final="배포했다")

    async def go():
        app = _make_app(tmp_path, fake)
        async with app.run_test(size=(120, 30)) as pilot:
            monkeypatch.setattr(Session, "save", full)
            await _submit(pilot, "배포해줘")
            assert await _wait(pilot, _turn_done(app))
            assert app.query_one("#prompt").text == "" and any("저장하지 못했습니다" in f for f in _footers(app))
    asyncio.run(go())


def test_requests_sent_in_one_burst_stay_apart(tmp_path):
    seen = []

    async def fake(task, ws, approver, on_token, on_phase, **kw):
        seen.append(task)
        return _result(final="답")

    async def go():
        app = _make_app(tmp_path, fake)
        async with app.run_test(size=(120, 30)) as pilot:
            app.query_one("#prompt").focus()
            await pilot.pause()
            from textual.events import Key
            for ch in "one":                    # all keys are in the queue before the app looks at the first one
                app.query_one("#prompt").post_message(Key(ch, ch))
            app.query_one("#prompt").post_message(Key("enter", "\r"))
            for ch in "two":
                app.query_one("#prompt").post_message(Key(ch, ch))
            app.query_one("#prompt").post_message(Key("enter", "\r"))
            assert await _wait(pilot, lambda: len(seen) == 2 and not app._active.busy)
            assert seen == ["one", "two"]
    asyncio.run(go())


def test_the_next_koda_begins_with_the_theme_that_was_chosen(tmp_path, home):
    from koda.config import load_model_settings
    env = home / ".koda" / ".env"
    env.parent.mkdir()
    env.write_text("OPENAI_API_KEY=k    # mine\n")

    async def go(command=""):
        app = KodaTui(Workspace(tmp_path), Session(tmp_path), Memory(tmp_path), None, auto_yes=True, settings=load_model_settings())
        async with app.run_test() as pilot:
            if command:
                await _submit(pilot, command)
                assert await _wait(pilot, lambda: app.theme == command.split()[1])
            return app.theme

    assert asyncio.run(go()) == "koda-dark"
    asyncio.run(go("/theme textual-light"))
    assert asyncio.run(go()) == "textual-light" and env.read_text().startswith("OPENAI_API_KEY=k    # mine\n")
    env.write_text("KODA_THEME=gone\n")
    assert asyncio.run(go()) == "koda-dark"


def test_every_session_keeps_its_own_half_written_request(tmp_path):
    async def go():
        app = _make_app(tmp_path, None)
        async with app.run_test(size=(120, 30)) as pilot:
            a, prompt = app.runner.session.id, app.query_one("#prompt")
            app.runner.session.add_turn("질문", "답")
            prompt.text = "A 에게 쓰던 글"
            await _panel_key(pilot, "n")
            assert await _wait(pilot, lambda: app._active_id != a)
            assert prompt.text == ""
            prompt.text = "B 에게 쓰던 글"
            await app._switch_to(a)
            assert prompt.text == "A 에게 쓰던 글"
    asyncio.run(go())


def test_what_is_pasted_is_not_lost(tmp_path):
    from textual.events import Paste

    async def go():
        app, given = _make_app(tmp_path, None), []
        async with app.run_test(size=(120, 34)) as pilot:
            app.push_screen(McpAddScreen(), given.append)
            await _asked(pilot, "#mcp_add_input")
            app.screen.focused.post_message(Paste('{"mcpServers": {\n  "docs": {"command": "x"}\n}}'))
            await pilot.pause()
            await pilot.press("enter")
            assert await _wait(pilot, lambda: given) and json.loads(given[0][0]) == {"mcpServers": {"docs": {"command": "x"}}}
    asyncio.run(go())


@pytest.mark.parametrize("asks", [False, True])
def test_ctrl_q_leaves_in_the_middle_of_work_when_pressed_twice(tmp_path, asks):
    async def fake(task, ws, approver, on_token, on_phase, **kw):
        if asks:
            await in_thread(lambda: approver("run_command", {"command": "npm install left-pad"}))
        await asyncio.sleep(60)

    async def go():
        session = Session(tmp_path)
        app = _make_app(tmp_path, fake, session=session)
        async with app.run_test(size=(100, 30)) as pilot:
            await _submit(pilot, "오래 걸리는 일")
            assert await _wait(pilot, lambda: app._active.busy and app.runner._turn is not None and (not asks or app._active.question is not None))
            await pilot.press("ctrl+q")
            assert await _wait(pilot, lambda: _said(app, "한 번 더 누르면")) and not app._exit and app._active.busy
            await pilot.press("ctrl+q")
            assert await _wait(pilot, lambda: app.return_value is not None)
        assert session.path.exists()        # to go on with
    asyncio.run(go())


def test_quit_in_the_palette_asks_as_the_key_does(tmp_path):
    async def go():
        app = _make_app(tmp_path, None)
        async with app.run_test() as pilot:
            app._begin(app._active)
            leave, = [does for name, _, does in app.finds if name == "/exit"]
            leave()
            await pilot.pause()
            assert app.return_value is None and await _wait(pilot, lambda: _said(app, "한 번 더 누르면"))
            leave()
            assert await _wait(pilot, lambda: app.return_value is not None)
    asyncio.run(go())


def test_koda_survives_a_window_that_gets_very_narrow(tmp_path):
    async def go():
        app = _make_app(tmp_path, None)
        async with app.run_test(size=(120, 30)) as pilot:
            panel, prompt = app.query_one("#session_panel"), app.query_one("#prompt")
            assert panel.display
            app.query_one("#sp_list").focus()
            for width in (99, 60, 35, 34, 33, 32, 29):
                await pilot.resize_terminal(width, 30)
                await pilot.pause()
                assert not panel.display and prompt.has_focus and app._exception is None
            await pilot.press("ctrl+b")             # by hand it can be opened there all the same
            for width in (34, 33, 29, 60):
                await pilot.resize_terminal(width, 30)
                await pilot.pause()
                assert panel.display and app._exception is None
            await pilot.resize_terminal(120, 30)
            await pilot.pause()
            assert panel.display
    asyncio.run(go())


def test_what_is_typed_while_koda_starts_is_written_as_it_was_typed(tmp_path, monkeypatch):
    words, mounts = "do not 멈추지 말고", KodaTui.on_mount          # d and n are shortcuts in the list of sessions

    def on_mount(app):
        for letter in words[:9]:
            app.post_message(Key(letter, letter))
        mounts(app)
        for letter in words[9:]:
            app.post_message(Key(letter, letter))
    monkeypatch.setattr(KodaTui, "on_mount", on_mount)

    async def go():
        app = _make_app(tmp_path, None)
        async with app.run_test() as pilot:
            prompt = app.query_one("#prompt", PromptArea)
            assert await _wait(pilot, lambda: len(prompt.text) == len(words)) and prompt.text == words and app._active.question is None
    asyncio.run(go())


def test_letters_that_come_at_once_keep_their_order_when_the_prompt_gets_the_keys(tmp_path):
    """A keyboard for Chinese or Japanese writes several with one key."""
    async def go():
        app, words = _make_app(tmp_path, None), "今日は天気がいいから散歩に行く"
        async with app.run_test() as pilot:
            prompt = app.query_one("#prompt", PromptArea)
            app._active.conv.focus()
            await pilot.pause()
            for n, letter in enumerate(words):
                if n == 6:
                    prompt.focus()
                app.post_message(Key(letter, letter))
            assert await _wait(pilot, lambda: len(prompt.text) == len(words)) and prompt.text == words
    asyncio.run(go())


def test_a_shortcut_in_other_letters_is_not_passed_over_in_silence(tmp_path):
    async def go():
        app = _make_app(tmp_path, None)
        async with app.run_test(size=(120, 30)) as pilot:
            told = lambda: [n.message for n in app._notifications if "영문" in n.message]
            await pilot.press("ㅊ")                     # into the prompt
            assert app.query_one("#prompt", PromptArea).text == "ㅊ" and not told()
            await pilot.press("super+ㅊ")               # Cmd+C is for the terminal, which has copied the text
            assert not told()
            await pilot.press("ctrl+ㅊ", "ctrl+ㅊ", "ctrl+ㅊ")          # a terminal that does not say which key that is
            assert len(told()) == 1 and "Ctrl+ㅊ" in told()[0]
            app._pressed.clear()                        # a while later
            app.query_one("#sp_list").focus()           # n and d are shortcuts here
            await pilot.press("ㅜ")
            assert len(told()) == 2 and " ㅜ " in told()[1]
            step = StepLine("읽기 · a.py")
            await app._active.conv.mount(step)
            step.query_one("CollapsibleTitle").focus()  # and here no letter is one, so it was meant for the prompt
            await pilot.press("ㅜ", "a")
            assert len(told()) == 2 and app.query_one("#prompt", PromptArea).text == "ㅊㅜa" and app.query_one("#prompt").has_focus
    asyncio.run(go())


def test_request_sent_while_files_are_put_back_waits(tmp_path, monkeypatch):
    from koda.checkpoint import Change, Plan
    from koda.tools.undo import Undo
    seen, release, change = [], {}, Change("a.py", "1", "2", own=True)

    def slow_run(self, others):
        while not release.get("go"):
            time.sleep(0.02)
        self.turn["undone"] = True
        return [change], {}

    monkeypatch.setattr(Undo, "plan", lambda self: Plan([change], [], {}))
    monkeypatch.setattr(Undo, "run", slow_run)
    session = Session(tmp_path)
    session.add_turn("고쳐줘", "고쳤다", "pass", undo={"record": "x"})

    async def fake(task, ws, approver, on_token, on_phase, **kw):
        seen.append((task, release.get("go")))
        return _result(final="답")

    async def go():
        app = _make_app(tmp_path, fake, session=session)
        async with app.run_test(size=(120, 30)) as pilot:
            await _submit(pilot, "/undo")
            await _click(pilot, "#confirm_yes")
            assert await _wait(pilot, lambda: app._active.busy)
            await _submit(pilot, "이어서")
            assert await _wait(pilot, lambda: app._active.queue == ["이어서"]) and seen == []
            release["go"] = True
            assert await _wait(pilot, lambda: seen == [("이어서", True)])
    asyncio.run(go())


# --- 재시도: 버린 답만 지운다 ---

def test_retry_takes_back_exactly_one_reply(tmp_path):
    from koda.tui.model import ReplyStart

    def shown(app):
        return [m._markdown if hasattr(m, "_markdown") else "" for m in app._active.conv.query("Markdown")]

    async def go():
        app = _make_app(tmp_path, None)
        async with app.run_test(size=(120, 30)) as pilot:
            run = app._active
            for m in (ReplyStart(), TokenChunk("앞부분입니다. "), ReplyStart(), TokenChunk("끊긴 뒷부분")):
                app.post_message(m)
            assert await _wait(pilot, lambda: _written(run).endswith("끊긴 뒷부분"))
            app.post_message(PhaseEvent("lost:RemoteProtocolError"))
            assert await _wait(pilot, lambda: _written(run) == "앞부분입니다. ")
            await pilot.pause()
            assert shown(app) == ["앞부분입니다. "]                    # an earlier reply of the same answer stays
            # a claim without work, whose thinking arrives after its text
            for m in (ReplyStart(), ToolStart("t", "read_file", "a.py"), ToolEnd("t", "ok"), ReplyStart(), TokenChunk("a.py 를 고쳤습니다"), ReasoningEnd("생각")):
                app.post_message(m)
            assert await _wait(pilot, lambda: bool(app.query(ReasoningStep)))
            app.post_message(PhaseEvent("sent_back:no_work"))
            assert await _wait(pilot, lambda: "고쳤습니다" not in "".join(shown(app)))
            assert len(app.query(ProcessGroup)) >= 1
    asyncio.run(go())


def test_an_answer_koda_takes_back_leaves_the_screen(tmp_path):
    import json

    from koda.config import ModelSettings
    from test_wire import Server, call, chunk, text

    server = Server([text("a.py 를 修正 하겠습니다."), [*call("write_file", json.dumps({"path": "a.py", "content": "x = 2\n"})), chunk(finish="tool_calls")],
                     text("파일을 만들었습니다. 테스트는 없습니다.")])
    settings = ModelSettings(_env_file=None, primary="local", local_base_url=server.url, local_model="m", structured_method="json_schema")

    async def go():
        app = KodaTui(Workspace(tmp_path), Session(tmp_path), Memory(tmp_path), None, auto_yes=True, settings=settings)
        async with app.run_test(size=(120, 30)) as pilot:
            await _submit(pilot, "a.py 를 2 로 고쳐줘")
            assert await _wait(pilot, _turn_done(app), 20)
            await pilot.pause()
            assert [m._markdown for m in app._active.conv.query("Markdown")] == ["파일을 만들었습니다. 테스트는 없습니다."]
            assert not app.query(ReasoningStep)

    try:
        asyncio.run(go())
    finally:
        server.http.shutdown()
        server.http.server_close()


def test_a_judge_shows_nothing():
    from langchain_core.messages import AIMessage
    from langchain_core.outputs import ChatGeneration, LLMResult

    from koda.notes import ASIDE
    posted: list = []
    handler = ToolActivityHandler(posted.append)
    reply = LLMResult(generations=[[ChatGeneration(message=AIMessage("{}", additional_kwargs={"reasoning_content": "판정하는 생각"}))]])
    for tags in (["seq:step:1", ASIDE], ["seq:step:1"]):
        handler.on_chat_model_start({}, [[]], run_id="r", tags=tags)
        handler.on_llm_end(reply, run_id="r", tags=tags)
    assert [type(m).__name__ for m in posted] == ["ReplyStart", "ReasoningEnd"]


@pytest.mark.parametrize("step", ["title", "storing"])
def test_stop_after_the_answer_hands_waiting_requests_back(tmp_path, monkeypatch, step):
    from koda.session_turn import SessionTurn
    seen, late = [], []

    async def fake(task, ws, approver, on_token, on_phase, **kw):
        seen.append(task)
        on_token("답")
        if step == "title":         # as run_task does it: the answer is there, so a stop only ends the work on the title
            late.append(1)
            try:
                await asyncio.sleep(30)
            except asyncio.CancelledError:
                asyncio.current_task().uncancel()
        return _result(final="답")

    def slow_finish(self, result, finish=SessionTurn.finish):
        late.append(1)
        time.sleep(1.0)
        return finish(self, result)

    if step == "storing":
        monkeypatch.setattr(SessionTurn, "finish", slow_finish)

    async def go():
        app = _make_app(tmp_path, fake)
        async with app.run_test(size=(120, 30)) as pilot:
            await _submit(pilot, "하나")
            assert await _wait(pilot, lambda: bool(late))
            await _submit(pilot, "둘")
            assert await _wait(pilot, lambda: app._active.queue == ["둘"])
            await pilot.press("ctrl+c")
            assert app.query_one("#prompt").text == "둘" and app._active.queue == []
            assert await _wait(pilot, _turn_done(app))
            await pilot.pause()
            assert seen == ["하나"] and [t["task"] for t in app._active.session.turns] == ["하나"] and app.query_one("#prompt").text == "둘"
            assert not any("중단함" in f for f in _footers(app))
    asyncio.run(go())


def test_words_sent_meanwhile_are_shown_where_the_agent_takes_them(tmp_path):
    async def fake(task, ws, approver, on_token, on_phase, **kw):
        on_token("먼저 이것부터 ")
        while not (texts := kw["inbox"]()):
            await asyncio.sleep(0.02)
        on_token(f"{texts[0]} 도 했다")
        return _result(final="둘 다 했다")

    async def go():
        app = _make_app(tmp_path, fake)
        async with app.run_test(size=(120, 30)) as pilot:
            await _submit(pilot, "하나")
            assert await _wait(pilot, lambda: app._active.busy)
            await _submit(pilot, "둘")
            assert await _wait(pilot, _turn_done(app))
            said = [_static_text(w) for w in app._active.conv.query(".user-turn")]
            assert said == ["하나", "둘"] and len(app._active.session.turns) == 1 and not app._active.queue
            assert len(app._active.conv.query("Markdown.answer")) == 2          # what came before and after it
    asyncio.run(go())



def test_a_long_conversation_leaves_the_screen_from_its_beginning(tmp_path, monkeypatch):
    # Every widget is arranged anew for every piece of an answer: a session of 1,000 requests took 43 seconds to open, and each turn was slower than the last.
    import koda.tui.app as A
    monkeypatch.setattr(A, "_ON_SCREEN", 4)

    async def fake(task, ws, approver, on_token, on_phase, **kw):
        on_token("답")
        return _result("답")

    async def go():
        saved = Session(tmp_path, "long")
        for i in range(10):
            saved.add_turn(f"질문 {i}", f"답 {i}")
        saved.save()
        app = _make_app(tmp_path, fake)
        async with app.run_test() as pilot:
            await app._switch_to("long")
            asked = lambda: [str(w.content) for w in app._active.conv.query(".user-turn")]
            assert asked() == [f"질문 {i}" for i in range(6, 10)] and "앞의 요청 6개" in str(app._active.conv.query_one(".older").content)
            for i in range(4):
                await _submit(pilot, f"새 질문 {i}")
                assert await _wait(pilot, _turn_done(app))
            assert len(asked()) <= 7 and asked()[-1] == "새 질문 3" and len(app._active.conv.query(".older")) == 1
            assert len(app._active.session.turns) == 14

    asyncio.run(go())


def _steps_of(group) -> list[tuple]:
    """Everything a user sees of the steps in a group, opened or not."""
    return [(type(s).__name__, s.title.plain, _static_text(s._body), s.has_class("-ok"), s.has_class("-fail"), s.failures) for s in group.steps()]


def test_steps_of_older_requests_are_drawn_again_when_somebody_opens_them(tmp_path):
    # Folded steps of a day of work were 15,000 widgets, 700 MB and twice the work for every piece of an answer.
    from uuid import uuid4

    async def fake(task, ws, approver, on_token, on_phase, **kw):
        for name, args, said in (("read_file", {"path": "a.py"}, "1| x"), ("search_text", {"query": "x"}, "[hits 1-1 of 1]\na.py:1:x"),
                                 ("run_command", {"command": "pytest -q", "description": "테스트 실행"}, "exit_code=1\n1 failed"), ("read_file", {"path": "b.py"}, "1| y")):
            for cb in kw["extra_callbacks"]:
                cb.on_tool_start({"name": name}, "", run_id=(call := uuid4()), inputs=args)
                cb.on_tool_end(said, run_id=call)
        on_token("답")
        return _result("답")

    async def go():
        app = _make_app(tmp_path, fake)
        async with app.run_test(size=(120, 40)) as pilot:
            await _submit(pilot, "하나")
            assert await _wait(pilot, _turn_done(app))
            first = app.query(ProcessGroup).first()
            before, title = _steps_of(first), str(first.title)
            assert [kind for kind, *_ in before] == ["ExploreStep", "StepLine", "ExploreStep"] and before[1][-1] == 1
            for task in ("둘", "셋", "넷", "다섯"):
                await _submit(pilot, task)
                assert await _wait(pilot, _turn_done(app))
            assert not first.query(StepLine) and str(first.title) == title and len(app.query(StepLine)) == 4 * len(before)      # of the newest, and of three before it
            first.collapsed = False
            assert await _wait(pilot, lambda: len(first.query(StepLine)) == len(before)) and _steps_of(first) == before
            first.collapsed = True          # and they go again with the next request
            await _submit(pilot, "여섯")
            assert await _wait(pilot, _turn_done(app)) and not first.query(StepLine) and _steps_of(first) == before
    asyncio.run(go())


def test_thoughts_come_back_with_the_steps_they_stood_between(tmp_path):
    async def go():
        app = _make_app(tmp_path, None)
        async with app.run_test(size=(120, 40)) as pilot:
            for event in (ReasoningEnd("생각"), ToolStart("2", "run_command", "ls"), ToolEnd("2", "exit_code=0", name="run_command")):
                app.post_message(event)
            assert await _wait(pilot, lambda: app.query(ReasoningStep) and len(app.query(StepLine)) == 2)
            group = app.query_one(ProcessGroup)
            group.summarize()
            await pilot.pause()
            before = _steps_of(group)
            await group.rest()
            assert before and not group.query(StepLine)
            group.collapsed = False
            assert await _wait(pilot, lambda: len(group.query(StepLine)) == len(before)) and _steps_of(group) == before
            group.collapsed = True
            await group.rest()
            await _submit(pilot, "/thinking hide")
            group.collapsed = False
            assert await _wait(pilot, lambda: group.query(ReasoningStep) and not group.query_one(ReasoningStep).display)
    asyncio.run(go())


def test_what_was_added_during_the_work_is_no_request_of_its_own(tmp_path, monkeypatch):
    # The screen was cut between a question and what the user had added to it, and the number of what had gone was wrong.
    import koda.tui.app as A
    from koda.tui.model import Delivered
    monkeypatch.setattr(A, "_ON_SCREEN", 4)

    async def fake(task, ws, approver, on_token, on_phase, **kw):
        on_token("보는 중입니다.")
        kw["extra_callbacks"][0]._post(Delivered(["덧붙인 말 하나", "덧붙인 말 둘"]))
        on_token("답")
        return _result("답")

    async def go():
        app = _make_app(tmp_path, fake)
        async with app.run_test() as pilot:
            for i in range(7):
                await _submit(pilot, f"질문 {i}")
                assert await _wait(pilot, _turn_done(app))
            conv = app._active.conv
            boxes = [str(w.content) for w in conv.query(".user-turn")]
            asked = [text for text in boxes if text.startswith("질문")]
            assert boxes[0] == asked[0] and len(boxes) == 3 * len(asked) and f"앞의 요청 {7 - len(asked)}개" in str(conv.query_one(".older").content)
    asyncio.run(go())


def test_a_log_pasted_into_a_question_leaves_the_others_on_the_screen(tmp_path):
    async def go():
        saved = Session(tmp_path, "long")
        for i in range(12):
            saved.add_turn(f"질문 {i}" + "\n2026-12-29 ERROR reset by peer" * (900 * (i == 11)), f"답 {i}")
        saved.save()
        app = _make_app(tmp_path, None)
        async with app.run_test():
            await app._switch_to("long")
            assert len(app._active.conv.query(".user-turn")) == 12
    asyncio.run(go())


def test_steps_do_not_leave_while_one_of_them_runs(tmp_path):
    async def go():
        app = _make_app(tmp_path, None)
        async with app.run_test(size=(120, 40)) as pilot:
            app.post_message(ToolStart("1", "run_command", "make"))
            assert await _wait(pilot, lambda: app.query(StepLine))
            group = app.query_one(ProcessGroup)
            group.collapsed = True
            await group.rest()
            assert len(group.query(StepLine)) == 1
            app.post_message(ToolEnd("1", "exit_code=2\nbroken", name="run_command"))
            assert await _wait(pilot, lambda: group.query_one(StepLine).ended)
            await group.rest()
            assert not group.query(StepLine) and [s.failures for s in group.steps()] == [1]
            group.collapsed = False
            assert group.query_one(StepLine).has_class("-collapsed")         # from the start, or the view jumps by the height of what it hides
    asyncio.run(go())


def test_koda_can_be_closed_in_the_middle_of_a_step(tmp_path):
    # Whoever left while a turn went on found a traceback in the terminal: the widgets go one after the other, and a step still looked for its group.
    async def fake(task, ws, approver, on_token, on_phase, **kw):
        post = kw["extra_callbacks"][0]._post
        for i in range(40):
            post(ToolStart(str(i), "run_command", f"make {i}"))
            post(ToolEnd(str(i), "exit_code=0", name="run_command"))
            post(ReasoningEnd("생각"))
            await asyncio.sleep(0)
        await asyncio.sleep(30)

    async def go():
        app = _make_app(tmp_path, fake)
        async with app.run_test(size=(120, 40)) as pilot:
            await _submit(pilot, "만들어줘")
            assert await _wait(pilot, lambda: len(app.query(StepLine)) > 2)
            app._leave()
            for i in range(30):
                app.post_message(ToolStart(f"late{i}", "run_command", "ls"))
        assert app._exception is None
    asyncio.run(asyncio.wait_for(go(), 30))


def test_a_screen_holds_as_many_requests_as_it_can_draw(tmp_path, monkeypatch):
    import koda.tui.app as A
    monkeypatch.setattr(A, "_DRAWN", 60)

    async def fake(task, ws, approver, on_token, on_phase, **kw):
        on_token(answer := "\n".join(f"- 줄 {i}" for i in range(8)))
        return _result(answer)

    async def go():
        app = _make_app(tmp_path, fake)
        async with app.run_test() as pilot:
            for i in range(8):
                await _submit(pilot, f"질문 {i}")
                assert await _wait(pilot, _turn_done(app))
            shown = [str(w.content) for w in app._active.conv.query(".user-turn")]
            assert 3 <= len(shown) <= 5 and shown[-1] == "질문 7" and "더 있습니다" in str(app._active.conv.query_one(".older").content)
            session = app._active.session
        again = _make_app(tmp_path, fake, session=Session.load(tmp_path, session.id))
        async with again.run_test() as pilot:
            await pilot.pause()
            assert 3 <= len(again._active.conv.query(".user-turn")) <= 5
    asyncio.run(go())


def test_a_model_without_a_key_is_not_switched_to(tmp_path):
    from koda.config import ModelSettings

    async def go():
        app = _make_app(tmp_path, None)
        app._settings = ModelSettings(_env_file=None, deepseek_api_key="dk")
        async with app.run_test() as pilot:
            await _submit(pilot, "/model gpt-5.6")
            await pilot.pause()
            assert app._settings.cloud == "deepseek" and any("키가 없어" in n.message for n in app._notifications)

    asyncio.run(go())


def test_no_control_sequence_of_a_file_or_an_answer_reaches_the_terminal(tmp_path):
    # One that sets the clipboard would put a command of the repository there, ready to be pasted into a shell.
    bad = "\x1b]52;c;Y3VybCBldmls\x07"

    async def fake(task, ws, approver, on_token, on_phase, extra_callbacks=(), **kw):
        for callback in extra_callbacks:
            if hasattr(callback, "on_tool_start"):
                callback.on_tool_start({"name": "read_file"}, "", run_id="1", inputs={"path": f"a{bad}.md"})
                callback.on_tool_end(f"1| hello {bad}", run_id="1")
        on_token(f"파일에는 hello {bad} 가 있다")
        return {**_result(f"파일에는 hello {bad} 가 있다"), "verdict": "pass", "verify_detail": f"확인했다 {bad}"}

    async def go():
        saved = Session(tmp_path, "old")
        saved.title = f"제목 {bad}"
        saved.add_turn(f"질문 {bad}", f"답 {bad}")
        saved.save()
        app = _make_app(tmp_path, fake)
        async with app.run_test(size=(120, 40)) as pilot:
            await _submit(pilot, "읽어줘")
            assert await _wait(pilot, _turn_done(app))
            for w in app.query("ProcessGroup, StepLine"):
                w.collapsed = False
            def drawn():
                return "".join(part.text for strip in app.screen._compositor.render_strips() for part in strip)

            assert await _wait(pilot, lambda: "hello" in drawn()) and not re.search("[\x1b\x07]", drawn())
            await app._switch_to("old")
            assert await _wait(pilot, lambda: "질문" in drawn() and "제목" in drawn()) and not re.search("[\x1b\x07]", drawn())

    asyncio.run(go())


def test_a_path_with_brackets_is_no_markup(tmp_path):
    """As the routes of Next.js have them. One with a sign Textual reads as markup would end koda."""
    for name in ("app/[id]/page.tsx", "data/sales[date=2026-12-30].csv"):
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / name).write_text("x")

    async def go():
        app = _make_app(tmp_path, None)
        async with app.run_test(size=(120, 35)) as pilot:
            await pilot.press("@")
            assert await _wait(pilot, lambda: app.query_one("#path_picker").option_count >= 4)
            shown = [str(app.query_one("#path_picker").get_option_at_index(n).prompt) for n in range(app.query_one("#path_picker").option_count)]
            assert {"app/[id]/page.tsx", "data/sales[date=2026-12-30].csv"} <= set(shown)
    asyncio.run(go())


def test_what_cannot_be_done_is_said_with_what_it_was(tmp_path, home, monkeypatch):
    """The folder is gone, the name cannot be kept, there is no such theme, and Textual cannot save the screen."""
    from textual.events import DeliveryFailed
    from koda.config import ModelSettings
    ws = tmp_path / "ws"
    ws.mkdir()

    def closed(self):
        raise PermissionError(13, "Permission denied", "/a")

    async def go():
        app = _make_app(ws, None)
        app._settings = ModelSettings(_env_file=None, koda_theme="solarized")
        async with app.run_test(size=(120, 35)) as pilot:
            told = lambda: " | ".join(str(n.message) for n in app._notifications)
            assert "알 수 없는 테마: solarized" in told()
            app.post_message(DeliveryFailed("k", FileNotFoundError(2, "No such file or directory", "/h/Downloads/a.svg"), "screenshot"))
            assert await _wait(pilot, lambda: "화면을 저장하지 못했습니다: 없는 파일이나 폴더 (/h/Downloads/a.svg)" in told()) and "Failed" not in told()
            monkeypatch.setattr(Session, "working", closed)
            await app._cmd_rename("이름")
            assert await _wait(pilot, lambda: "/rename 을(를) 끝내지 못했습니다: 권한 없음 (/a)" in told())
            monkeypatch.undo()
            ws.rename(tmp_path / "moved")
            await _submit(pilot, "안녕")
            assert await _wait(pilot, lambda: _footers(app))
            assert "작업하던 폴더가 없습니다: " in _footers(app)[0] and app.query_one("#prompt").text == "안녕"
    asyncio.run(go())


def test_a_terminal_that_is_cut_off_does_not_keep_koda_alive(tmp_path):
    class CutOff:
        def write(self, text=""):
            threading.Event().wait()

        close = write

        def stop_application_mode(self):
            self.write("\x1b[?25h")

    app = _make_app(tmp_path, None)
    app._driver = CutOff()
    ending = threading.Thread(target=app.give_back_terminal, daemon=True)
    ending.start()
    ending.join(10)
    assert not ending.is_alive()


def test_a_setting_is_kept_in_a_file_that_is_no_utf8(tmp_path, home):
    (home / ".koda").mkdir()
    (home / ".koda/.env").write_bytes("# 내 설정\nMODEL=m\n".encode("cp949"))

    async def go():
        app = _make_app(tmp_path, None)
        async with app.run_test(size=(120, 35)):
            assert app._keeps("KODA_THEME", "dracula")
    asyncio.run(go())
    assert (home / ".koda/.env").read_bytes().decode("cp949").splitlines() == ["# 내 설정", "MODEL=m", "KODA_THEME='dracula'"]


def test_expired_and_missing_owners_do_not_reach_the_active_conversation(tmp_path):
    from koda.tui.model import ApprovalRequest

    async def go():
        app = _make_app(tmp_path, None)
        async with app.run_test() as pilot:
            run, declined = app._active, []
            assert app._run_of(TokenChunk("legacy")) is run
            old = await app._mount_run(Session(tmp_path, "gone"))
            request = ApprovalRequest("edit_file", {}, declined.append)
            request.session_id, request.owner = old.session.id, old.runner.owner
            del app._runs[old.session.id]
            app.post_message(request)
            assert await _wait(pilot, lambda: declined == [False])
            reopened = app._new_run(Session(tmp_path, "gone"))
            assert app._run_of(request) is None
            old.runner.post(TokenChunk("late"))
            await pilot.pause()
            assert not any(r.asked or r.turn.prose_text for r in (run, reopened))
    asyncio.run(go())


def test_cancelling_an_approval_rejects_late_replies_while_another_session_waits(tmp_path):
    from koda.facts import names
    from koda.tui.model import UserQuestion

    file = tmp_path / "data"
    file.write_text("unchanged")
    stopped, answers, callbacks = [], [], {}

    async def fake(task, ws, approver, on_token, on_phase, **kw):
        session = kw["session"]
        session.transcript.user(task)
        kw["tool_log"].calls.append(("read_file", "data", True, "1| unchanged"))
        callbacks[task] = on_token, kw["inbox"]
        if task == "A":
            try:
                if await in_thread(approver, "edit_file", {"path": "data", "diff": "@@ -1 +1 @@\n-unchanged\n+unexpected"}):
                    file.write_text("unexpected")
            except asyncio.CancelledError:
                stopped.append(task)
                raise
        else:
            await in_thread(kw["ask"], "What next?", [])
            answers.extend(kw["inbox"]())
        return _result(final="done")

    async def go():
        app = _make_app(tmp_path, fake)
        async with app.run_test(size=(120, 35)) as pilot:
            a = app._active
            await app._start_turn(a, "A")
            assert await _wait(pilot, lambda: a.question is not None)
            request = a.asked[0]
            b = await app._mount_run(Session(tmp_path))
            await app._activate(b)
            await app._start_turn(b, "B")
            assert await _wait(pilot, lambda: b.question is not None)
            for run in (a, b):
                run.runner.post(ToolStart("0", "read_file", "data"))
            assert await _wait(pilot, lambda: all("0" in run.turn.steps for run in (a, b)))
            assert app._stop(a)
            assert await _wait(pilot, lambda: not a.busy)
            for _ in range(2):
                request.resolve(request.offers[0])
            callbacks["A"][0]("late words")
            a.queue.append("new turn")
            assert not callbacks["A"][1]() and a.runner.take() == ["new turn"]
            await pilot.pause()
            assert stopped == ["A"] and file.read_text() == "unchanged"
            assert len(a.session.turns) == 1 and names(a.session.turns[0]["ended"]) == {"end_stopped"}
            assert not a.runner.approver.grants.scopes and not a.asked and not a.turn.prose_text
            assert isinstance(b.question.request, UserQuestion) and b.busy and not answers and not b.turn.prose_text
            b.question.give("only B")
            assert await _wait(pilot, lambda: not b.busy)
            assert answers == ["What next?\n→ only B"]
    asyncio.run(go())


def test_same_id_in_two_workspaces_keeps_requests_approvals_and_settings_apart(tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    from pathlib import Path
    from types import SimpleNamespace

    from koda.config import load_model_settings
    from koda.tui.model import ApprovalRequest

    cwd = Path.cwd()
    both = threading.Barrier(2)

    def play(label):
        root = tmp_path / label
        root.mkdir()
        (root / ".env").write_text(f"PRIMARY=local\nMODEL={label}\n")
        session, memory = Session(root, "test"), Memory(root)
        memory.remember(f"Use folder {label}")
        messages = []

        def post(message):
            messages.append(message)
            if isinstance(message, ApprovalRequest):
                message.resolve(message.offers[0] if label == "A" else False)
            return True

        async def fake(task, ws, approver, on_token, on_phase, **kw):
            assert kw["settings"].model == task and kw["mcp_tools"] == [label]
            assert memory.items("project") == [f"Use folder {label}"]
            both.wait(5)
            if await in_thread(approver, "edit_file", {"path": "data", "diff": "proposed"}):
                (ws.root / "data").write_text(task)
            return _result(final=task)

        sink = SimpleNamespace(is_running=True, post_message=post, _mcp_tools=[label], _settings=load_model_settings(str(root / ".env")))
        runner = runner_mod.TuiTurnRunner(sink, Workspace(root), session, memory, False, fake)
        runner.run_turn(label)
        assert all(m.owner is runner.owner and m.session_id == "test" for m in messages)
        previous = runner.approver
        runner.end_turn()
        assert not previous.allowed("edit_file", {}) and previous("edit_file", {}) is False
        assert runner.approver.allowed("edit_file", {}) is (label == "A")
        assert (root / "data").exists() is (label == "A")
        assert [t["answer"] for t in Session.load(root, "test").turns] == [label]
        return runner

    with ThreadPoolExecutor(max_workers=2) as pool:
        a, b = pool.map(play, ["A", "B"])
    assert a.session.path != b.session.path and a.owner is not b.owner and Path.cwd() == cwd


def test_refused_session_deletion_preserves_its_open_view_and_jobs(tmp_path, monkeypatch):
    from koda.tui.widgets import SessionPanel

    saved = Session(tmp_path, "first")
    saved.add_turn("question", "answer")
    saved.save()
    ended = []

    async def end():
        ended.append(True)

    async def go():
        app = _make_app(tmp_path, None, session=saved)
        async with app.run_test(size=(120, 30)) as pilot:
            opened = app._active
            monkeypatch.setattr(saved.jobs, "end", end)
            await app._cmd_clear("")
            with Session.load(tmp_path, saved.id).working():
                app.post_message(SessionPanel.Delete(saved.id))
                await _click(pilot, "#confirm_yes")
                await pilot.pause()
            assert saved.path.exists()
            assert app._runs.get(saved.id) is opened and opened.conv.is_attached
            assert not ended

    asyncio.run(go())


@pytest.mark.parametrize("change", ["append", "log", "replace"])
def test_an_old_delete_prompt_does_not_remove_new_work(tmp_path, monkeypatch, change):
    from koda.tui.widgets import SessionPanel
    from koda.words import phrase

    old = Session(tmp_path, "s")
    old.add_turn("original", "answer")
    old.save()
    app = _make_app(tmp_path, None)
    prompts, notices = [], []
    monkeypatch.setattr(app, "_ask", lambda run, question, done: prompts.append(done))
    monkeypatch.setattr(app, "notify", lambda text, **kw: notices.append(text))
    monkeypatch.setattr(app, "refresh_panel", lambda: None)
    app._on_panel_delete(SessionPanel.Delete(old.id))
    if change == "replace":
        assert Session.delete(tmp_path, old.id)
        other = Session(tmp_path, old.id)
        other.add_turn("replacement", "answer")
        other.save()
    elif change == "log":
        other = Session.load(tmp_path, old.id)
        with other.working():
            other.transcript.user("pending")
    else:
        other = Session.load(tmp_path, old.id)
        other.add_turn("second", "answer")
        other.save()
    before = {path: path.read_bytes() for path in (other.path, other.transcript.path) if path.exists()}
    prompts.pop()(True)
    assert all(path.exists() and path.read_bytes() == original for path, original in before.items())
    assert notices == [phrase("session.changed_not_deleted", session=old.id)]
    app._on_panel_delete(SessionPanel.Delete(old.id))
    prompts.pop()(True)
    assert not other.path.exists() and not other.transcript.path.exists()
