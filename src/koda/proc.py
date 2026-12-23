"""One runner for every shell command the tools start: closed stdin, its own process group, partial output on a timeout, and nothing left running after a timeout or a cancelled turn."""
from __future__ import annotations

import asyncio
import atexit
import os
import re
import signal
import subprocess
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path

MAX_OUTPUT_BYTES = 20 * 1024 * 1024   # a runaway command must not fill the disk
_POLL_S = 0.2
_GRACE_S = 0.5
_ANSI = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)")

# Process groups still alive after their tool call returned. They end with koda.
_left_running: set[int] = set()


@dataclass(frozen=True)
class Result:
    code: int | None          # None: koda stopped the command
    output: str
    reason: str = ""          # "timeout" or "output" when koda stopped it
    left_running: int = 0     # process group a finished command left behind (`server &`)


def _signal(pgid: int, sig: int) -> bool:
    try:
        os.killpg(pgid, sig)
        return True
    except (ProcessLookupError, PermissionError):
        return False


def _reap() -> None:
    for pgid in _left_running:
        _signal(pgid, signal.SIGTERM)


atexit.register(_reap)


def _decode(data: bytes) -> str:
    """Line by line, so one line in another encoding does not spoil the rest. Colours and progress-bar rewrites are dropped."""
    out = []
    for raw in data.split(b"\n"):
        raw = raw.rstrip(b"\r").rsplit(b"\r", 1)[-1]
        for encoding in ("utf-8", "cp949"):
            try:
                line = raw.decode(encoding)
                break
            except UnicodeDecodeError:
                line = raw.decode("utf-8", errors="replace")
        out.append(_ANSI.sub("", line))
    return "\n".join(out).strip("\n")


def _groups_below(pid: int) -> set[int]:
    """Process groups of pid and of everything it started. `timeout 600 pytest` moves into a group of its own, so a signal to the shell's group alone would miss it."""
    try:
        rows = subprocess.run(["ps", "-axo", "pid=,ppid=,pgid="], capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=2).stdout.split("\n")
    except (OSError, subprocess.SubprocessError):
        return {pid}
    children: dict[int, list[tuple[int, int]]] = {}
    for row in rows:
        try:
            child, parent, group = map(int, row.split())
        except ValueError:
            continue
        children.setdefault(parent, []).append((child, group))
    groups, todo = {pid}, [pid]
    while todo:
        for child, group in children.pop(todo.pop(), []):
            groups.add(group)
            todo.append(child)
    return groups - {os.getpgrp(), 0, 1}


async def _stop(proc) -> None:
    """SIGTERM, a short grace period, then SIGKILL for the command and everything it started."""
    groups = _groups_below(proc.pid)
    try:
        alive = [g for g in groups if _signal(g, signal.SIGTERM)]
        end = time.monotonic() + _GRACE_S
        while any(_signal(g, 0) for g in alive) and time.monotonic() < end:
            await asyncio.sleep(0.02)
    finally:
        for group in groups:
            _signal(group, signal.SIGKILL)


async def run(argv: list[str], cwd: Path, env: dict, timeout: float) -> Result:
    # A file instead of a pipe: a child left in the background would hold a pipe open and block the call until the timeout.
    with tempfile.TemporaryFile() as out:
        proc = await asyncio.create_subprocess_exec(
            *argv, cwd=str(cwd), env=env, stdin=subprocess.DEVNULL, stdout=out, stderr=subprocess.STDOUT, start_new_session=True)
        waiter = asyncio.ensure_future(proc.wait())
        reason, end = "", time.monotonic() + max(1.0, timeout)
        try:
            while not (await asyncio.wait({waiter}, timeout=_POLL_S))[0]:
                if time.monotonic() >= end:
                    reason = "timeout"
                elif os.fstat(out.fileno()).st_size > MAX_OUTPUT_BYTES:
                    reason = "output"
                if reason:
                    await _stop(proc)
                    await waiter
                    break
        except asyncio.CancelledError:
            await _stop(proc)
            raise
        left = proc.pid if not reason and _signal(proc.pid, 0) else 0
        if left:
            _left_running.add(left)
        cut = not reason and os.fstat(out.fileno()).st_size > MAX_OUTPUT_BYTES      # a fast command can be done before the first look
        out.seek(0)
        text = _decode(out.read(MAX_OUTPUT_BYTES))
        return Result(None if reason else proc.returncode, f"{text}\n(koda: 출력이 {MAX_OUTPUT_BYTES // 1024 // 1024}MB 를 넘어 뒷부분은 버렸다)" if cut else text, reason, left)


def start_background(argv: list[str], cwd: Path, env: dict, log_dir: Path) -> tuple[int, Path]:
    """Start a long-lived process and return (pid, log file) at once."""
    log_dir.mkdir(parents=True, exist_ok=True)
    fd, log = tempfile.mkstemp(prefix="cmd-", suffix=".log", dir=str(log_dir))   # mode 0600: the raw log may hold secrets
    with os.fdopen(fd, "wb") as f:
        proc = subprocess.Popen(argv, cwd=str(cwd), env=env, stdin=subprocess.DEVNULL, stdout=f, stderr=subprocess.STDOUT, start_new_session=True)
    _left_running.add(proc.pid)
    return proc.pid, Path(log)


def report(r: Result, command: str, timeout: float) -> str:
    """What the model reads. The exit code or the error comes first, because the tool log and the verifier look there."""
    body = r.output or "(출력 없음)"
    if r.reason == "timeout":
        return (f"오류: 시간 초과({timeout:g}s)로 중단했다: {command}\n끝나지 않는 서버·watch 라면 background=True 로, 오래 걸리는 작업이면 "
                f"더 큰 timeout 으로, 아니면 더 작은 범위로 다시 실행하라. 중단 전까지의 출력:\n{body}")
    if r.reason == "output":
        return f"오류: 출력이 {MAX_OUTPUT_BYTES // 1024 // 1024}MB 를 넘어 중단했다: {command}\n출력을 줄여 다시 실행하라. 앞부분:\n{body[:4000]}"
    note = f"\n(이 명령이 띄운 프로세스가 아직 돌고 있다: 프로세스 그룹 {r.left_running}. koda 종료 시 함께 정리된다)" if r.left_running else ""
    return f"exit_code={r.code}\n{body}{note}"


def sync_version(coroutine):
    """Lets sync callers use an async tool."""
    def call(**kwargs):
        return asyncio.run(coroutine(**kwargs))
    return call
