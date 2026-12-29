"""Keys as the bytes a terminal sends. A test that presses "ctrl+c" by its name cannot see that nothing is bound to ctrl+ㅊ."""
from __future__ import annotations

import os
import pty
import select
import subprocess
import sys
import time

import pytest

pytest.importorskip("textual")

from textual.drivers import linux_driver
from textual.drivers.headless_driver import HeadlessDriver

from koda.tui import keys


@pytest.mark.parametrize("sent, read", [
    ("\x1b[12618::99;5u", "\x1b[99;5u"),                    # Ctrl+C with a Korean keyboard
    ("\x1b[1089::99;5u", "\x1b[99;5u"),                     # ... and with a Russian one
    ("\x1b[964::116;3u", "\x1b[116;3u"),                    # Alt+T with a Greek one
    ("\x1b[99::105;5u", "\x1b[99;5u"),                      # Dvorak writes Latin letters, and its own places hold
    ("\x1b[12618::99;;12618u", "\x1b[12618;;12618u"),       # a letter that is written
    ("\x1b[12618::99;65;12618u", "\x1b[12618;65;12618u"),   # ... with Caps Lock on, which holds nothing down
    ("\x1b[97:65;2;65u", "\x1b[97;2;65u"),                  # a capital comes with two names too
    ("\x1b[3::99;5;3u", "\x1b[99;5u"),                      # WezTerm names the control character
    ("\x1b[11:0;2~", "\x1b[11;2~"),                         # iTerm2, for Shift+F1
    ("\x1b[1089::99;3;8800u", "\x1b[99;3;8800u"),            # Option+C writes ≠
    ("\x1b[57413::43;5u", "\x1b[57413;5u"),                 # Ctrl and the plus of the keypad
    ("\x1b[12618;5u", "\x1b[12618;5u"),                     # a terminal that does not tell the place
    ("\x1b[13;2u", "\x1b[13;2u"), ("\x1b[A", "\x1b[A"), ("\x1b\r", "\x1b\r"), ("\x03", "\x03"),
])
def test_a_shortcut_goes_by_the_place_of_its_key(sent, read):
    assert keys.as_textual_reads(sent) == [read]


@pytest.mark.parametrize("sent", ["\x1b[59::113;5u", "\x1b[47::113;5u", "\x1b[44::113;5u"], ids=["Greek", "Hebrew", "Bulgarian"])
def test_a_sign_in_the_place_of_a_letter_goes_by_its_place_unless_the_keyboard_is_latin(sent):
    # Dvorak has signs there too, and its Ctrl+' must not close koda.
    keys.driver(linux_driver.LinuxDriver)
    parser = linux_driver.XTermParser()
    pressed = lambda text: [e.key for e in parser.feed(text)][-1]
    assert pressed(sent) == "ctrl+q" and pressed("a") == "a" and pressed(sent) != "ctrl+q" and pressed("ψ") == "ψ" and pressed(sent) == "ctrl+q"


@pytest.mark.parametrize("sent, read", [("\x1b[12618::99;5;45376u", ["녀", "\x1b[99;5u"]), ("\x1b[27;;44032u", ["가", "\x1b[27u"]), ("\x1b[9;;44032u", ["가", "\x1b[9u"]), ("\x1b[13;;50836u", ["요", "\x1b[13u"])],
                         ids=["Ctrl+C", "Esc", "Tab", "Enter of kitty"])
def test_a_syllable_that_a_key_cuts_off_is_written_first(sent, read):
    assert keys.as_textual_reads(sent) == read


def test_what_is_pasted_presses_no_more_enters_than_before():
    # A text with the beginning of a message in it: all that Textual reads as that message is typed, and each Enter would send the prompt.
    text = "\x1b[200~first\x1b[" + "9" * 30 + "\r\n".join(f"line {i}" for i in range(20)) + "\x1b[201~"
    entered = lambda parser: sum(getattr(e, "key", "") == "enter" for e in (*parser.feed(text), *parser.feed("")))
    plain = entered(keys._xterm_parser.XTermParser())
    keys.driver(linux_driver.LinuxDriver)
    assert entered(linux_driver.XTermParser()) == plain


