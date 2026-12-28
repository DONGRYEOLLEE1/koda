from __future__ import annotations

import io
import re

import pytest

from koda.cli import MarkdownStreamRenderer, PlainRenderer, TerminalAsk


class _FakeLive:
    def __init__(self):
        self.started = 0
        self.stopped = 0
        self.updates = []

    def start(self):
        self.started += 1

    def stop(self):
        self.stopped += 1

    def update(self, renderable):
        self.updates.append(renderable)

    def refresh(self):
        pass


class _FakeConsole:
    def __init__(self):
        self.prints = []

    def print(self, *args, **kwargs):
        self.prints.append(args)


def _rich_renderer():
    r = MarkdownStreamRenderer()
    r._console, r.regions = _FakeConsole(), []

    def region(**kw):
        r.regions.append(_FakeLive())
        return r.regions[-1]

    r._Live = region
    return r


class _Window:
    """A terminal of a few rows, with enough of its language for what Rich writes. What scrolls out of it stays above for good."""

    def __init__(self, width=100, height=30):
        from rich.console import Console
        self.rows, self.above, self._at, self._read = [""] * height, [], 0, 0
        self.renderer = MarkdownStreamRenderer()
        self.renderer._console = Console(file=io.StringIO(), force_terminal=True, width=width, height=height, color_system=None)

    def look(self) -> str:
        written = self.renderer._console.file.getvalue()
        for part in re.findall(r"\x1b\[[?0-9;]*[A-Za-z]|\r|\n|[^\x1b\r\n]+", written[self._read:]):
            if part == "\n" and self._at == len(self.rows) - 1:
                self.above.append(self.rows.pop(0))
                self.rows.append("")
            elif part == "\n":
                self._at += 1
            elif part == "\x1b[2K":
                self.rows[self._at] = ""
            elif part.startswith("\x1b[") and part.endswith("A"):
                self._at = max(0, self._at - int(part[2:-1] or 1))
            elif part[0] not in "\x1b\r":
                self.rows[self._at] += part
        self._read = len(written)
        return "\n".join(self.rows)


def _md_prints(r):
    """console 출력 중 본문(Markdown 렌더링)만 — phase 라벨(str) 출력과 구분."""
    return [p for p in r._console.prints if type(p[0]).__name__ == "Markdown"]


# --- 본문 단일 출력 불변식 ---

def test_plain_output_has_each_reply_once_and_whole(capsys):
    with PlainRenderer() as r:
        r.on_token("hello ")
        r.on_phase("heartbeat:30s")
        r.on_token("world")
        assert capsys.readouterr().out == ""        # koda may still take it back or put a word right
        r.finalize("hello world")
        r.finalize("hello world")
    assert capsys.readouterr().out == "hello world\n"


def test_rich_mode_finalize_prints_rendered_body_exactly_once():
    r = _rich_renderer()
    with r:
        r.on_phase("edit")  # phase 라벨 출력은 본문 카운트와 무관해야 한다
        for chunk in ("# 제목\n\n", "본문 ", "텍스트"):
            r.on_token(chunk)
        r.on_phase("tool:write_file")
        r.finalize("# 제목\n\n본문 텍스트")
    # context 종료(__exit__) 후에도 본문 출력은 정확히 1회 — 3중 출력 회귀 방지
    body = _md_prints(r)
    assert len(body) == 1
    assert body[0][0].markup == "# 제목\n\n본문 텍스트"
    assert [live.stopped for live in r.regions] == [1]


def test_text_of_a_turn_that_breaks_off_stays_on_the_screen():
    r = _rich_renderer()
    with pytest.raises(RuntimeError), r:
        r.on_token("이미 읽고 있던 설명\n\n")
        r.on_token("그 다음")
        raise RuntimeError("connection lost")
    assert [p[0].markup for p in _md_prints(r)] == ["이미 읽고 있던 설명\n\n그 다음"] and r.regions[0].stopped == 1


def test_question_gets_a_screen_of_its_own():
    r = _rich_renderer()
    with r:
        r.on_token("설치가 필요한 이유\n\n")
        r.finalize()                    # what TerminalAsk does before it asks
        assert r.regions[0].stopped == 1 and len(r.regions) == 1
        r.on_token("설치했다\n\n")
        assert len(r.regions) == 2      # the old region would be drawn over the question
        r.finalize("설치했다")
    assert [p[0].markup for p in _md_prints(r)] == ["설치가 필요한 이유\n\n", "설치했다"]


def test_answer_longer_than_the_window_is_seen_while_it_is_written_and_stays_once():
    window = _Window(height=24)
    with window.renderer as r:
        for i in range(40):
            r.on_token(f"{i}번째 문단입니다.\n\n")
            assert f"{i}번째" in window.look()
        r.finalize()
    window.look()
    left = "\n".join([*window.above, *window.rows])
    assert [left.count(f"\n{i}번째") + left.startswith(f"{i}번째") for i in range(40)] == [1] * 40


