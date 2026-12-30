"""What stands in front of a shell command, and what the operating system then keeps it from."""
from __future__ import annotations

import os
import shutil
import socket
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest
from harness import invoke

from koda import proc
from koda.project import load_project
from koda.tools import sandbox
from koda.tools.shell import make_readonly_shell_tools, make_shell_tools
from koda.workspace import Workspace

on_a_mac = pytest.mark.skipif(sys.platform != "darwin" or not sandbox._seatbelt_works(), reason="needs macOS, and no sandbox around the tests")


# --- the arguments of bubblewrap ---

@pytest.fixture
def with_bwrap(monkeypatch):
    """As on Linux with bubblewrap. It is not started, only its arguments are looked at."""
    monkeypatch.setattr(sandbox, "_seatbelt_works", lambda: False)
    monkeypatch.setattr(shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(sandbox, "_bwrap_refuses", lambda *apart: "")
    started = []

    async def record(self, text, argv, *rest, **more):
        started.append(" ".join(argv))
        return proc.Result(0, "")

    monkeypatch.setattr(proc.Jobs, "run", record)
    return started


@pytest.mark.parametrize("command, writes", [("ps aux | grep uvicorn", False), ("git status", False), ("make", True)])
def test_commands_see_the_machine_under_bwrap(make_workspace, with_bwrap, command, writes):
    ws = make_workspace()
    invoke(make_shell_tools(ws)[0], command=command)
    [argv] = with_bwrap
    assert "--ro-bind / /" in argv and "--unshare" not in argv and argv.endswith(f"-c {command}")
    assert (f"--bind {ws.root} {ws.root}" in argv and "--bind {0} {0}".format(*sandbox._temp_folders()) in argv and "--dev-bind /dev /dev" in argv) is writes
    assert writes or " --bind " not in argv and "--dev /dev" in argv


def test_what_an_explorer_runs_is_shut_off(make_workspace, with_bwrap):
    invoke(make_readonly_shell_tools(make_workspace())[0], command="make")
    assert "--unshare-all" in with_bwrap[0] and " --bind " not in with_bwrap[0]


def test_a_command_can_write_what_it_needs_outside_the_workspace(tmp_path, with_bwrap, home, monkeypatch):
    repo, env, mine = (tmp_path / "shop").resolve(), (tmp_path / "conda").resolve(), (tmp_path / "gems").resolve()
    for folder in (repo / "packages/web", env, mine, home / ".npm"):
        folder.mkdir(parents=True)
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    monkeypatch.setenv("CONDA_PREFIX", str(env))
    monkeypatch.setenv("KODA_WRITABLE", f"{mine}{os.pathsep}~/nowhere")
    ws = Workspace(repo / "packages/web")
    argv = " ".join(sandbox._bwrap_prefix(ws))
    for place in (repo / ".git", env, mine, home / ".npm"):
        assert f"--bind {place} {place}" in argv
    assert "nowhere" not in argv
    said = load_project(ws.root).environment
    assert "~/.npm" in said and str(mine) in said and "/tmp" in said


def test_nothing_is_said_about_places_where_everything_can_be_written(make_workspace, monkeypatch):
    monkeypatch.setattr(sandbox, "_has_bwrap", lambda: False)
    assert "Where the shell can write" not in load_project(make_workspace().root).environment


def test_what_nobody_was_asked_about_does_not_reach_keys_and_histories(make_workspace, with_bwrap, home):
    # However it comes to their names: an interpreter can put them together.
    (home / ".ssh").mkdir()
    (home / ".netrc").write_text("machine x login y password z\n")
    (home / ".aws").symlink_to(home / "gone")               # nothing can be mounted there
    (home / ".bash_history").symlink_to("/dev/null")        # every command needs what it leads to
    ws, at = make_workspace(), home.resolve()
    for argv in map(" ".join, (sandbox.readonly_prefix(ws), sandbox.sealed_prefix(ws))):
        assert f"--tmpfs {at}/.ssh " in argv and f"--ro-bind /dev/null {at}/.netrc " in argv and "gone" not in argv and "/dev/null /dev/null" not in argv
    assert ".netrc" not in " ".join(sandbox._bwrap_prefix(ws))         # somebody has agreed to these


# --- where there is none, or one that does not work ---

@pytest.mark.parametrize("platform, tools, warned, guard", [
    ("linux", {}, True, "없음"), ("linux", {"bwrap"}, False, "bubblewrap"), ("darwin", {"sandbox-exec"}, False, "sandbox-exec"),
])
def test_a_missing_sandbox_is_a_warning_only_where_one_can_be_installed(monkeypatch, tmp_path, capsys, platform, tools, warned, guard):
    sandbox._warn_once.cache_clear()
    monkeypatch.setattr(sandbox.sys, "platform", platform)
    monkeypatch.setattr(sandbox, "_has_bwrap", lambda: "bwrap" in tools)
    monkeypatch.setattr(sandbox, "_has_seatbelt", lambda: "sandbox-exec" in tools)
    for _ in range(2):
        sandbox._bwrap_prefix(Workspace(tmp_path))
    assert capsys.readouterr().err.count("bubblewrap") == int(warned) and guard in sandbox.guard()


def test_the_user_can_switch_it_off(monkeypatch, make_workspace, with_bwrap):
    assert sandbox.can_seal()
    monkeypatch.setenv("KODA_SANDBOX", "off")
    assert not sandbox.can_seal() and sandbox._bwrap_prefix(make_workspace()) == []


@pytest.fixture
def bwrap_that(tmp_path, monkeypatch):
    """bwrap_that(refuses) -> one in PATH that takes its options as the real one does, runs the command, and refuses what a system does not allow."""
    monkeypatch.setattr(sandbox, "_has_seatbelt", lambda: False)

    def make(refuses: str) -> None:
        (tmp_path / "bin").mkdir()
        (tmp_path / "bin/bwrap").write_text(f"""#!/bin/bash
case "$*" in {refuses}) echo "bwrap: No permissions to create new namespace" >&2; exit 1;; esac
while [ "$1" != -- ]; do shift; done; shift; exec "$@"
""")
        (tmp_path / "bin/bwrap").chmod(0o755)
        monkeypatch.setenv("PATH", f"{tmp_path / 'bin'}:{os.environ['PATH']}")
        sandbox._bwrap_refuses.cache_clear()
    yield make
    sandbox._bwrap_refuses.cache_clear()


@pytest.mark.parametrize("refuses, inside, sealed", [("*", False, False), ("*--unshare-all*", True, False), ("nothing", True, True)])
def test_a_bwrap_that_the_system_does_not_allow_stops_no_command(tmp_path_factory, bwrap_that, refuses, inside, sealed):
    # As in a container, and on Ubuntu 24.04: it is installed, and may not make namespaces, or not all of them.
    bwrap_that(refuses)
    ws = Workspace(tmp_path_factory.mktemp("ws"))
    run = make_shell_tools(ws)[0]
    assert "hi" in invoke(run, command="echo hi > a.txt && cat a.txt") and "a.txt" in invoke(run, command="ls")
    assert bool(sandbox._bwrap_prefix(ws)) == inside and bool(sandbox.sealed_prefix(ws)) == sealed == sandbox.can_seal()
    assert sandbox.guard() == "bubblewrap" if inside else "허용하지 않습니다: bwrap: No permissions" in sandbox.guard()


# --- what really happens ---

@pytest.mark.skipif(not sandbox._has_bwrap(), reason="needs a Linux that lets bubblewrap work")
@pytest.mark.parametrize("home_at", ["/tmp", "/var/tmp"])
@pytest.mark.parametrize("work_at", ["/tmp", "/var/tmp", "home"])
def test_commands_in_the_real_bubblewrap(monkeypatch, home_at, work_at):
    with tempfile.TemporaryDirectory(dir=home_at) as home, tempfile.TemporaryDirectory(dir=home if work_at == "home" else work_at) as work:
        monkeypatch.setenv("HOME", home)
        for name in (".ssh", ".koda", ".npm"):
            (Path(home) / name).mkdir()
        (Path(home) / ".ssh/id").write_text("the key\n")
        (Path(home) / ".bash_history").symlink_to("/dev/null")
        (Path(work) / "a.txt").write_text("one\n")
        ws = Workspace(work)
        shell = make_shell_tools(ws)[0]
        assert invoke(shell, command="cat a.txt 2>/dev/null") == "exit_code=0\none"        # it only looks, so nobody is asked and nothing can be written
        assert invoke(shell, command=f"echo two > a.txt && echo kept > /tmp/{Path(work).name}.log && touch ~/.npm/x").startswith("exit_code=0")
        assert invoke(shell, command=f"cat a.txt /tmp/{Path(work).name}.log") == "exit_code=0\ntwo\nkept" and (Path(home) / ".npm/x").exists()
        assert "Read-only file system" in invoke(shell, command="touch /usr/koda-was-here")
        for prefix in (sandbox.readonly_prefix(ws), sandbox.sealed_prefix(ws)):
            told = lambda command: subprocess.run([*prefix, "bash", "-c", command], capture_output=True, text=True, cwd=work, stdin=subprocess.DEVNULL)
            assert told("cat a.txt").stdout == "two\n" and told("touch b.txt").returncode and "the key" not in told(f"cat {home}/.ssh/id").stdout


@on_a_mac
def test_keys_and_histories_are_closed_on_macos_too(make_workspace, home):
    (home / ".ssh").mkdir()
    (home / ".ssh" / "id").write_text("made up")
    (home / "notes.txt").write_text("seen")
    prefix = sandbox.sealed_prefix(make_workspace())
    seen, closed = (subprocess.run([*prefix, "/bin/cat", str(home / name)], capture_output=True, text=True) for name in ("notes.txt", ".ssh/id"))
    assert seen.stdout == "seen" and closed.returncode and not closed.stdout


@on_a_mac
def test_an_explorer_writes_nothing_and_reaches_nothing_but_files(make_workspace):
    ws = make_workspace({"keep.txt": "data"})
    run = make_readonly_shell_tools(ws)[0]
    out = invoke(run, command="echo x > new.txt; rm keep.txt; echo y >> keep.txt; cat keep.txt")
    assert (ws.root / "keep.txt").read_text() == "data" and not (ws.root / "new.txt").exists() and out.count("Operation not permitted") == 3
    other = subprocess.Popen(["sleep", "33.71"])
    try:
        with socket.create_server(("127.0.0.1", 0)) as server:
            connect = f"python3 -c \"import socket; socket.create_connection(('127.0.0.1', {server.getsockname()[1]}), 2); print('connec' + 'ted')\""
            out = invoke(run, command=connect)
            assert "connected" not in out and "the network and writing are blocked" in out.splitlines()[-1]
            assert "not permitted" in invoke(run, command=f"kill -CONT {other.pid}")
    finally:
        other.kill()
        other.wait()
    assert "the network and writing are blocked" not in invoke(run, command="grep nothing keep.txt")        # it only reads, so its 1 means what it says
    assert invoke(run, command="sleep 5 & kill $!; wait $! 2>/dev/null; python3 -c 'print(6 * 7)'").endswith("42")
