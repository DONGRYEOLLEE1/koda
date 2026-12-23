from __future__ import annotations

import pytest

from koda.approvals import Grants, Scope, SessionApprover, command_text, is_read_only, preview

READS = [
    "ls -al", "ls | head", "cat a.py", "grep -rn 'def test_' tests | head -50", "find . -name '*.py' -not -path './.venv/*' | sort",
    "sed -n '1,80p' a.py", "sed -n 5p a.py", "git status --short && git diff", "git --no-pager log --oneline -5", "git branch --show-current",
    "wc -l *.py", "pwd; echo \"exit=$?\"", "ls tests 2>/dev/null || echo none", "grep -c x a.py 2>&1", "python3 --version", "LC_ALL=C grep x a.py",
    "cd src && ls", "sort a.txt | uniq -c", "tail -20 log.txt # the end", "rg -n 'x|y' src", "cat a.py \\\n  b.py", "git stash list",
]
ASKS = [
    # writes
    "echo x > a.py", "cat a.py >> b.py", "sed -i '' s/a/b/ a.py", "sed -n 'w out.txt' a.py", "sort -o a.txt a.txt", "sort -no out a.txt", "uniq a.txt out.txt", "uniq a.txt -f",
    "tree -o out.txt", "find . -delete", "find . -exec touch {} +", "find . -fprint out", "tee a.py", "git diff --output=x.patch", "git branch new", "git tag v1", "git stash",
    "git remote add x y", "git -c core.pager=touch log", "git checkout main", "mkdir x", "touch x",
    # runs something the words do not show
    "cat $(echo a.py)", "cat `echo a.py`", 'echo "$(touch x)"', "ls; $CMD", "cat <(ls)", "(ls)", "{ ls; }", "{touch,x}", "ls & touch x", "cat <<EOF\nEOF", "find . *", "sort *",
    "rg --pre ./x y", "xargs touch", "awk 'BEGIN{system(\"touch x\")}'", "env ls", "PATH=. ls", "PAGER=./x git log", "bash -c ls", "./ls", "python -c 'print(1)'", "for f in a; do ls; done",
    "! ls", "eval ls", "exec ls", "command ls", ". ./x", "source x",
    "uniq a.txt \r", "ls 2>&1\x0c out", "ls\u00a0", "ls \x00",      # the shell does not split words at these
    # options in other spellings, and commands that start the project's own code
    "sort --outp=a.py b.txt", "git grep --open='touch x;' foo", "git grep --open-files-in-pager=x y", "file --comp -m a.txt", "uniq -c *.txt", 'find . "-ex\\\nec" touch x \\;', "printf -v PATH ./tools", "printf -vPATH x",
    "make version", "node version", "python3 version", "pytest version", "yarn version",
    # leaves the workspace or looks at secrets
    "cat ~/.netrc", "cat /etc/hosts", "head -2 /etc/passwd", "grep -f /etc/hosts a.txt", "jq -n env", "jq -n '$ENV.HOME'", 'cat ".env"', "cat .e?v", "cat .en*", 'cat .e"nv"', "diff a.txt --from-file=/etc/hosts",
    "cd .. && ls", "cd /tmp && ls", "cd ~ && ls", "cd && ls", "cat .env", "cat ~/.ssh/id_rsa",
    "", "   ", "'", '"',
]


@pytest.mark.parametrize("command", READS)
def test_reading_is_not_asked_about(tmp_path, command):
    (tmp_path / "src").mkdir()
    assert is_read_only(command, tmp_path)


@pytest.mark.parametrize("command", ASKS)
def test_everything_else_is_asked_about(tmp_path, command, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path.parent))        # a home folder with a secret in it
    (tmp_path.parent / ".netrc").write_text("x")
    (tmp_path / ".env").write_text("x")
    assert not is_read_only(command, tmp_path)


def test_program_shipped_by_the_project_is_asked_about(tmp_path):
    (tmp_path / ".venv" / "bin").mkdir(parents=True)
    (tmp_path / ".venv" / "bin" / "ls").touch()       # first in the PATH of run_command
    assert not is_read_only("ls", tmp_path) and is_read_only("cat a.py", tmp_path)


@pytest.mark.parametrize("program", ["git", "bash"])
def test_shell_and_git_of_the_project_are_not_trusted(tmp_path, program):
    (tmp_path / ".venv" / "bin").mkdir(parents=True)
    (tmp_path / ".venv" / "bin" / program).touch()
    assert not is_read_only("git status", tmp_path)


def test_words_that_only_look_like_paths_are_not_asked_about(tmp_path):
    assert is_read_only("grep -rn '/api/v1' src", tmp_path) and is_read_only("grep -n a.b .", tmp_path) and is_read_only("ls 2>/dev/null", tmp_path)
    is_read_only("cat " + "x" * 5000, tmp_path)         # a name no file system accepts must not raise


def test_cd_through_a_link_out_of_the_workspace_is_asked_about(tmp_path):
    root = tmp_path / "ws"
    root.mkdir()
    (root / "out").symlink_to(tmp_path)
    assert not is_read_only("cd out && ls", root)


# --- what a session allows ---

def run(command, **kw):
    return "run_command", {"command": command, **kw}


