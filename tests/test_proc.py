"""Commands and jobs: what they print, how long they go on, and that nothing is left of them. The sandbox around them is in test_sandbox.py."""
from __future__ import annotations

import asyncio
import os
import random
import re
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

from koda import proc
from koda.tools.shell import make_shell_tools


def _run(command, folder, seconds=10.0):
    return asyncio.run(proc.Jobs().run(command, ["bash", "-c", command], folder, dict(os.environ), seconds, stop=True))


def _alive(marker: str) -> bool:
    return bool(os.popen(f"pgrep -f '[s]leep {marker}'").read().strip())


def test_timeout_returns_partial_output_and_leaves_no_process(tmp_path):
    t0 = time.monotonic()
    r = _run("echo before; sleep 31.71 & sleep 31.71", tmp_path, 1)
    assert time.monotonic() - t0 < 5
    assert r.stopped and r.code is None and r.output == "before"
    assert not _alive("31.71")


def test_cancelling_the_turn_stops_the_command(tmp_path):
    async def main():
        task = asyncio.create_task(proc.Jobs().run("x", ["bash", "-c", "sleep 32.72 | cat"], tmp_path, dict(os.environ), 60))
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

    command = proc.Command("x", ["bash", "-c", "sleep 32.73 | cat"], tmp_path, dict(os.environ))
    monkeypatch.setattr(proc, "_groups_below", pressed_again)
    with pytest.raises(KeyboardInterrupt):
        asyncio.run(command.stop())
    assert not command.running and not _alive("32.73")
    command.close()


def test_background_child_does_not_block_the_call(tmp_path):
    t0 = time.monotonic()
    r = _run("sleep 33.73 & echo started", tmp_path, 20)
    assert time.monotonic() - t0 < 3
    assert r.code == 0 and r.output == "started" and r.left_running
    os.killpg(r.left_running, 9)


def test_stdin_is_closed_so_a_waiting_command_ends(tmp_path):
    assert _run("cat; echo done", tmp_path, 5).output == "done"


def test_output_in_another_encoding_and_progress_bars_stay_readable(tmp_path):
    (tmp_path / "legacy.txt").write_bytes("이름 = 서버\n".encode("cp949"))
    r = _run("echo 한글; cat legacy.txt; printf '10%%\\r50%%\\r100%%\\n'; printf '\\033[31mred\\033[0m\\n'", tmp_path)
    assert r.output == "한글\n이름 = 서버\n100%\nred"


def test_a_command_that_prints_without_end_is_stopped(tmp_path, monkeypatch):
    monkeypatch.setattr(proc.Command, "LOG_BYTES", 200_000)
    monkeypatch.setattr(proc, "_READ_BYTES", 2000)
    began = time.monotonic()
    r = _run("yes", tmp_path)
    assert r.stopped and r.flooded and time.monotonic() - began < 5 and "its beginning was left out" in r.output and len(r.output) < 3000


@pytest.mark.skipif(not shutil.which("perl"), reason="needs perl to start a group of its own")
def test_a_program_in_a_group_of_its_own_is_stopped_too(tmp_path):
    # What GNU timeout does: `timeout 600 pytest | tail` would otherwise go on after koda gave up on it.
    script = tmp_path / "own_group.pl"
    script.write_text("setpgrp(0, 0); $SIG{TERM} = sub { open(F, '>', $ARGV[0]); close F; exit }; sleep 43 for 1..9;")
    t0 = time.monotonic()
    assert _run(f"perl {script} {tmp_path}/asked | cat", tmp_path, 1).stopped and time.monotonic() - t0 < 4
    assert (tmp_path / "asked").exists()                    # it was asked before it was killed
    assert not subprocess.run(["pgrep", "-f", "own_grou[p].pl"], capture_output=True).stdout


_KODA = """
import asyncio, os, signal, sys, threading, time
from pathlib import Path
from koda import proc
proc.clean_up_at_exit()
how, here, long, env, jobs = sys.argv[1], Path(sys.argv[2]), sys.argv[3], dict(os.environ), proc.Jobs()
jobs.start("server", ["bash", "-c", f"sleep {long} & trap '' TERM; sleep {long}; sleep {long}"], here, env)
print(proc._logs, flush=True)
if how == "exit":
    time.sleep(0.4)
else:
    threading.Timer(0.6, os.kill, (os.getpid(), getattr(signal, how))).start()
    asyncio.run(jobs.run("slow", ["bash", "-c", f"sleep {long}"], here, env, 30))
"""


def _python(code, *args, **kw):
    return subprocess.run([sys.executable, "-c", code, *args], env={**os.environ, "PYTHONPATH": str(Path(proc.__file__).parents[1])}, capture_output=True, text=True, timeout=60, **kw)


@pytest.mark.parametrize("how, code", [("exit", 0), ("SIGTERM", -signal.SIGTERM), ("SIGHUP", -signal.SIGHUP)])
def test_everything_ends_with_koda(tmp_path, how, code):
    # A closed terminal sends SIGHUP, and Python runs no exit handlers then.
    long = f"{46 + random.random():.6f}"        # other test runs on this machine have their own
    r = _python(_KODA, how, str(tmp_path), long)
    assert r.returncode == code, r.stderr
    assert not _alive(long) and not Path(r.stdout.strip()).exists()


