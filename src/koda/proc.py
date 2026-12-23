"""One runner for every shell command the tools start: closed stdin, its own process group, output in a file, and nothing left running when koda ends.

A command of the shell tool that takes longer than expected is not killed. It becomes a job: it goes on, the agent gets a number to ask for it, and nothing that was computed is lost.
"""
from __future__ import annotations

import asyncio
import atexit
import os
import re
import shutil
import signal
import subprocess
import tempfile
import threading
import time
from dataclasses import dataclass
from pathlib import Path

MAX_OUTPUT_BYTES = 20 * 1024 * 1024   # a runaway command must not fill the disk
MAX_JOBS = 16
_POLL_S = 0.1
_GRACE_S = 0.5
_ANSI = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)")

# Commands that run, or have left something running. They end with koda.
_left_running: set[Command] = set()


@dataclass(frozen=True)
class Result:
    code: int | None          # None: koda stopped the command, or it still runs
    output: str
    reason: str = ""          # "timeout" or "output" when koda stopped it, "job" when it goes on
    left_running: int = 0     # process group a finished command left behind (`server &`)
    job: int = 0


def _signal(pgid: int, sig: int) -> bool:
    try:
        os.killpg(pgid, sig)
        return True
    except (ProcessLookupError, PermissionError):
        return False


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


def _groups_below(*pids: int) -> set[int]:
    """Process groups of these processes and of everything they started. `timeout 600 pytest` moves into a group of its own, so a signal to the shell's group alone would miss it."""
    if not pids:
        return set()
    try:
        rows = subprocess.run(["ps", "-axo", "pid=,ppid=,pgid="], capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=2).stdout.split("\n")
    except (OSError, subprocess.SubprocessError):
        return set(pids)
    children: dict[int, list[tuple[int, int]]] = {}
    for row in rows:
        try:
            child, parent, group = map(int, row.split())
        except ValueError:
            continue
        children.setdefault(parent, []).append((child, group))
    groups, todo = set(pids), list(pids)
    while todo:
        for child, group in children.pop(todo.pop(), []):
            groups.add(group)
            todo.append(child)
    return groups - {os.getpgrp(), 0, 1}


def _reap() -> None:
    """koda ends, and with it everything it has started: a server that ignores the first signal would keep its port."""
    commands = list(_left_running)
    groups = _groups_below(*(c.pid for c in commands if c.running)) | {c.pid for c in commands}
    alive = {g for g in groups if _signal(g, signal.SIGTERM)}
    end = time.monotonic() + _GRACE_S
    while alive and time.monotonic() < end:
        time.sleep(0.02)
        for group in alive:
            try:
                os.waitpid(-group, os.WNOHANG)      # a child nobody waits for would look alive for ever
            except ChildProcessError:
                pass
        alive = {g for g in alive if _signal(g, 0)}
    for group in alive:
        _signal(group, signal.SIGKILL)


def _end(sig: int, frame) -> None:
    """A closed terminal and a plain kill end a program without its atexit handlers."""
    try:
        _reap()
    finally:
        signal.signal(sig, signal.SIG_DFL)
        os.kill(os.getpid(), sig)


atexit.register(_reap)
if threading.current_thread() is threading.main_thread():       # only there can handlers be set
    for _sig in (signal.SIGTERM, signal.SIGHUP):
        if signal.getsignal(_sig) == signal.SIG_DFL:            # under nohup a hang-up stays ignored
            signal.signal(_sig, _end)