def test_the_window_shows_what_happens_now_however_long_the_turn_is():
    window = _Window()
    with window.renderer as r:
        for i in range(40):
            r.on_reply()
            r.on_token(f"단계 {i}: `src/mod_{i}.py` 를 엽니다.")
            r.on_phase("tool:read_file")
            r.on_phase(f"think:{i + 100}")
            seen = window.look()
            assert f"단계 {i}:" in seen and f"~{i + 100} tok" in seen
        r.on_reply()
        r.on_token("## 결과\n\n끝")
        r.finalize("## 결과\n\n끝났습니다.")
    seen = window.look()
    assert "끝났습니다." in seen and "tok" not in seen and "단계 39" not in seen          # the region is gone, the answer is there
    assert sum("도구 실행: read_file" in row for row in [*window.above, *window.rows]) == 40


@pytest.mark.parametrize("sent, kept", [("retry:RemoteProtocolError", "앞의 답"), ("tool:read_file", "앞의 답\n\n절반만 온")])
def test_a_retry_takes_back_one_reply_and_not_the_turn(sent, kept):
    r = _rich_renderer()
    with r:
        r.on_reply()
        r.on_token("앞의 답")
        r.on_phase("tool:read_file")
        r.on_reply()
        r.on_token("절반만 온")
        r.on_phase(sent)
        assert r._buffer == kept
        r.finalize()


# --- 재시도 버퍼 리셋(on_phase) ---

def test_retry_phase_resets_buffer():
    r = _rich_renderer()
    with r:
        r.on_token("1차 시도 부분 출력")
        r.on_phase("retry:no_content")
        r.on_token("2차 최종 답변")
        r.finalize(None)  # answer 미제공 → 버퍼가 정본
    assert _md_prints(r)[0][0].markup == "2차 최종 답변"  # 1차 부분 출력이 남지 않음


def test_replies_stay_apart_in_plain_output(capsys):
    with PlainRenderer() as r:
        for text in ("먼저 a.py 를 읽겠습니다.", "이제 고칩니다.\n"):
            r.on_reply()
            r.on_token(text)
            r.on_phase("tool:read_file")
        r.on_reply()
        r.on_phase("retry:APIConnectionError")      # nothing of this reply is on the screen yet, so nothing is taken back
        r.on_reply()
        r.on_token("## 결과\n\n값은 1")
        r.on_reply()                                # it was cut by the output limit and goes on in the middle of the number
        r.on_token("0 입니다")
        r.finalize("## 결과\n\n값은 10 입니다")
    assert capsys.readouterr().out == "먼저 a.py 를 읽겠습니다.\n\n이제 고칩니다.\n\n## 결과\n\n값은 10 입니다\n"


def test_answer_koda_falls_back_on_is_written_again_in_plain_output(capsys):
    with PlainRenderer() as r:
        r.on_reply()
        r.on_token("테스트를 돌리고 있습니다.")
        r.on_phase("retry:job")                     # and then the server is gone, so there is no other answer
        r.finalize("테스트를 돌리고 있습니다.")
    assert capsys.readouterr().out == "테스트를 돌리고 있습니다.\n"


def test_plain_output_has_the_corrected_words(capsys):
    with PlainRenderer() as r:
        r.on_token("먼저 읽습니다.")
        r.on_phase("tool:read_file")
        assert capsys.readouterr() == ("", "")          # the connection may still break in the middle of the call
        r.on_call()
        assert capsys.readouterr() == ("먼저 읽습니다.\n\n", "  · 도구 실행: read_file\n")
        r.on_token("원인을找到了")
        r.finalize("원인을 찾았다", "원인을找到了")
    assert capsys.readouterr().out == "원인을 찾았다\n"


def _played(capsys, *events, answer=None, written=None) -> str:
    """What a pipe gets. An event is a phase, or a reply as the list of its pieces and phases."""
    with PlainRenderer() as r:
        for event in events:
            if isinstance(event, str):
                r.on_phase(event)
                continue
            r.on_reply()
            for text in event:
                r.on_phase(text) if text.startswith("tool:") else r.on_token(text)
            if any(text.startswith("tool:") for text in event) and event[-1] != "tool:write_file":
                r.on_call()
        r.finalize(answer, written)
    return capsys.readouterr().out


