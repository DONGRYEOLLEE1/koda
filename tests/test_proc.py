from __future__ import annotations

import asyncio
import os
import sys
import time

import pytest

from koda import proc
from koda.tools.readonly_shell import _seatbelt_works, make_readonly_shell_tools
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
    out = run.invoke({"command": "echo partial; sleep 9", "timeout": 1})
    assert out.startswith("오류: 시간 초과(1s)") and out.endswith("partial")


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