class Command:
    """A started command and what it has printed so far. path: where the output goes; without one it is gone with the command."""

    def __init__(self, argv: list[str], cwd: Path, env: dict, path: Path | None = None):
        # A file instead of a pipe: a child left in the background would hold a pipe open and block the call for good.
        self._out = open(path, "w+b") if path else tempfile.TemporaryFile()
        self.path = path
        try:
            self._proc = subprocess.Popen(argv, cwd=str(cwd), env=env, stdin=subprocess.DEVNULL, stdout=self._out, stderr=subprocess.STDOUT, start_new_session=True)
        except BaseException:
            self._out.close()
            raise
        self.pid, self.started, self.ended = self._proc.pid, time.time(), 0.0
        _left_running.add(self)

    @property
    def running(self) -> bool:
        if self._proc.poll() is None:
            return True
        if not self.ended:
            self.ended = time.time()
            self.left_behind()      # its number can belong to somebody else by the time koda ends
        return False

    @property
    def code(self) -> int | None:
        return self._proc.returncode

    @property
    def seconds(self) -> int:
        return int((self.ended or time.time()) - self.started)

    def _size(self) -> int:
        return os.fstat(self._out.fileno()).st_size

    def output(self) -> str:
        cut = self._size() > MAX_OUTPUT_BYTES
        text = _decode(os.pread(self._out.fileno(), MAX_OUTPUT_BYTES, 0))
        return f"{text}\n(koda: 출력이 {MAX_OUTPUT_BYTES // 1024 // 1024}MB 를 넘어 뒷부분은 버렸다)" if cut else text

    async def wait(self, seconds: float) -> str:
        """Until it ends (""), the time is over ("timeout") or it prints without end ("output")."""
        end, pause = time.monotonic() + seconds, 0.005
        while self.running:
            if self._size() > MAX_OUTPUT_BYTES:
                return "output"
            if time.monotonic() >= end:
                return "timeout"
            await asyncio.sleep(pause)
            pause = min(_POLL_S, pause * 1.5)
        return ""

    async def stop(self) -> None:
        """SIGTERM, a short grace period, then SIGKILL for the command and everything it started."""
        if not self.running and not self.left_behind():
            return
        groups = _groups_below(self.pid)
        try:
            alive = [g for g in groups if _signal(g, signal.SIGTERM)]
            end = time.monotonic() + _GRACE_S
            while any(_signal(g, 0) for g in alive) and time.monotonic() < end:
                self._proc.poll()       # a child nobody waits for would look alive for ever
                await asyncio.sleep(0.02)
        finally:
            for group in groups:
                _signal(group, signal.SIGKILL)
            self._proc.wait()
            _left_running.discard(self)
            self.ended = self.ended or time.time()

    def left_behind(self) -> int:
        """The process group, when a finished command left something running in it (`server &`)."""
        if _signal(self.pid, 0):
            return self.pid
        _left_running.discard(self)
        return 0

    def close(self) -> None:
        self._out.close()


async def run(argv: list[str], cwd: Path, env: dict, timeout: float) -> Result:
    """A command that has to end in time."""
    command = Command(argv, cwd, env)
    try:
        reason = await command.wait(max(1.0, timeout))
        if reason:
            await command.stop()
        return Result(None if reason else command.code, command.output(), reason, 0 if reason else command.left_behind())
    except asyncio.CancelledError:
        await command.stop()
        raise
    finally:
        command.close()


@dataclass
class Job:
    id: int
    text: str                   # the command as the agent wrote it
    command: Command
    asked: bool                 # started in the background on purpose, such as a server: nobody waits for its end

    def __str__(self) -> str:
        c = self.command
        return f"작업 {self.id} · {'실행 중' if c.running else f'끝남(exit_code={c.code})'} · {c.seconds}초 · {' '.join(self.text.split())[:160]}"


_logs: Path | None = None


def _new_log() -> Path:
    """A file for the output of a command. Not in the workspace: `grep -r` would read its own output there, and grow until it is stopped. Only the user can read it, because it may hold secrets."""
    global _logs
    if _logs is None or not _logs.is_dir():
        _logs = Path(tempfile.mkdtemp(prefix="koda-"))
        atexit.register(shutil.rmtree, _logs, ignore_errors=True)
    fd, path = tempfile.mkstemp(prefix="cmd-", suffix=".log", dir=str(_logs))
    os.close(fd)
    return Path(path)


