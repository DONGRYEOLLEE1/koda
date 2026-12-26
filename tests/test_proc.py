from __future__ import annotations

import asyncio
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from koda import proc
from koda.project import load_project
from koda.tools import sandbox
from koda.tools.readonly_shell import _readonly_env, make_readonly_shell_tools
from koda.tools.sandbox import _seatbelt_works
from koda.tools.shell import _workspace_env, make_shell_tools, only_real_repositories, shell_argv
from koda.workspace import Workspace


def _run(command, tmp_path, timeout=10.0):
    return asyncio.run(proc.run(shell_argv(command), tmp_path, dict(os.environ), timeout))


def _alive(marker: str) -> bool:
    return bool(os.popen(f"pgrep -f '[s]leep {marker}'").read().strip())


def test_timeout_returns_partial_output_and_leaves_no_process(tmp_path):
    t0 = time.monotonic()
    r = _run("echo before; sleep 31.71 & sleep 31.71", tmp_path, timeout=1)
    assert time.monotonic() - t0 < 5
    assert r.code is None and r.reason == "timeout" and r.output == "before"
    assert not _alive("31.71")


def test_cancelling_the_turn_stops_the_command(tmp_path):
    async def main():
        task = asyncio.create_task(proc.run(shell_argv("sleep 32.72 | cat"), tmp_path, dict(os.environ), 60))
        await asyncio.sleep(0.4)
        task.cancel()
        t0 = time.monotonic()
        with pytest.raises(asyncio.CancelledError):
            await task
        return time.monotonic() - t0

    assert asyncio.run(main()) < 2
    assert not _alive("32.72")


def test_a_command_ends_also_when_stopping_it_is_broken_off(tmp_path, monkeypatch):
    # A second Ctrl+C can come while koda looks for what the command has started.
    def pressed_again(*pids):
        raise KeyboardInterrupt

    command = proc.Command(shell_argv("sleep 32.73 | cat"), tmp_path, dict(os.environ))
    monkeypatch.setattr(proc, "_groups_below", pressed_again)
    with pytest.raises(KeyboardInterrupt):
        asyncio.run(command.stop())
    assert not command.running and not _alive("32.73")
    command.close()


def test_background_child_does_not_block_the_call(tmp_path):
    t0 = time.monotonic()
    r = _run("sleep 33.73 & echo started", tmp_path, timeout=20)
    assert time.monotonic() - t0 < 3
    assert r.code == 0 and r.output == "started" and r.left_running
    assert "아직 돌고 있다" in proc.report(r, "x", 20)
    os.killpg(r.left_running, 9)


def test_stdin_is_closed_so_a_waiting_command_ends(tmp_path):
    assert _run("cat; echo done", tmp_path, timeout=5).output == "done"


def test_output_in_another_encoding_and_progress_bars_stay_readable(tmp_path):
    (tmp_path / "legacy.txt").write_bytes("이름 = 서버\n".encode("cp949"))
    r = _run("echo 한글; cat legacy.txt; printf '10%%\\r50%%\\r100%%\\n'; printf '\\033[31mred\\033[0m\\n'", tmp_path)
    assert r.output == "한글\n이름 = 서버\n100%\nred"


def test_runaway_output_is_stopped(tmp_path, monkeypatch):
    monkeypatch.setattr(proc, "MAX_OUTPUT_BYTES", 200_000)
    r = _run("yes", tmp_path, timeout=30)
    assert r.code is None and r.reason == "output"
    assert proc.report(r, "yes", 30).startswith("오류:")


def test_report_puts_the_outcome_first(make_workspace):
    run = make_shell_tools(make_workspace())[0]
    assert run.invoke({"command": "echo out; echo err >&2; exit 3"}) == "exit_code=3\nout\nerr"
    assert run.invoke({"command": "true"}) == "exit_code=0\n(출력 없음)"


def test_editor_and_credential_prompts_do_not_hang(make_workspace):
    ws = make_workspace({"a.txt": "x"})
    out = make_shell_tools(ws)[0].invoke({"command": "git init -q . && git add a.txt && git -c user.name=a -c user.email=a@b.invalid commit; echo rc=$?", "timeout": 10})
    assert out.startswith("exit_code=0") and out.endswith("rc=1")   # an empty message aborts the commit instead of waiting for an editor


