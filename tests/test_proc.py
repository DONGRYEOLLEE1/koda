from __future__ import annotations

import subprocess
import shutil
import asyncio
import os
import sys
import time

import pytest

from koda import proc
from koda.tools.readonly_shell import make_readonly_shell_tools
from koda.tools.sandbox import _seatbelt_works
from koda.tools.shell import make_shell_tools, shell_argv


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
    assert "버렸다" in result.output or result.reason == "output"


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
    assert waited.startswith("exit_code=3\n[작업 1: echo start; sleep 1.6; echo end; exit 3]") and waited.endswith("start\nend")
    assert not jobs.all() and not list((ws.root / ".koda" / "run").glob("*.log"))


def test_job_outlives_the_turn_that_started_it(shell):
    use, jobs, _ = shell
    use(("run_command", {"command": "sleep 1.5; echo later", "timeout": 1}))
    assert use(("job", {"action": "wait"}))[0].endswith("later")


def test_server_in_the_background(shell):
    use, jobs, _ = shell
    started, listed, _, read, stopped = use(("run_command", {"command": "echo ready; sleep 37.31", "background": True}), ("job", {"action": "list"}), 0.3, ("job", {"action": "read"}), ("job", {"action": "stop", "id": 1}))
    assert "작업 1" in started and "실행 중" in listed and "ready" in read and "멈췄다" in stopped
    assert not _alive("37.31") and not jobs.all()


def test_wrong_number_names_the_jobs_there_are(shell):
    use, jobs, _ = shell
    assert "없음" in use(("job", {"action": "read", "id": 7}))[0] and use(("job", {"action": "list"}))[0] == "(뒤에서 도는 작업이 없다)"


def test_stopping_the_turn_ends_slow_commands_but_no_servers(shell):
    use, jobs, _ = shell
    use(("run_command", {"command": "sleep 38.32", "timeout": 1}), ("run_command", {"command": "sleep 39.33", "background": True}))
    asyncio.run(jobs.stop_unasked())
    assert not _alive("38.32") and _alive("39.33") and len(jobs.running()) == 1


def test_there_is_a_limit_of_jobs(shell, monkeypatch):
    use, jobs, _ = shell
    monkeypatch.setattr(proc, "MAX_JOBS", 1)
    assert "이미 1개다" in use(("run_command", {"command": "sleep 40.34", "background": True}), ("run_command", {"command": "sleep 40.34", "background": True}))[1]
    assert use(("run_command", {"command": "sleep 41.35", "timeout": 1}))[0].startswith("오류: 시간 초과") and not _alive("41.35")