def test_under_nohup_a_hang_up_stays_ignored():
    r = _python("import signal; from koda import proc; proc.clean_up_at_exit(); print(signal.getsignal(signal.SIGHUP) == signal.SIG_IGN)", preexec_fn=lambda: signal.signal(signal.SIGHUP, signal.SIG_IGN))
    assert r.stdout == "True\n"


# --- jobs ---

@pytest.fixture
def shell(make_workspace):
    ws, jobs = make_workspace({"a.txt": "x"}), proc.Jobs()
    tools = {t.name: t for t in make_shell_tools(ws, jobs)}
    for t in tools.values():
        t.handle_tool_error = True          # as in agent/calls.py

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
    assert first.startswith("Still running (job 1, after 1 s)") and "start" in first
    assert waited.startswith('exit_code=3\n[job 1: "echo start; sleep 1.6; echo end; exit 3"]') and waited.endswith("start\nend")
    assert not jobs.all() and not (ws.root / ".koda").exists()


def test_job_outlives_the_turn_that_started_it(shell):
    use, jobs, _ = shell
    use(("run_command", {"command": "sleep 1.5; echo later", "timeout": 1}))
    assert use(("job", {"action": "wait"}))[0].endswith("later")


def test_server_in_the_background(shell):
    use, jobs, _ = shell
    started, listed, _, read, stopped = use(("run_command", {"command": "echo ready; sleep 37.31", "background": True}), ("job", {"action": "list"}), 0.3, ("job", {"action": "read"}), ("job", {"action": "stop", "id": 1}))
    assert "job 1 (PID=" in started and "job 1 · running · " in listed and read.endswith("ready") and "Stopped: job 1" in stopped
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
    assert "Stopped: job 1" in out[2] and not _alive("47.51")


def test_wrong_number_names_the_jobs_there_are(shell):
    use, jobs, _ = shell
    assert "id=7" in use(("job", {"action": "read", "id": 7}))[0] and use(("job", {"action": "list"}))[0] == "(no jobs in the background)"


def test_stopping_the_turn_ends_slow_commands_but_nothing_that_may_run_on(shell):
    use, jobs, _ = shell
    use(("run_command", {"command": "sleep 38.32", "timeout": 1}), ("run_command", {"command": "sleep 39.33", "background": True}))
    asyncio.run(jobs.stop_slow())
    assert not _alive("38.32") and _alive("39.33") and len(jobs.all()) == 1


def test_what_the_agent_lets_run_on_is_in_the_background_from_then_on(shell):
    use, jobs, _ = shell
    use(("run_command", {"command": "sleep 38.35", "timeout": 1}))
    assert jobs.all()[0].wanted
    jobs.give_up()
    asyncio.run(jobs.stop_slow())
    assert not jobs.all()[0].wanted and _alive("38.35")


def test_processes_of_linux_without_ps(tmp_path, monkeypatch):
    for pid, stat in {70: "70 (bash) S 1 70 70 0 -1 4194560 9 0 0 0 0 0 0 0 20 0 1 0 5 1 1", 77: "77 (node (vite) 1) R 70 76 70 0 -1 4194560 9 9 0 0 250 50 7 7 20 0 11 0 6 1 1", 90: "90 (sshd) S 1 90 90 0 -1 0 0 0 0 0 1 1 0 0 20 0 1 0 5 1 1"}.items():
        (tmp_path / str(pid)).mkdir()
        (tmp_path / str(pid) / "stat").write_text(stat)
    (tmp_path / "78").mkdir()               # it has just ended
    monkeypatch.setattr(proc, "_PROC", tmp_path)
    assert proc._family(70) == {70: 70, 77: 76}


def test_listening_sockets_of_linux(tmp_path, monkeypatch):
    (tmp_path / "net").mkdir()
    head = "  sl  local_address rem_address   st tx_queue rx_queue tr tm->when retrnsmt   uid  timeout inode\n"
    (tmp_path / "net/tcp").write_text(head + "   0: 0100007F:1F90 00000000:0000 0A 00000000:00000000 00:00000000 00000000  1000        0 4711 1\n   1: 0100007F:1F90 0100007F:9999 01 00000000:00000000 00:00000000 00000000  1000        0 4712 1\n")
    (tmp_path / "77/fd").mkdir(parents=True)
    (tmp_path / "77/fd/3").symlink_to("socket:[4712]")
    monkeypatch.setattr(proc, "_PROC", tmp_path)
    monkeypatch.setattr(proc, "_family", lambda *pids: {76: 76, 77: 76})
    assert not proc._listens(76)            # it only talks to a server
    (tmp_path / "77/fd/4").symlink_to("socket:[4711]")
    assert proc._listens(76) == {"8080"}


@pytest.mark.parametrize("command, background, wanted", [("sleep 37.71", False, True), ("sleep 37.72", True, False), ("make build && sleep 37.73", True, False)])
def test_whose_result_an_answer_waits_for(shell, command, background, wanted):
    use, jobs, _ = shell
    use(("run_command", {"command": command, **({"background": True} if background else {"timeout": 1})}))
    [job] = jobs.all()
    assert job.wanted == wanted
    jobs.give_up()
    assert not job.wanted