def test_projects_can_work_with_bare_repositories_but_nobody_is_led_into_one(make_workspace, monkeypatch):
    # What only looks like a bare repository can come with a clone, and its config names programs for git to start.
    run = make_shell_tools(make_workspace())[0]
    assert run.invoke({"command": "git init -q --bare r.git; git -C r.git rev-parse --is-bare-repository"}) == "exit_code=0\ntrue"
    assert "cannot use bare repository" in run.invoke({"command": "cd r.git && git log"})          # nobody is asked about this one
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", "user.name")
    env = _workspace_env(make_workspace())
    guarded = only_real_repositories(env)
    assert env["GIT_CONFIG_COUNT"] == "1" and guarded["GIT_CONFIG_COUNT"] == "5" and guarded["GIT_CONFIG_KEY_0"] == "user.name" and guarded["GIT_CONFIG_KEY_1"] == "safe.bareRepository"
    assert _readonly_env(make_workspace())["GIT_CONFIG_KEY_0"] == "safe.bareRepository"


@pytest.fixture
def with_bwrap(monkeypatch):
    """As on Linux with bubblewrap. It is not started, only its arguments are looked at."""
    monkeypatch.delenv("BH_SANDBOX", raising=False)
    monkeypatch.setattr(sandbox, "_seatbelt_works", lambda: False)
    monkeypatch.setattr(shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(sandbox, "_bwrap_refuses", lambda *apart: "")
    started = []

    async def record(self, text, argv, *rest):
        started.append(argv)
        return proc.Result(0, "")

    monkeypatch.setattr(proc.Jobs, "run", record)
    return started


@pytest.mark.parametrize("command, writes", [("lsof -nP -iTCP:3000 -sTCP:LISTEN", False), ("ps aux | grep uvicorn", False), ("git status", False), ("make", True)])
def test_commands_see_the_machine_under_bwrap(make_workspace, with_bwrap, command, writes):
    ws = make_workspace()
    make_shell_tools(ws)[0].invoke({"command": command})
    argv = " ".join(with_bwrap[0])
    assert "--ro-bind / /" in argv and "--unshare" not in argv and (f" --bind {ws.root} " in argv) is writes
    assert writes or " --bind " not in argv
    assert "--unshare-all" in sandbox.sealed_prefix(ws)         # the shell that runs anything without asking stays apart


@pytest.fixture
def bwrap_that(tmp_path, monkeypatch):
    """bwrap_that(refuses) -> one in PATH that takes its options as the real one does, runs the command, and refuses what a system does not allow."""
    monkeypatch.delenv("BH_SANDBOX", raising=False)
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
def test_a_bwrap_that_the_system_does_not_allow_stops_no_command(make_workspace, bwrap_that, refuses, inside, sealed):
    # As in a container, and on Ubuntu 24.04: it is installed, and may not make namespaces, or not all of them.
    bwrap_that(refuses)
    ws = make_workspace()
    assert "hi" in make_shell_tools(ws)[0].invoke({"command": "echo hi > a.txt && cat a.txt"}) and "a.txt" in make_shell_tools(ws)[0].invoke({"command": "ls"})
    assert bool(sandbox._bwrap_prefix(ws)) == inside and bool(sandbox.sealed_prefix(ws)) == sealed == sandbox.can_seal()
    assert sandbox.guard() == "bubblewrap" if inside else "허용하지 않는다: bwrap: No permissions" in sandbox.guard()


def test_workspace_in_the_temp_folder_is_not_hidden_by_the_new_one(with_bwrap):
    argv = sandbox._bwrap_prefix(SimpleNamespace(root=Path("/tmp/ws")))
    assert argv[argv.index("/tmp") + 1:][:3] == ["--bind", "/tmp/ws", "/tmp/ws"]


def test_commands_share_a_temp_folder_and_write_to_the_stores_of_package_managers(make_workspace, with_bwrap, home):
    (home / ".npm").mkdir()
    ws = make_workspace()
    first, second, looking = sandbox._bwrap_prefix(ws), sandbox._bwrap_prefix(ws), sandbox._bwrap_prefix(ws, writable=False)
    assert first == second and looking[looking.index("/tmp") - 1] == first[first.index("/tmp") - 1] and Path(first[first.index("/tmp") - 1]).is_dir()        # `pytest > /tmp/log` and then `tail /tmp/log`
    assert " ".join(["--bind", str(home / ".npm")]) in " ".join(first) and ".gradle" not in " ".join(first)
    assert "~/.npm" in load_project(ws.root).environment and "/tmp" in load_project(ws.root).environment


def test_a_command_under_bwrap_has_what_it_needs_outside_the_workspace(tmp_path, with_bwrap, monkeypatch):
    repo, env = (tmp_path / "shop").resolve(), (tmp_path / "conda").resolve()
    (repo / "packages/web").mkdir(parents=True)
    env.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    for name, value in {"CONDA_PREFIX": str(env), "TMPDIR": "/scratch/me", "SSH_AUTH_SOCK": "/tmp/ssh-x/agent.1"}.items():
        monkeypatch.setenv(name, value)
    argv = sandbox._bwrap_prefix(Workspace(repo / "packages/web"))
    said = " ".join(argv)
    assert f"--bind {repo / '.git'} " in said and f"--bind {env} " in said and "--setenv TMPDIR /tmp" in said and "--ro-bind-try /tmp/ssh-x" in said
    assert "--new-session" not in argv          # what a command leaves running would leave the group koda watches
    shutil.rmtree(sandbox._shared_tmp())        # by the system, after days
    assert Path(sandbox._bwrap_prefix(Workspace(repo))[argv.index("/tmp") - 1]).is_dir() or Path(sandbox._shared_tmp()).is_dir()


def test_nothing_is_said_about_places_where_everything_can_be_written(make_workspace, monkeypatch):
    monkeypatch.setattr(sandbox, "_has_bwrap", lambda: False)
    assert "쓸 수 있는 곳" not in load_project(make_workspace().root).environment


def test_what_nobody_was_asked_about_does_not_reach_keys_and_histories(make_workspace, with_bwrap, home):
    # However it comes to their names: an interpreter can put them together.
    (home / ".ssh").mkdir()
    (home / ".netrc").write_text("machine x login y password z\n")
    (home / ".aws").symlink_to(home / "gone")          # a link that leads nowhere is no place to mount anything
    ws = make_workspace()
    in_tmp = home.resolve().is_relative_to("/tmp")          # as on Linux, see the next test
    for argv, covers in ((sandbox._bwrap_prefix(ws, writable=False), not in_tmp), (sandbox.sealed_prefix(ws), True)):
        said = " ".join(argv)
        assert (f"--tmpfs {home.resolve()}/.ssh " in said) is covers and (f"--ro-bind /dev/null {home.resolve()}/.netrc " in said) is covers and "gone" not in said
    assert ".netrc" not in " ".join(sandbox._bwrap_prefix(ws))         # somebody has agreed to these


def test_what_is_private_is_covered_only_where_that_is_possible(make_workspace, with_bwrap, home, monkeypatch):
    (home / ".bash_history").symlink_to("/dev/null")        # no secret, and every command needs what it leads to
    ws = make_workspace()
    assert not sandbox._private_places(ws)
    # koda's own /tmp is read-only for these commands. It hides a home folder below /tmp, as many a container has one, and takes no mount for it.
    monkeypatch.setattr(sandbox, "_private_places", lambda ws: [Path("/tmp/home/.koda")])
    assert "/tmp/home/.koda" not in sandbox._bwrap_prefix(ws, writable=False) and "/tmp/home/.koda" in sandbox.sealed_prefix(ws)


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
        assert shell.invoke({"command": "cat a.txt 2>/dev/null"}) == "exit_code=0\none"        # it only looks, so nobody is asked and nothing can be written
        assert shell.invoke({"command": "echo two > a.txt && echo kept > /tmp/run.log && touch ~/.npm/x"}).startswith("exit_code=0")
        assert shell.invoke({"command": "cat a.txt /tmp/run.log"}) == "exit_code=0\ntwo\nkept" and (Path(home) / ".npm/x").exists()
        assert "Read-only file system" in shell.invoke({"command": "touch /usr/koda-was-here"})
        for prefix in (sandbox.readonly_prefix(ws), sandbox.sealed_prefix(ws)):
            told = lambda command: subprocess.run([*prefix, "bash", "-c", command], capture_output=True, text=True, cwd=work, stdin=subprocess.DEVNULL)
            assert told("cat a.txt").stdout == "two\n" and told("touch b.txt").returncode and "the key" not in told(f"cat {home}/.ssh/id").stdout


@pytest.mark.skipif(sys.platform != "darwin", reason="seatbelt is macOS only")
def test_keys_and_histories_are_closed_on_macos_too(make_workspace, home):
    if not _seatbelt_works():
        pytest.skip("already inside a sandbox")
    (home / ".ssh").mkdir()
    (home / ".ssh" / "id").write_text("made up")
    (home / "notes.txt").write_text("seen")
    prefix = sandbox.sealed_prefix(make_workspace())
    seen, closed = (subprocess.run([*prefix, "/bin/cat", str(home / name)], capture_output=True, text=True) for name in ("notes.txt", ".ssh/id"))
    assert seen.stdout == "seen" and closed.returncode and not closed.stdout


@pytest.mark.skipif(sys.platform != "darwin", reason="seatbelt is macOS only")
def test_readonly_shell_cannot_write_on_macos(make_workspace):
    if not _seatbelt_works():
        pytest.skip("already inside a sandbox")
    ws = make_workspace({"keep.txt": "data"})
    run = make_readonly_shell_tools(ws)[0]
    out = run.invoke({"command": "echo x > new.txt; rm keep.txt; echo y >> keep.txt; cat keep.txt"})
    assert (ws.root / "keep.txt").read_text() == "data" and not (ws.root / "new.txt").exists()
    assert "Operation not permitted" in out and out.rstrip().endswith("data")
    assert "exit_code=0" in run.invoke({"command": "cat keep.txt > /dev/null && sort keep.txt | head -1"})


@pytest.mark.skipif(sys.platform != "darwin", reason="seatbelt is macOS only")
def test_an_explorer_s_command_reaches_nothing_but_files(make_workspace):
    if not _seatbelt_works():
        pytest.skip("already inside a sandbox")
    run = make_readonly_shell_tools(make_workspace({"a.txt": "data"}))[0]
    other = subprocess.Popen(["sleep", "33.71"])
    try:
        with socket.create_server(("127.0.0.1", 0)) as server:
            port = server.getsockname()[1]
            connect = f"python3 -c \"import socket; socket.create_connection(('127.0.0.1', {port}), 2); print('connec' + 'ted')\""
            assert "connected" not in (out := run.invoke({"command": connect})) and "네트워크" in out.splitlines()[-1]
            assert "not permitted" in run.invoke({"command": f"kill -CONT {other.pid}"})
    finally:
        other.kill()
        other.wait()
    assert "네트워크" not in run.invoke({"command": "grep nothing a.txt"})        # reads only, so it is not shut off, and its 1 means what it says
    assert run.invoke({"command": "sleep 5 & kill $!; wait $! 2>/dev/null; python3 -c 'print(6 * 7)'"}).endswith("42")


@pytest.mark.skipif(not shutil.which("perl"), reason="needs perl to start a group of its own")
def test_a_program_in_a_group_of_its_own_is_stopped_too(tmp_path):
    # What GNU timeout does: `timeout 600 pytest | tail` would otherwise go on after koda gave up on it.
    script = tmp_path / "own_group.pl"
    script.write_text("setpgrp(0, 0); $SIG{TERM} = sub { open(F, '>', $ARGV[0]); close F; exit }; sleep 43 for 1..9;")
    t0 = time.monotonic()
    result = asyncio.run(proc.run(["bash", "-c", f"perl {script} {tmp_path}/asked | cat"], tmp_path, dict(os.environ), 1))
    assert result.reason == "timeout" and time.monotonic() - t0 < 4
    assert (tmp_path / "asked").exists()                    # it was asked before it was killed
    assert not subprocess.run(["pgrep", "-f", "own_grou[p].pl"], capture_output=True).stdout


def test_output_that_is_dropped_is_mentioned(tmp_path, monkeypatch):
    monkeypatch.setattr(proc, "MAX_OUTPUT_BYTES", 1024 * 1024)
    result = asyncio.run(proc.run(["bash", "-c", "head -c 3000000 /dev/zero | tr '\\0' x"], tmp_path, dict(os.environ), 20))
    assert "앞부분은 빼고" in result.output or result.reason == "output"


_KODA = """
import asyncio, os, signal, sys, threading, time
from pathlib import Path
from koda import proc
from koda.tools.shell import shell_argv
how, here, env, jobs = sys.argv[1], Path(sys.argv[2]), dict(os.environ), proc.Jobs(Path(sys.argv[2]) / "book")
jobs.start("a server that does not listen", shell_argv("sleep 46.41 & trap '' TERM; sleep 46.42; sleep 46.42"), here, env)
if how == "exit":
    time.sleep(0.4)
else:
    threading.Timer(0.6, os.kill, (os.getpid(), getattr(signal, how))).start()
    asyncio.run(proc.run(shell_argv("sleep 46.43"), here, env, 30))
"""


def _python(code, *args, **kw):
    return subprocess.run([sys.executable, "-c", code, *args], env={**os.environ, "PYTHONPATH": str(Path(proc.__file__).parents[1])}, capture_output=True, text=True, timeout=60, **kw)


@pytest.mark.parametrize("how, code", [("exit", 0), ("SIGTERM", -signal.SIGTERM), ("SIGHUP", -signal.SIGHUP)])
def test_everything_ends_with_koda(tmp_path, how, code):
    # A closed terminal sends SIGHUP, and Python runs no exit handlers then.
    r = _python(_KODA, how, str(tmp_path))
    assert r.returncode == code, r.stderr
    assert not _alive("46.4") and not list((tmp_path / "book").iterdir())


def test_what_a_killed_koda_has_left_is_named_at_the_next_start(tmp_path):
    root, book = tmp_path.resolve(), tmp_path.resolve() / "book"
    r = _python(_KODA, "SIGKILL", str(root))
    assert r.returncode == -signal.SIGKILL
    [(group, text, ports)] = proc.survivors(book, root)
    try:
        assert text == "a server that does not listen" and ports == set() and not proc.survivors(book, root / "elsewhere")
    finally:
        os.killpg(group, signal.SIGKILL)
    deadline = time.monotonic() + 5
    while proc.survivors(book, root) and time.monotonic() < deadline:
        time.sleep(0.05)
    assert not list(book.iterdir())


@pytest.mark.parametrize("note", ['{"1": "npm', "[1, 2]", "3", '{"abc": "x"}', '{"1": 5}', "", '{"1": "somebody else\'s"}'])
def test_an_odd_note_ends_no_start(tmp_path, note):
    (tmp_path / "book/4999999").mkdir(parents=True)
    (tmp_path / "book/4999999/a.json").write_text(note)
    (tmp_path / "book" / ("9" * 30)).mkdir()
    assert proc.survivors(tmp_path / "book", tmp_path) == [] and [f.name for f in (tmp_path / "book").iterdir()] == ["9" * 30]


def test_the_servers_of_a_koda_in_another_window_are_none_that_were_left(tmp_path):
    server = subprocess.Popen(["sleep", "46.44"], cwd=tmp_path, start_new_session=True)
    try:
        for koda in (os.getpid(), 4999999):
            (tmp_path / "book" / str(koda)).mkdir(parents=True)
            (tmp_path / "book" / str(koda) / "a.json").write_text(f'{{"{server.pid}": "npm run dev"}}')
        root = tmp_path.resolve()
        assert proc.survivors(root / "book", root) == [(server.pid, "npm run dev", set())]          # once: the other one is at work
        assert len(list((root / "book").iterdir())) == 2
    finally:
        server.terminate()
        server.wait()


def test_under_nohup_a_hang_up_stays_ignored():
    r = _python("import signal, koda.proc; print(signal.getsignal(signal.SIGHUP) == signal.SIG_IGN)", preexec_fn=lambda: signal.signal(signal.SIGHUP, signal.SIG_IGN))
    assert r.stdout == "True\n"


# --- jobs ---

@pytest.fixture
def shell(make_workspace):
    ws, jobs = make_workspace({"a.txt": "x"}), proc.Jobs()
    tools = {t.name: t for t in make_shell_tools(ws, jobs)}

    def use(*steps):
        """The calls of one turn: (tool, arguments) or a number of seconds to wait."""
        async def main():
            out = []
            for s in steps:
                out.append(await asyncio.sleep(s) if isinstance(s, (int, float)) else await tools[s[0]].ainvoke(s[1]))
            return out
        return asyncio.run(main())

    yield use, jobs, ws
    for j in jobs.running():
        os.killpg(j.command.pid, 9)


def test_slow_command_goes_on_and_gives_its_result_later(shell):
    use, jobs, ws = shell
    first, waited = use(("run_command", {"command": "echo start; sleep 1.6; echo end; exit 3", "timeout": 1}), ("job", {"action": "wait", "seconds": 10}))
    assert first.startswith("아직 실행 중이다(작업 1") and "start" in first and "다시 실행하지 마라" in first
    assert waited.startswith('exit_code=3\n[작업 1: "echo start; sleep 1.6; echo end; exit 3"]') and waited.endswith("start\nend")
    assert not jobs.all() and not (ws.root / ".koda").exists()


def test_job_outlives_the_turn_that_started_it(shell):
    use, jobs, _ = shell
    use(("run_command", {"command": "sleep 1.5; echo later", "timeout": 1}))
    assert use(("job", {"action": "wait"}))[0].endswith("later")


def test_server_in_the_background(shell):
    use, jobs, _ = shell
    started, listed, _, read, stopped = use(("run_command", {"command": "echo ready; sleep 37.31", "background": True}), ("job", {"action": "list"}), 0.3, ("job", {"action": "read"}), ("job", {"action": "stop", "id": 1}))
    assert "작업 1" in started and "실행 중" in listed and "ready" in read and "멈췄다" in stopped
    assert not _alive("37.31") and not jobs.all()


def test_the_ports_of_the_servers_a_session_has_started_are_known(shell):
    use, jobs, _ = shell
    server = "python3 -c \"import socket, time; s = socket.socket(); s.bind(('127.0.0.1', 0)); s.listen(); print('at', s.getsockname()[1], flush=True); time.sleep(20)\""
    out = use(("run_command", {"command": server, "background": True}), ("run_command", {"command": f"{server} > left.txt & sleep 1; cat left.txt"}), 0.5, ("job", {"action": "read"}))
    assert jobs.ports() == {re.search(r"at (\d+)", text)[1] for text in (out[1], out[3])}
    asyncio.run(jobs.end())
    assert jobs.ports() == set()


def test_the_servers_of_a_folder_are_known_whoever_started_them(tmp_path, monkeypatch):
    # The user runs the back end in a terminal of their own, and wants the page of the front end looked at.
    code = "import socket, sys; s = socket.socket(); s.bind(('127.0.0.1', 0)); s.listen(); print(s.getsockname()[1], flush=True); sys.stdin.read()"
    folder = (tmp_path / "my project").resolve()
    places = [folder / "server", folder, tmp_path]
    places[0].mkdir(parents=True)
    servers = [subprocess.Popen([sys.executable, "-c", code], cwd=p, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True) for p in places]
    try:
        ports = [s.stdout.readline().strip() for s in servers]
        assert proc.servers_in(folder) == set(ports[:2]) and set(ports) <= proc.servers_in(tmp_path.resolve())
        monkeypatch.setattr(Path, "home", lambda: folder / "me")
        assert proc.servers_in(folder) == set()         # every program may be at work there
    finally:
        for s in servers:
            s.communicate()


def test_stopping_a_job_ends_what_its_shell_has_left_behind(shell):
    use, jobs, _ = shell
    out = use(("run_command", {"command": "sleep 47.51 & echo up", "background": True}), 0.4, ("job", {"action": "stop"}))
    assert "멈췄다" in out[2] and not _alive("47.51")


def test_wrong_number_names_the_jobs_there_are(shell):
    use, jobs, _ = shell
    assert "없음" in use(("job", {"action": "read", "id": 7}))[0] and use(("job", {"action": "list"}))[0] == "(뒤에서 도는 작업이 없다)"


def test_stopping_the_turn_ends_slow_commands_but_no_servers(shell):
    use, jobs, _ = shell
    use(("run_command", {"command": "sleep 38.32", "timeout": 1}), ("run_command", {"command": "sleep 39.33", "background": True}), ("run_command", {"command": "sleep 39.34", "timeout": 1}))
    jobs.all()[-1].given_up = True          # in a turn before, whose answer says that it goes on
    jobs.let_go()
    asyncio.run(jobs.stop_slow())
    assert not _alive("38.32") and _alive("39.33") and _alive("39.34") and len(jobs.running()) == 2


def test_what_koda_has_given_up_on_goes_on_only_when_the_user_knows(shell):
    use, jobs, _ = shell
    use(("run_command", {"command": "sleep 38.35", "timeout": 1}))
    jobs.all()[0].given_up = True
    asyncio.run(jobs.stop_slow(answered=True))      # the answer is there, only its check was stopped
    assert _alive("38.35")
    asyncio.run(jobs.stop_slow())                   # the agent was still at work
    assert not _alive("38.35") and not jobs.all()


PORT = "import socket, time; s = socket.create_server(('127.0.0.1', 0)); time.sleep(%s)"
LISTENS = PORT.replace("time.sleep", "print('listening on port', s.getsockname()[1]); time.sleep")


def test_a_server_that_was_not_announced_is_no_slow_command(shell):
    # It takes connections and says where. A script that writes to a server names an address too, and one that drives a browser has a port open.
    use, jobs, _ = shell
    use(("run_command", {"command": f'python3 -c "{LISTENS % 38.52}" | cat', "timeout": 1}), ("run_command", {"command": "echo posting to http://localhost:9200; sleep 38.53", "timeout": 1}),
        ("run_command", {"command": f'python3 -c "{PORT % 38.54}"', "timeout": 1}))
    asyncio.run(jobs.stop_slow())
    assert ["38.52" in j.text for j in jobs.running()] == [True] and not _alive("38.53")


def test_a_server_in_a_container_is_one_too(shell, monkeypatch):
    # The daemon has the port of `docker compose up`, not the command.
    use, jobs, _ = shell
    use(("run_command", {"command": "echo 'web-1 | listening on http://localhost:3000'; sleep 38.55; true", "timeout": 1}), ("run_command", {"command": "echo pulling; sleep 38.56; true", "timeout": 1}),
        ("run_command", {"command": "docker() { echo 'listening on port 3000'; sleep 38.57; }; docker compose exec web npm test", "timeout": 1}))        # the tests of the app name its address too
    real = proc._processes
    monkeypatch.setattr(proc, "_processes", lambda: ((*row[:4], row[4].replace("sleep", "docker")) for row in real()))
    assert [j.runs_on() for j in jobs.all()] == [True, False, False]


def test_what_says_where_a_server_listens():
    says = re.compile(proc._AT_PORT.replace("{port}", "3000"))
    for text in ("Server running on port 3000", "Local: http://localhost:3000/", "Server is up on port 3000", "3000 번 포트에서 대기 중", "서버가 3000번 포트에서 실행 중입니다", "3000포트", "포트 번호: 3000", "서버 실행: localhost:3000"):
        assert says.search(text), text
    for text in ("3000 rows", "port=3000, url='tcp://127.0.0.1:3000'", "Server running on port 30001", "포트 13000", "13000번 포트", "step:3000"):       # what a script prints that has the port open for itself
        assert not says.search(text), text


def test_processes_of_linux_without_ps(tmp_path, monkeypatch):
    for pid, stat in {70: "70 (bash) S 1 70 70 0 -1 4194560 9 0 0 0 0 0 0 0 20 0 1 0 5 1 1", 77: "77 (node (vite) 1) R 70 76 70 0 -1 4194560 9 9 0 0 250 50 7 7 20 0 11 0 6 1 1", 90: "90 (sshd) S 1 90 90 0 -1 0 0 0 0 0 1 1 0 0 20 0 1 0 5 1 1"}.items():
        (tmp_path / str(pid)).mkdir()
        (tmp_path / str(pid) / "stat").write_text(stat)
    (tmp_path / "78").mkdir()               # it has just ended
    monkeypatch.setattr(proc, "_PROC", tmp_path)
    assert proc._family(70) == {70: (70, 0.0, "bash"), 77: (76, 300 / os.sysconf("SC_CLK_TCK"), "node (vite) 1")}


def test_listening_sockets_of_linux(tmp_path, monkeypatch):
    (tmp_path / "net").mkdir()
    head = "  sl  local_address rem_address   st tx_queue rx_queue tr tm->when retrnsmt   uid  timeout inode\n"
    (tmp_path / "net/tcp").write_text(head + "   0: 0100007F:1F90 00000000:0000 0A 00000000:00000000 00:00000000 00000000  1000        0 4711 1\n   1: 0100007F:1F90 0100007F:9999 01 00000000:00000000 00:00000000 00000000  1000        0 4712 1\n")
    (tmp_path / "77/fd").mkdir(parents=True)
    (tmp_path / "77/fd/3").symlink_to("socket:[4712]")
    monkeypatch.setattr(proc, "_PROC", tmp_path)
    monkeypatch.setattr(proc, "_family", lambda *pids: {76: (76, 0.0), 77: (76, 0.0)})
    assert not proc._listens(76)            # it only talks to a server
    (tmp_path / "77/fd/4").symlink_to("socket:[4711]")
    assert proc._listens(76) == {"8080"}


@pytest.mark.parametrize("command, background, wanted, runs_on", [
    ("sleep 37.71", False, True, False), ("sleep 37.72", True, False, True),
    ("make build && sleep 37.73", True, False, True),                        # a build, and then a server
    ("sleep 37.74; make test", True, True, False), ("sleep 37.77; pytest -q | tee log", True, True, False), ("npm run test:watch; sleep 37.78", True, False, True),
    (f'python3 -c "{LISTENS % 37.75}"', False, True, True), (f'python3 -c "{LISTENS % 37.76}"; make test', False, True, False), (f'python3 -c "{PORT % 37.79}"', False, True, False),
])
def test_whose_result_an_answer_waits_for(shell, command, background, wanted, runs_on):
    use, jobs, _ = shell
    use(("run_command", {"command": command, **({"background": True} if background else {"timeout": 1})}))
    [job] = jobs.all()
    assert (job.wanted, job.runs_on()) == (wanted, runs_on) and len(jobs.busy()) == wanted
    job.given_up = True
    assert not job.wanted and [end for _, end in jobs.busy()] == [None] * wanted       # in the turn that waited for it, it still counts
    jobs.let_go()
    assert all(end for _, end in jobs.busy())


def test_what_was_meant_to_run_on_is_work_when_the_agent_has_read_how_it_ended(shell):
    use, jobs, _ = shell
    background = lambda command: ("run_command", {"command": command, "background": True})
    use(background("sleep 0.3"), ("job", {"action": "wait"}))
    [(start, end)] = jobs.busy()
    assert 0.2 < end - start < 3
    use(background("trap 'exit 0' TERM; while true; do sleep 0.1; done"), 0.3, ("job", {"action": "stop"}), background("sleep 0.2"), 0.5)
    assert len(jobs.busy()) == 1        # a server that was told to stop, and one that ended without a word
    use(background("sleep 0.6"))
    jobs.let_go()                       # the next turn begins
    use(("job", {"action": "wait", "id": 4}))
    assert len(jobs.busy()) == 1
    use(background("sleep 0.2; exit 1"), ("job", {"action": "wait", "id": 5}))
    assert len(jobs.busy()) == 1        # a server that has crashed looks like this


@pytest.mark.parametrize("command, comes_back_after", [
    ("sleep 0.6", 0.6),                                                     # it has ended
    ("echo http://127.0.0.1:8000/; sleep 36.61", 0.5),                      # a server
    ("sleep 36.62", 1.5),                                                   # stands still
    ("end=$((SECONDS + 3)); while [ $SECONDS -lt $end ]; do :; done", 2.0),  # computes, longer than a quiet one may stand still
    ("for i in $(seq 30); do echo $i; sleep 0.1; done", 2.8),               # prints
])
def test_waiting_as_long_as_it_makes_sense(shell, monkeypatch, command, comes_back_after):
    monkeypatch.setattr(proc, "_LOOK_S", 0.2)
    monkeypatch.setattr(proc, "_STILL_S", 1.5)
    monkeypatch.setattr(proc, "_STILL_SERVER_S", 0.5)
    use, jobs, _ = shell
    use(("run_command", {"command": command, "background": True}))
    start = time.monotonic()
    asyncio.run(jobs.all()[0].command.settled(20, patience=lambda: 0.5 if "http" in command else 1.5))
    assert comes_back_after - 0.3 <= time.monotonic() - start < comes_back_after + 2.5


def test_waiting_ends_when_there_is_something_else_to_do(shell, monkeypatch):
    monkeypatch.setattr(proc, "_LOOK_S", 0.1)
    use, jobs, _ = shell
    use(("run_command", {"command": "sleep 36.63", "background": True}))
    looks = iter([False, False, True])
    start = time.monotonic()
    asyncio.run(jobs.all()[0].command.settled(20, lambda: next(looks)))
    assert time.monotonic() - start < 3


def test_newest_output_of_a_job_that_never_stops_printing(shell, monkeypatch):
    monkeypatch.setattr(proc, "MAX_OUTPUT_BYTES", 50)
    monkeypatch.setattr(proc, "_READ_BYTES", 50)
    use, jobs, _ = shell
    out = use(("run_command", {"command": "seq 1 500; sleep 36.64", "background": True}), 0.4, ("job", {"action": "read"}), ("job", {"action": "wait", "seconds": 1}))
    assert out[2].endswith("499\n500") and "앞부분은 빼고" in out[2] and "실행 중" in out[3]


def test_log_of_a_program_that_prints_for_days_does_not_fill_the_disk(shell, monkeypatch):
    monkeypatch.setattr(proc, "_LOG_BYTES", 20_000)
    monkeypatch.setattr(proc, "_READ_BYTES", 2000)
    monkeypatch.setattr(proc, "_LOG_LOOK_S", 0.05)
    use, jobs, _ = shell
    use(("run_command", {"command": "i=0; while [ $i -lt 20000 ]; do echo line $i; i=$((i+1)); done; echo last; sleep 36.66", "background": True}), 2.5)
    command = jobs.all()[0].command
    assert command._size() < 60_000 and command.trimmed and command.output().endswith("last") and "앞부분은 빼고" in command.output()


def test_python_prints_at_once_although_nobody_looks(shell):
    use, _, _ = shell
    out = use(("run_command", {"command": "python3 -c \"import time; print('first'); time.sleep(36.65)\"", "background": True}), 0.8, ("job", {"action": "read"}))
    assert "first" in out[2]


def test_a_test_run_in_the_background_is_still_waited_for(shell):
    use, jobs, _ = shell
    use(("run_command", {"command": "python3 -m pytest --version", "background": True}), ("run_command", {"command": "sleep 1; make test", "background": True}), ("run_command", {"command": "npm run dev", "background": True}))
    assert [j.wanted for j in jobs.all()] == [False, True, False]


def test_there_is_a_limit_of_jobs(shell, monkeypatch):
    use, jobs, _ = shell
    monkeypatch.setattr(proc, "MAX_JOBS", 1)
    assert "이미 1개다" in use(("run_command", {"command": "sleep 40.34", "background": True}), ("run_command", {"command": "sleep 40.34", "background": True}))[1]
    assert use(("run_command", {"command": "sleep 41.35", "timeout": 1}))[0].startswith("오류: 시간 초과") and not _alive("41.35")
