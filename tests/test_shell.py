"""What the agent and an explorer read of a shell command, and the environment it runs in."""
from __future__ import annotations

import os
import sys

import pytest
from harness import fails, invoke

from koda.project import load_project
from koda.tools.shell import command_env, make_readonly_shell_tools, make_shell_tools, unasked_env


def shell(ws):
    return make_shell_tools(ws)[0]


def explorer(ws):
    return make_readonly_shell_tools(ws)[0]


def test_the_outcome_comes_first(make_workspace):
    ws = make_workspace({"a.txt": "x"})
    for run in (shell(ws), explorer(ws)):
        assert invoke(run, command="echo out; echo err >&2; exit 3").startswith("exit_code=3\nout\nerr")
        assert invoke(run, command="true") == "exit_code=0\n(no output)"
        assert "none.txt" in (said := invoke(run, command="cat none.txt a.txt")) and said.startswith("exit_code=1\n")


def test_a_line_means_what_it_means_in_any_shell(make_workspace):
    run = shell(make_workspace({"long.log": "x\n" * 200_000}))
    assert invoke(run, command="cat long.log | head -1 && echo next") == "exit_code=0\nx\nnext"
    assert invoke(run, command="sh -c 'exit 3' | cat && echo pushed") == "exit_code=3\n(no output)"          # a test that has failed stays one behind `| tail`
    assert invoke(run, command="seq 1 200000 | head -1").startswith("exit_code=141\n1\n(koda: 141")


def test_a_command_that_never_ran_is_no_check_that_passed(make_workspace):
    ws = make_workspace()
    for run in (shell(ws), explorer(ws)):
        assert "command is empty" in fails(run, command=" \n") and "ValueError" in fails(run, command="cat /tmp/\x00t") and "exit_code=127" in invoke(run, command="nonexistcmd-xyz")


def test_what_takes_too_long(make_workspace, monkeypatch):
    monkeypatch.setenv("KODA_COMMAND_TIMEOUT", "1")
    ws = make_workspace()
    assert invoke(shell(ws), command="echo a; sleep 1.3").startswith("Still running (job 1, after 1 s)")
    assert fails(explorer(ws), command="echo a; sleep 34.21").endswith("\na")         # nobody could ask for it later, so it has been stopped


def test_nothing_waits_for_an_editor(make_workspace):
    ws = make_workspace({"a.txt": "x"})
    out = invoke(shell(ws), command="git init -q . && git add a.txt && git -c user.name=a -c user.email=a@b.invalid commit; echo rc=$?", timeout=10)
    assert out.startswith("exit_code=0") and out.endswith("rc=1")       # an empty message ends the commit


@pytest.mark.parametrize("command", ["rm -rf .", "sudo cat /etc/shadow", "cat ~/.ssh/id_rsa", "cat .env", "git reset --hard", "git push -f"])
def test_an_explorer_does_nothing_that_needs_a_person(make_workspace, command):
    assert "Refused (blocked for safety)" in fails(explorer(make_workspace()), command=command)


# --- the environment ---

def test_a_command_nobody_was_asked_about_gets_a_small_environment(make_workspace, monkeypatch):
    ws = make_workspace()
    for name, value in {"PATH": f"/opt/homebrew/bin:{ws.root}/node_modules/.bin::bin:/usr/bin", "TZ": "Asia/Seoul", "LC_ALL": "ko_KR.UTF-8", "OPENAI_API_KEY": "x", "GIT_SSH_COMMAND": "x"}.items():
        monkeypatch.setenv(name, value)
    env = unasked_env(ws)
    assert env["PATH"] == "/opt/homebrew/bin:/usr/bin"          # nothing of the folder decides which program `ls` is
    assert env["HOME"] == os.environ["HOME"] and env["TZ"] == "Asia/Seoul" and env["LC_ALL"] == "ko_KR.UTF-8"       # `date` and `git log --since=midnight`
    assert not {"OPENAI_API_KEY", "GIT_SSH_COMMAND"} & set(env) and command_env()["OPENAI_API_KEY"] == "x"


def test_nobody_is_led_into_a_bare_repository(make_workspace):
    # What only looks like one can come with a clone, and its config names programs for git to start.
    run = shell(make_workspace())
    assert invoke(run, command="git init -q --bare r.git; git -C r.git rev-parse --is-bare-repository") == "exit_code=0\ntrue"
    assert "cannot use bare repository" in invoke(run, command="cd r.git && git log")          # nobody is asked about this one


def test_the_environment_koda_runs_in_is_not_the_project_s(make_workspace, monkeypatch):
    monkeypatch.setenv("VIRTUAL_ENV", sys.prefix)
    monkeypatch.setenv("PATH", f"{sys.prefix}/bin:/usr/bin")
    assert "VIRTUAL_ENV" not in command_env() and command_env()["PATH"] == "/usr/bin"
    monkeypatch.setenv("VIRTUAL_ENV", "/work/shop/.venv")
    monkeypatch.setenv("PATH", "/work/shop/.venv/bin:/usr/bin")
    assert command_env()["VIRTUAL_ENV"] == "/work/shop/.venv" and command_env()["PATH"].startswith("/work/shop/.venv/bin")


def test_the_agent_knows_of_an_environment_that_is_not_active(make_workspace, monkeypatch):
    ws = make_workspace({".venv/pyvenv.cfg": "", "venv/lib/x": ""})
    assert ".venv/bin/python" in load_project(ws.root).environment
    monkeypatch.setenv("VIRTUAL_ENV", str(ws.root / ".venv"))
    assert ".venv/bin/python" not in load_project(ws.root).environment