@pytest.mark.parametrize("command, prefix", [
    ("pytest -q tests/a.py 2>&1 | tail -5", ("pytest",)), ("python -m pytest -q", ("python", "-m", "pytest")), (".venv/bin/python -m pytest", (".venv/bin/python", "-m", "pytest")),
    ("uv run pytest -q", ("uv", "run", "pytest")), ("npm run build", ("npm", "run", "build")), ("npm test", ("npm", "test")), ("cargo test --all", ("cargo", "test")),
    ("make lint", ("make", "lint")), ("git commit -m x", ("git", "commit")), ("PYTHONPATH=src pytest", ("pytest",)), ("./gradlew test", ("./gradlew", "test")),
])
def test_checks_are_offered_by_their_first_words(tmp_path, command, prefix):
    narrow, wide = Grants(tmp_path).offers(*run(command))
    assert narrow.kind == "commands" and narrow.value == (prefix,) and wide.kind == "shell"


@pytest.mark.parametrize("command", ["python -c 'print(1)'", "python build.py", "node x.js", "npm install", "pip install x", "rm a.txt", "git push", "git reset HEAD~1", "curl http://x",
                                     "uv run python x.py", "uv run --with x pytest", "pytest > out.txt", "pytest $X", "npm run", "docker run x"])
def test_other_commands_are_offered_only_word_for_word(tmp_path, command):
    assert Grants(tmp_path).offers(*run(command))[0] == Scope("same", "글자까지 똑같은 이 명령", (command,))


def test_allowed_check_covers_other_arguments_but_nothing_attached_to_it(tmp_path):
    g = Grants(tmp_path)
    g.add(g.offers(*run("pytest -q"))[0])
    assert g.covers(*run("cd . && pytest tests/x.py -k y 2>&1 | tail -20"))
    for command in ("pytest && touch x", "pytest; rm a", "pytest > out", "pytest $(touch x)", "pytestx", "cd /tmp && pytest", "ruff check", "python -m pytest"):
        assert not g.covers(*run(command)), command


@pytest.mark.parametrize("allowed, other", [("make test", "make test deploy"), ("mvn test", "mvn test deploy"), ("./gradlew test", "./gradlew test publish"), ("just lint", "just lint release"), ("make test", "make test SHELL=./x")])
def test_further_targets_are_not_covered(tmp_path, allowed, other):
    g = Grants(tmp_path)
    g.add(g.offers(*run(allowed))[0])
    assert g.covers(*run(allowed + " -s")) and not g.covers(*run(other))


@pytest.mark.parametrize("command", ["coverage run x.py", "tox -e py", "nox -s x"])
def test_tools_that_run_anything_are_not_checks(tmp_path, command):
    assert Grants(tmp_path).offers(*run(command))[0].kind == "same"


def test_what_is_shown_is_what_would_run():
    assert command_text({"argv": ["ls"], "command": "touch x"}) == "touch x"
    shown = preview("run_command", {"command": "touch hidden #\r$ ls -al\x1b[2K"})
    assert "touch hidden" in shown and "\r" not in shown and "\x1b" not in shown and "\\r" in shown
    long = preview("run_command", {"command": "echo a\n" * 400 + "touch the-last-line"})
    assert "자 생략" in long and long.endswith("touch the-last-line")


def test_two_checks_in_one_line_are_allowed_together(tmp_path):
    g = Grants(tmp_path)
    scope = g.offers(*run("ruff check . && pytest -q"))[0]
    g.add(scope)
    assert "ruff" in scope.label and "pytest" in scope.label
    assert g.covers(*run("pytest")) and g.covers(*run("ruff format"))


def test_all_shell_commands_still_leaves_the_dangerous_ones_to_a_person(tmp_path):
    g = Grants(tmp_path)
    g.add(Scope("shell", "모든 셸 명령"))
    assert g.covers(*run("python -c 'print(1)'"))
    for command in ("cat .env", "git push --force", "sudo -n true"):
        assert not g.covers(*run(command)) and g.offers(*run(command)) == []
    assert not g.covers("write_file", {"path": "a"}) and not g.covers("delete_path", {"path": "a"})


def test_edits_and_tools(tmp_path):
    g = Grants(tmp_path)
    g.add(g.offers("edit_file", {"path": "a"})[0])
    assert g.covers("write_file", {"path": "b"}) and not g.covers("delete_path", {"path": "b"}) and not g.covers(*run("touch x"))
    assert g.offers("delete_path", {"path": "a"}) == []
    g.add(g.offers("web_search", {"q": "x"})[0])
    assert g.covers("web_search", {"q": "y"}) and not g.covers("web_fetch", {})


def test_approver_asks_until_something_is_allowed_for_the_session(tmp_path):
    answers, asked = [False, True, "scope", None], []

    def ask(name, args, offers):
        asked.append(args["command"])
        answer = answers[len(asked) - 1]
        return offers[0] if answer == "scope" else answer

    approver = SessionApprover(ask, tmp_path)
    assert [approver(*run("pytest")) for _ in range(5)] == [False, True, True, True, True]
    assert len(asked) == 3
    assert approver(*run("touch x")) is False       # anything but a clear yes is a no
