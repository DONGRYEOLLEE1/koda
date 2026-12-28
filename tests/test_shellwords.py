from __future__ import annotations

import pytest

from koda.shellwords import Walk, program, read_line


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


def nested(text):
    return [n for c in read_line(text).commands for n in c.nested]


def test_what_the_shell_runs_along_the_way():
    assert nested('a "$(b "c)")" `d` <(e)') == ['b "c)"', "d", "e"]
    assert nested("cat <<'E'\n$(a)\nE\nb") == [] and words("cat <<'E'\nx y\nE\nb") == [["cat"], ["b"]]
    assert nested("cat <<E\n$(a) `b`\nE") == ["a", "b"] and nested('echo ${X:-$(a)} "${Y:-`b`}"') == ["a", "b"] and nested("a `b \\`c\\``") == ["b `c`"]


@pytest.mark.parametrize("inside", ["cat <<'E'\ndon't\nE\n", "cat <<'E'\nsome (cases\nE\n", "cat <<E\nit's\nE", "a # it's (here\n", 'a "$(b ")")" c', "a '\\'", "echo \\)", "case x in a) b;; esac"])
def test_the_end_of_a_substitution_is_found(inside):
    assert nested(f'a "$({inside})" && b c') == [inside] and words(f'a "$({inside})" && b c')[1:] == [["b", "c"]]


def test_input_belongs_to_the_command_that_asks_for_it():
    first, second = read_line("sh <<'E' | tee x\na\nE").commands
    assert first.given == ["a\n"] and second.given == [] and second.piped
    assert [c.given for c in read_line("a <<X; b <<Y\nx\nX\ny\nY").commands] == [["x\n"], ["y\n"]]
    assert read_line("sh <<< 'a b' < c").commands[0].given == ["a b"] and read_line("a < b").commands[0].reads == ["b"]
    assert read_line("sh <<E &\na\nE").commands[0].given == ["a\n"]


def test_a_group_and_what_goes_to_the_background_are_text_for_another_shell():
    assert [(list(c.words), c.nested, c.after) for c in read_line("a && (b; c) && d").commands] == [(["a"], [], ""), ([], ["b; c"], "&&"), (["d"], [], "&&")]
    assert [c.nested for c in read_line("a && b & c").commands] == [["a && b "], []]
    loop, after = read_line("for x in 1; do a; done & b").commands
    assert loop.nested == ["for x in 1; do a; done "] and after.words == ["b"]
    assert [c.braces for c in read_line("{ a; b; } | c").commands] == [True, False] and words("f() { a; }")[0][0] == words("f () { a; }")[0][0] == "function"


def test_braces_make_several_words():
    assert words("a {b,c{d,e}} f{,.bak} {} {1..3} '{x,y}' z={1,2}") == [["a", "b", "cd", "b", "ce", "f", "f.bak", "{}", "{1..3}", "{x,y}", "z={1,2}"]]
    assert len(words("a " + "{b,c}" * 40)[0]) < 300          # not 2 to the 40th


@pytest.mark.parametrize("text, expected", [("command -v sudo", ["command", "-v", "sudo"]), ("command sudo x", ["sudo", "x"]), ("if ! timeout 5 a b", ["a", "b"]), ("X=1 env Y=2 a", ["a"])])
def test_the_program_behind_other_words(text, expected):
    assert program(read_line(text).commands[0].words)[0] == expected


def places(text):
    """The folders each `x` can run in, for a shell in w where only a can be entered for sure."""
    walk, out = Walk({"w"}), []
    for c in read_line(text).commands:
        here, own = walk.enter(c), program(c.words)[0]
        if own == ["x"]:
            out.append("".join(sorted(here)))
        walk.leave(c, {own[1]} if own[:1] == ["cd"] else None, sure=own[1:] == ["a"])
    return out


@pytest.mark.parametrize("text, expected", [
    ("cd a; x", ["a"]), ("cd n; x", ["nw"]), ("cd n && x; x", ["n", "nw"]), ("cd n || x", ["nw"]), ("cd n && cd m && x\nx", ["m", "mnw"]), ("! cd a && x", ["aw"]), ("cd a | x; x", ["w", "w"]), ("t && cd a; x", ["aw"]), ("t || cd a; x", ["aw"]),
    ("cd n || exit 1; x", ["n"]), ("cd n || { t; exit 1; }; x", ["n"]), ("cd n && t || exit; x", ["n"]), ("cd n || return; x", ["nw"]), ("cd n || exit | t; x", ["nw"]), ("t || cd n || exit; x", ["nw"]), ("if t; then cd n || exit; fi; x", ["nw"]),
    ("if t; then cd a; x; else x; fi; x", ["aw", "aw", "aw"]), ("for i in 1; do cd a; done; x", ["aw"]), ("case $c in 1) cd a;; 2) x;; esac; x", ["aw", "aw"]),
])
def test_where_a_command_runs(text, expected):
    assert places(text) == expected


def test_files_written_and_pipes():
    assert [str(w) for w in read_line("a 1>&2% 2>&1").commands[0].writes] == ["2%"]
    line = read_line("a > x 2>>y | b &> z")
    assert [(list(c.words), list(c.writes), c.piped) for c in line.commands] == [(["a"], ["x", "y"], False), (["b"], ["z"], True)]
    assert [w.glob for w in read_line("ls *.py '*.py' a*").commands[0].words] == [False, True, False, False]
