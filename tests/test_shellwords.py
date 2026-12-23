from __future__ import annotations

import pytest

from koda.shellwords import read_line


def words(text):
    return [list(c.words) for c in read_line(text).commands]


@pytest.mark.parametrize("text, expected", [
    ("""a 'b c' "d e"f\\ g; h|i && j""", [["a", "b c", "d ef g"], ["h"], ["i"], ["j"]]),
    ("a 2>&1 | b >/dev/null\nc", [["a"], ["b"], ["c"]]),
    ("a2>/dev/null", [["a2"]]),
    ("a \\\n b # c\nd", [["a", "b"], ["d"]]),
    ("a '' \"\"", [["a", "", ""]]),
    ("echo \"exit=$?\"", [["echo", "exit=0"]]),
])
def test_plain_lines(text, expected):
    assert words(text) == expected and read_line(text).plain


@pytest.mark.parametrize("text", ["a $X", "a $(b)", "a `b`", "(a)", "{ a; }", "a {b,c}", "a & b", "a < b", "a <<E\nE", "a <<< b", "a <(b)", "a 'b", 'a "b', "a \\", "a >", "a\r", "a\x0b", "a\u00a0b"])
def test_lines_whose_words_do_not_tell_everything(text):
    assert not read_line(text).plain


def test_what_the_shell_runs_along_the_way():
    assert read_line('a "$(b "c)")" `d` <(e)').nested == ['b "c)"', "d", "e"]
    assert read_line("cat <<'E'\n$(a)\nE\nb").nested == [] and words("cat <<'E'\nx y\nE\nb") == [["cat"], ["b"]]
    assert read_line("cat <<E\n$(a)\nE").nested == ["a"] and read_line("sh <<'E'\na\nE").nested == ["a\n"]


def test_files_written_and_pipes():
    assert [str(w) for w in read_line("a 1>&2% 2>&1").commands[0].writes] == ["2%"]
    line = read_line("a > x 2>>y | b &> z")
    assert [(list(c.words), list(c.writes), c.piped) for c in line.commands] == [(["a"], ["x", "y"], False), (["b"], ["z"], True)]
    assert [w.glob for w in read_line("ls *.py '*.py' a*").commands[0].words] == [False, True, False, False]
