from __future__ import annotations

import io
import re

import pytest

from koda.cli import MarkdownStreamRenderer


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
    r = MarkdownStreamRenderer(use_rich=True)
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
        self.renderer = MarkdownStreamRenderer(use_rich=True)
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
    with MarkdownStreamRenderer(use_rich=False) as r:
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
    with MarkdownStreamRenderer(use_rich=False) as r:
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
    with MarkdownStreamRenderer(use_rich=False) as r:
        r.on_reply()
        r.on_token("테스트를 돌리고 있습니다.")
        r.on_phase("retry:job")                     # and then the server is gone, so there is no other answer
        r.finalize("테스트를 돌리고 있습니다.")
    assert capsys.readouterr().out == "테스트를 돌리고 있습니다.\n"


def test_plain_output_has_the_corrected_words(capsys):
    with MarkdownStreamRenderer(use_rich=False) as r:
        r.on_token("먼저 읽습니다.")
        r.on_phase("tool:read_file")
        assert capsys.readouterr().out == "먼저 읽습니다.\n\n"
        r.on_token("원인을找到了")
        r.finalize("원인을 찾았다", "원인을找到了")
    assert capsys.readouterr().out == "원인을 찾았다\n"


def test_plain_output_of_a_turn_that_breaks_off_has_what_was_written(capsys):
    with pytest.raises(KeyboardInterrupt), MarkdownStreamRenderer(use_rich=False) as r:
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

def test_plain_phase_goes_to_stderr_not_stdout(capsys):
    with MarkdownStreamRenderer(use_rich=False) as r:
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
    with MarkdownStreamRenderer(use_rich=False) as r:
        r.on_phase("think:50")
    cap = capsys.readouterr()
    assert cap.out == "" and cap.err == ""  # 파이프 로그 오염 금지 — 하트비트가 생존 신호 담당