def test_newest_output_of_a_job_that_never_stops_printing(shell, monkeypatch):
    monkeypatch.setattr(proc, "_READ_BYTES", 50)
    use, jobs, _ = shell
    out = use(("run_command", {"command": "seq 1 500; sleep 36.64", "background": True}), 0.4, ("job", {"action": "read"}), ("job", {"action": "wait", "seconds": 1}))
    assert out[2].endswith("499\n500") and "its beginning was left out" in out[2] and "job 1 · running · " in out[3]


def test_log_of_a_program_that_prints_for_days_does_not_fill_the_disk(shell, monkeypatch):
    monkeypatch.setattr(proc.Command, "LOG_BYTES", 20_000)
    monkeypatch.setattr(proc, "_READ_BYTES", 2000)
    monkeypatch.setattr(proc.Jobs, "_LOOK_S", 0.05)
    use, jobs, _ = shell
    use(("run_command", {"command": "i=0; while [ $i -lt 20000 ]; do echo line $i; i=$((i+1)); done; echo last; sleep 36.66", "background": True}), 2.5)
    command = jobs.all()[0].command
    assert command._size() < 60_000 and command.trimmed and command.output().endswith("last") and "its beginning was left out" in command.output()


def test_python_prints_at_once_although_nobody_looks(shell):
    use, _, _ = shell
    out = use(("run_command", {"command": "python3 -c \"import time; print('first'); time.sleep(36.65)\"", "background": True}), 0.8, ("job", {"action": "read"}))
    assert out[2].endswith("first")


def test_there_is_a_limit_of_jobs(shell, monkeypatch):
    use, jobs, _ = shell
    monkeypatch.setattr(proc, "MAX_JOBS", 1)
    assert "there are already 1 jobs" in use(("run_command", {"command": "sleep 40.34", "background": True}), ("run_command", {"command": "sleep 40.34", "background": True}))[1]
    assert use(("run_command", {"command": "sleep 41.35", "timeout": 1}))[0].startswith("Stopped by the timeout") and not _alive("41.35")


def test_somebody_who_watches_sees_the_end_of_what_a_command_prints(tmp_path, monkeypatch):
    monkeypatch.setattr(proc, "_BRIEF_S", 0.3)
    monkeypatch.setattr(proc, "_WATCH_S", 0.05)
    seen = []

    async def watch(text):
        seen.append(text)

    async def run(command):
        seen.clear()
        return await proc.Jobs().run(command, ["bash", "-c", command], tmp_path, dict(os.environ), 20, watch=watch)
    asyncio.run(run("echo brief"))
    assert seen == []           # it was over before anybody could have looked
    asyncio.run(run(r"for i in 1 2 3; do echo line $i; sleep 0.2; done; printf '10%%\r50%%\r'; sleep 0.3; printf '99%%'; sleep 0.3"))
    assert seen[0].startswith("line 1") and seen[-1] == "line 1\nline 2\nline 3\n99%" and len(seen) == len(set(seen)) >= 3
    asyncio.run(run("python3 -c \"print('x' * 3000 + chr(10) + 'the end ' * 400)\"; sleep 0.6; echo"))
    assert "x" not in seen[0].partition("the end")[0] and seen[0].rstrip().endswith("the end")           # no half line in front


def test_an_output_without_a_line_break_begins_behind_what_could_be_half_a_secret(tmp_path, monkeypatch):
    monkeypatch.setattr(proc, "_BRIEF_S", 0.2)
    seen = []

    async def watch(text):
        seen.append(text)
    key = "sk-" + "a1B2" * 12
    asyncio.run(proc.Jobs().run("x", ["bash", "-c", f"printf '%s' '{key}'; head -c 4070 /dev/zero | tr '\\0' .; sleep 0.6"], tmp_path, dict(os.environ), 20, watch=watch))
    assert seen and "a1B2" not in seen[0] and set(seen[0]) == {"."}


@pytest.mark.parametrize("printed, seen", [
    (b"old line\n" * 500 + b"downloading\n" + b"".join(b"\r|####      | %d/400" % n for n in range(400)), "|####      | 399/400"),         # a bar writes each of its states over the last
    ("주문을 처리했습니다".encode()[:-1], "주문을 처리했습니"), ("주문을 처리했습니다\n".encode("cp949"), "주문을 처리했습니다"),
    (b"done\nconnecting to postgres://orders:Zk3vQ9wLr7Tb", "done\nconnecting to …"), (b"connecting to postgres://orders:secret@db\n", "connecting to postgres://orders:secret@db"),
    (b"....................F", "....................F"), (b"[##########", "[##########"), (b"", "")])
def test_what_is_still_being_written_is_shown_as_far_as_it_can_be_read(tmp_path, printed, seen):
    command = proc.Command("true", ["true"], tmp_path, dict(os.environ))
    os.write(command._out.fileno(), printed)
    assert command.newest() == seen
    command.close()