def test_what_the_terminal_sends_becomes_the_keys_koda_knows():
    keys.driver(linux_driver.LinuxDriver)
    parser = linux_driver.XTermParser()
    pressed = [e for sent in ("\x1b[12618::99;5u", "\x1b[12610::113;5u", "\x1b[97:65;2;65u", "\x1b[12618::99;;12618u", "\x1b[13;2u", "\x03") for e in parser.feed(sent)]
    assert [e.key for e in pressed] == ["ctrl+c", "ctrl+q", "A", "ㅊ", "shift+enter", "ctrl+c"]
    assert [e.character for e in pressed[2:4]] == ["A", "ㅊ"]


@pytest.mark.parametrize("sent, read", [("\x1b\r", ["alt+enter"]), ("\x1b[?1;2c", ["left_square_bracket", "question_mark", "1", "semicolon", "2", "c"])], ids=["Option+Enter", "an answer nobody has asked for"])
def test_what_is_no_message_about_a_key_does_not_end_koda(sent, read):
    keys.driver(linux_driver.LinuxDriver)
    parser = linux_driver.XTermParser()
    assert [e.key for e in (*parser.feed(sent), *parser.feed(""))] == read


def test_a_sentence_that_comes_with_one_key_is_written_whole():
    # Textual gives up after 32 characters of a message, and writes the message itself into the prompt.
    keys.driver(linux_driver.LinuxDriver)
    said = "こんにちは、今日はいい天気ですね"
    message = "\x1b[12367::100;;" + ":".join(str(ord(c)) for c in said) + "u"
    assert "".join(e.character for e in linux_driver.XTermParser().feed(message)) == said


def test_the_terminal_is_asked_for_the_place_of_a_key(monkeypatch):
    said = []
    monkeypatch.setattr(linux_driver.LinuxDriver, "write", lambda self, data: said.append(data))
    chosen = keys.driver(linux_driver.LinuxDriver)
    screen = chosen.__new__(chosen)
    for data in ("\x1b[>25u", "\x1b[>4;1m", "\x1b[<u", "화면"):
        screen.write(data)
    assert said == ["\x1b[>29u", "\x1b[>4;1m", "\x1b[<u", "화면"]


def test_another_driver_and_another_textual_are_left_alone(monkeypatch):
    assert keys.driver(HeadlessDriver) is HeadlessDriver
    monkeypatch.setattr(linux_driver, "XTermParser", object)        # as if it had a parser of another make
    assert keys.driver(linux_driver.LinuxDriver) is linux_driver.LinuxDriver


@pytest.mark.parametrize("sent", [["\x1b[12618::99;5u"] * 2, ["\x1b[12610::113;5u"], ["\x03", "\x03"]], ids=["ctrl+ㅊ twice", "ctrl+ㅂ", "ctrl+c twice"])
def test_koda_is_left_from_a_terminal(tmp_path, home, sent):
    ours, its = pty.openpty()
    env = {**os.environ, "HOME": str(home), "TERM": "xterm-256color", "PYTHONPATH": os.pathsep.join(sys.path), "PRIMARY": "local", "LOCAL_OPENAI_BASE_URL": "http://127.0.0.1:9/v1", "LOCAL_MODEL_NAME": "m"}
    koda = subprocess.Popen([sys.executable, "-c", "import sys; from koda.cli import main; sys.exit(main())", "tui", "--no-mcp"], cwd=tmp_path, env=env, stdin=its, stdout=its, stderr=its, start_new_session=True)
    os.close(its)
    out, sent, end, next_key = b"", list(sent), time.monotonic() + 30, 0.0
    try:
        while koda.poll() is None and time.monotonic() < end:
            if select.select([ours], [], [], 0.05)[0]:
                try:
                    out += os.read(ours, 65536)
                except OSError:
                    break
            if sent and "요청 입력".encode() in out and time.monotonic() > next_key:
                os.write(ours, sent.pop(0).encode())
                next_key = time.monotonic() + 0.3
        assert koda.wait(5) == 0 and not sent, out[-2000:].decode(errors="replace")
        assert b"\x1b[>29u" in out and out.count(b"\x1b[<u") == 1       # what was asked for is taken back
    finally:
        koda.kill()
        os.close(ours)