@pytest.mark.parametrize("events, answer, out", [
    # the connection broke while the call was written, and the next try says the same sentence
    ([["이제 파일을 씁니다.", "tool:write_file"], "retry:ReadError", ["이제 파일을 씁니다.", "tool:edit_file"], ["짧은 답"]], "짧은 답", "이제 파일을 씁니다.\n\n짧은 답\n"),
    # a call that never ran, because it was cut
    ([["이제 파일을 씁니다.", "tool:write_file"], ["나눠서 씁니다.", "tool:edit_file"], ["짧은 답"]], "짧은 답", "이제 파일을 씁니다.\n\n나눠서 씁니다.\n\n짧은 답\n"),
    # an answer in two pieces, and an objection to all of it
    ([["테스트가 모두 통"], ["과했습니다."], "retry:도구 미사용", ["돌려 보겠습니다.", "tool:run_command"], ["하나가 실패합니다."]], "하나가 실패합니다.", "돌려 보겠습니다.\n\n하나가 실패합니다.\n"),
    # ... of which only the second attempt broke
    ([["값은 1"], ["0 입"], "retry:ReadError", ["0 입니다."]], "값은 10 입니다.", "값은 10 입니다.\n"),
    # sent back by the verifier, and then the server was gone in the middle of the next answer
    ([["한도는 10 입니다."], "edit", ["지적하신 부분을 고쳤습니다. 이제 한도는"]], "한도는 10 입니다.", "한도는 10 입니다.\n"),
    # words behind a call
    ([["먼저 읽습니다.", "tool:read_file", "그동안 생각해 보면"], ["답입니다."]], "답입니다.", "먼저 읽습니다.\n\n그동안 생각해 보면\n\n답입니다.\n"),
    # the same sentence before a call and as the answer
    ([["다 됐습니다.", "tool:run_command"], ["다 됐습니다."]], "다 됐습니다.", "다 됐습니다.\n\n다 됐습니다.\n"),
])
def test_nothing_is_lost_or_stands_twice_in_plain_output(capsys, events, answer, out):
    assert _played(capsys, *events, answer=answer) == out


def test_a_word_corrected_in_a_repeated_answer(capsys):
    assert _played(capsys, ["값을返回합니다.", "tool:job"], ["값을返回합니다."], answer="값을 돌려줍니다.", written="값을返回합니다.") == "값을返回합니다.\n\n값을 돌려줍니다.\n"


def test_plain_output_of_a_turn_that_breaks_off_has_what_was_written(capsys):
    with pytest.raises(KeyboardInterrupt), PlainRenderer() as r:
        r.on_token("절반만 온")
        raise KeyboardInterrupt
    assert capsys.readouterr().out == "절반만 온\n"


def test_finalize_answer_overrides_buffer():
    r = _rich_renderer()
    with r:
        r.on_token("유실된 부분 스트림")
        r.finalize("최종 정본 답변")
    assert _md_prints(r)[0][0].markup == "최종 정본 답변"


# --- phase 표시 (plain 모드 stderr 하위 호환 + heartbeat 통합) ---

def test_words_before_a_question_stand_apart_from_what_follows(capsys):
    ask = TerminalAsk()
    with PlainRenderer() as ask.renderer:
        ask.renderer.on_reply()
        ask.renderer.on_token("먼저 봅니다.")
        ask.renderer.on_phase("tool:run_command")
        ask.write_first()
        assert capsys.readouterr().out == "먼저 봅니다.\n\n"


def test_an_objection_leaves_nothing_of_a_refuted_answer_in_the_window():
    window = _Window()
    with window.renderer as r:
        for event in ("먼저 읽습니다.", "tool:read_file", None, "이제 파일을 고치겠습니다. 그리고", "tool:write_file", "retry:ReadError", None, "모든 테스트가 통과했습니다.", "retry:도구 미사용", None, "테스트를 돌려 보겠습니다."):
            r.on_reply() if event is None else r.on_phase(event) if event.startswith(("tool:", "retry:")) else r.on_token(event)
        assert r._buffer == "먼저 읽습니다.\n\n테스트를 돌려 보겠습니다."


def test_plain_phase_goes_to_stderr_not_stdout(capsys):
    with PlainRenderer() as r:
        r.on_phase("verify")
        r.on_phase("tool:read_file")
        r.on_phase("heartbeat:30s")
    cap = capsys.readouterr()
    assert cap.out == ""
    assert "[🔍 검증 중…]" in cap.err
    assert "· 도구 실행: read_file" in cap.err
    assert "· 진행 중… (30s 경과)" in cap.err


# --- reasoning 진행 표시 (사용자 실측 피드백: thinking 무출력 구간이 죽은 화면으로 보임) ---

def test_plain_mode_silences_think(capsys):
    with PlainRenderer() as r:
        r.on_phase("think:50")
    cap = capsys.readouterr()
    assert cap.out == "" and cap.err == ""  # 파이프 로그 오염 금지 — 하트비트가 생존 신호 담당


def test_no_control_sequence_and_no_markup_reaches_the_terminal():
    # An answer could set the clipboard or paint over a line, and [/x] in a label ended the turn.
    w = _Window()
    w.renderer.on_phase("mcp:docs [Errno 2] [/x] \x1b]52;c;QQ==\x07")
    w.renderer.on_token("앞 \x1b[2J뒤\n\n")
    w.renderer.finalize("앞 \x1b[2J뒤 \x9b31m")
    written = w.renderer._console.file.getvalue()
    assert "[Errno 2] [/x]" in written and "뒤" in written and not any(bad in written for bad in ("\x1b]52", "\x1b[2J", "\x9b", "\x07"))