class Jobs:
    """The commands of one session that go on after their call has returned."""

    def __init__(self) -> None:
        self._jobs: dict[int, Job] = {}
        self._last = 0
        self._slow: list[Command] = []      # commands that outlived their call, also those that are done with

    def _keep(self, text: str, command: Command, asked: bool) -> Job:
        self._last += 1
        self._jobs[self._last] = job = Job(self._last, text, command, asked)
        if not asked:
            self._slow.append(command)
        return job

    def busy(self) -> list[tuple[float, float | None]]:
        """(start, end) of the commands whose work went on behind their call. Servers do not count: they run all the time, and what changes meanwhile is mostly not theirs."""
        return [(c.started, None if c.running else c.ended) for c in self._slow]

    def all(self) -> list[Job]:
        return list(self._jobs.values())

    def running(self) -> list[Job]:
        return [j for j in self._jobs.values() if j.command.running]

    def get(self, id: int) -> Job | None:
        return self._jobs.get(id)

    def _full(self) -> bool:
        return len(self.running()) >= MAX_JOBS

    def start(self, text: str, argv: list[str], cwd: Path, env: dict) -> Job:
        """A program that is meant to keep running."""
        if self._full():
            raise ValueError(f"뒤에서 도는 작업이 이미 {MAX_JOBS}개다. 필요 없는 것을 job(action=\"stop\") 으로 멈춰라")
        return self._keep(text, Command(argv, cwd, env, _new_log()), True)

    async def run(self, text: str, argv: list[str], cwd: Path, env: dict, timeout: float) -> Result:
        """A command that should end. One that takes longer than timeout goes on as a job."""
        command = Command(argv, cwd, env, _new_log())
        try:
            reason = await command.wait(max(1.0, timeout))
        except asyncio.CancelledError:
            await command.stop()
            self._drop(command)
            raise
        if reason == "timeout" and not self._full():
            return Result(None, command.output(), "job", job=self._keep(text, command, False).id)
        if reason:
            await command.stop()
        result = Result(None if reason else command.code, command.output(), reason, 0 if reason else command.left_behind())
        self._drop(command)
        return result

    @staticmethod
    def _drop(command: Command) -> None:
        command.close()
        if command.path:
            command.path.unlink(missing_ok=True)

    def forget(self, job: Job) -> None:
        """A job that ended and whose result has been read."""
        if self._jobs.pop(job.id, None):
            job.command.left_behind()
            self._drop(job.command)

    async def stop(self, job: Job) -> None:
        await job.command.stop()

    async def stop_unasked(self) -> None:
        """The user stopped the turn: what only runs on because it was slow has no purpose any more."""
        for job in self.running():
            if not job.asked:
                await job.command.stop()
                self.forget(job)


def report(r: Result, command: str, timeout: float) -> str:
    """What the model reads. The exit code or the error comes first, because the tool log and the verifier look there."""
    body = r.output or "(출력 없음)"
    if r.reason == "job":
        return (f"아직 실행 중이다(작업 {r.job}, {timeout:g}초 지남). 멈추지 않았고 뒤에서 계속 돌고 있으니 같은 명령을 다시 실행하지 마라. "
                f"끝날 때까지 기다리려면 job(action=\"wait\", id={r.job}), 필요 없으면 job(action=\"stop\", id={r.job}). 지금까지의 출력:\n{body}")
    if r.reason == "timeout":
        return f"오류: 시간 초과({timeout:g}s)로 중단했다: {command}\n더 큰 timeout 이나 더 작은 범위로 다시 실행하라. 중단 전까지의 출력:\n{body}"
    if r.reason == "output":
        return f"오류: 출력이 {MAX_OUTPUT_BYTES // 1024 // 1024}MB 를 넘어 중단했다: {command}\n출력을 줄여 다시 실행하라. 앞부분:\n{body[:4000]}"
    note = f"\n(이 명령이 띄운 프로세스가 아직 돌고 있다: 프로세스 그룹 {r.left_running}. koda 종료 시 함께 정리된다)" if r.left_running else ""
    return f"exit_code={r.code}\n{body}{note}"


def sync_version(coroutine):
    """Lets sync callers use an async tool."""
    def call(**kwargs):
        return asyncio.run(coroutine(**kwargs))
    return call
