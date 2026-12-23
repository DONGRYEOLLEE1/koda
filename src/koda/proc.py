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

from .approvals import ends_with_check

MAX_OUTPUT_BYTES = 20 * 1024 * 1024   # a runaway command must not fill the disk
_READ_BYTES = 2 * 1024 * 1024         # as much of it as anybody reads: the newest part
_LOG_BYTES, _LOG_LOOK_S = 64 * 1024 * 1024, 2       # a program in the background may print for days
MAX_JOBS = 16
_LOOK_S = 2                             # between two looks at a command that nobody stands and waits for
_STILL_S, _STILL_SERVER_S = 60, 4       # how long it may stand still, and how long when it was meant to run on or takes connections
_IDLE = 0.05                            # share of a processor under which it only waits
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
    beginning: str = ""       # of an output that was too much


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


def _seconds(clock: str) -> float:
    """The [[days-]hours:]minutes:seconds of ps."""
    days, _, clock = clock.rpartition("-")
    total = 0.0
    for part in clock.split(":"):
        total = total * 60 + float(part)
    return total + 86400 * int(days or 0)


def _family(*pids: int) -> dict[int, tuple[int, float]]:
    """These processes and everything they started: {pid: (process group, processor time in seconds)}."""
    try:
        rows = subprocess.run(["ps", "-axo", "pid=,ppid=,pgid=,time="], capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=2).stdout.split("\n")
    except (OSError, subprocess.SubprocessError):
        rows = []
    known, children = {}, {}
    for row in rows:
        try:
            pid, parent, group, spent = row.split()
            known[int(pid)] = int(group), _seconds(spent)
        except ValueError:
            continue
        children.setdefault(int(parent), []).append(int(pid))
    family, todo = {}, list(pids)
    while todo:
        pid = todo.pop()
        family[pid] = known.get(pid, (pid, 0.0))
        todo += children.pop(pid, [])
    return family


_PROC = Path("/proc")


def _sockets_with_an_ear() -> set[str]:
    """Linux: the sockets that take connections, as the open files of a process name them."""
    found = set()
    for table in ("tcp", "tcp6"):
        try:
            rows = [row.split() for row in (_PROC / "net" / table).read_text().splitlines()[1:]]
        except OSError:
            continue
        found |= {f"socket:[{row[9]}]" for row in rows if len(row) > 9 and row[3] == "0A"}
    return found


def _listens(*pids: int) -> bool:
    """Whether one of these processes, or of those they started, takes connections."""
    family = _family(*pids)
    if _PROC.is_dir():
        ears = _sockets_with_an_ear()

        def files(pid: int):
            try:
                yield from (os.readlink(f) for f in (_PROC / str(pid) / "fd").iterdir())
            except OSError:         # it has just ended
                pass
        return any(f in ears for pid in family for f in files(pid))
    try:
        found = subprocess.run([shutil.which("lsof") or "/usr/sbin/lsof", "-a", "-nP", "-iTCP", "-sTCP:LISTEN", "-t", "-p", ",".join(map(str, family))],
                               capture_output=True, stdin=subprocess.DEVNULL, timeout=5)
        return bool(found.stdout.strip())
    except (OSError, subprocess.SubprocessError):
        return False


def _groups_below(*pids: int) -> set[int]:
    """Process groups of these processes and of everything they started. `timeout 600 pytest` moves into a group of its own, so a signal to the shell's group alone would miss it."""
    return ({group for group, _ in _family(*pids).values()} | set(pids)) - {os.getpgrp(), 0, 1} if pids else set()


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
        self._out = open(path, "a+b") if path else tempfile.TemporaryFile()        # a: what follows a cut of the file goes to its new end
        self.path, self.trimmed = path, False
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
    def failed(self) -> bool:
        """Whether it has ended with an error, and not because somebody stopped it."""
        return not self.running and self.code not in (0, -signal.SIGTERM, -signal.SIGINT, -signal.SIGKILL, 128 + signal.SIGTERM, 128 + signal.SIGINT, 128 + signal.SIGKILL)

    @property
    def seconds(self) -> int:
        return int((self.ended or time.time()) - self.started)

    def _size(self) -> int:
        return os.fstat(self._out.fileno()).st_size

    def output(self) -> str:
        """The newest part of what it has printed."""
        start = max(0, self._size() - _READ_BYTES)
        text = _decode(os.pread(self._out.fileno(), _READ_BYTES, start))
        return f"(koda: 출력이 많아 앞부분은 빼고 마지막 {_READ_BYTES // 1024 // 1024}MB 만 읽었다)\n{text}" if start or self.trimmed else text

    def beginning(self, size: int = 4096) -> str:
        return _decode(os.pread(self._out.fileno(), size, 0))

    def trim(self) -> None:
        """Keeps the log of a program that prints without end from filling the disk."""
        if (size := self._size()) > _LOG_BYTES:
            newest = os.pread(self._out.fileno(), _READ_BYTES, size - _READ_BYTES)
            os.ftruncate(self._out.fileno(), 0)
            os.write(self._out.fileno(), newest)
            self.trimmed = True

    async def wait(self, seconds: float, bounded: bool = True) -> str:
        """Until it ends (""), the time is over ("timeout") or it prints without end ("output", when bounded)."""
        end, pause = time.monotonic() + seconds, 0.005
        while self.running:
            if bounded and self._size() > MAX_OUTPUT_BYTES:
                return "output"
            if time.monotonic() >= end:
                return "timeout"
            await asyncio.sleep(pause)
            pause = min(_POLL_S, pause * 1.5)
        return ""

    def _signs(self) -> tuple[int, frozenset, float]:
        family = _family(self.pid)
        return self._size(), frozenset(family), sum(spent for _, spent in family.values())

    async def settled(self, seconds: float, heard=lambda: False, patience=lambda: _STILL_S) -> None:
        """Waits as long as that makes sense: until the command ends, only stands there, as a server does or a test that hangs, or heard() says that there is something else to do. patience: how long it may stand there."""
        end = time.monotonic() + seconds
        still_since, last = time.monotonic(), await asyncio.to_thread(self._signs)
        while self.running and not heard() and (left := end - time.monotonic()) > 0:
            start = time.monotonic()
            await self.wait(min(_LOOK_S, left), bounded=False)
            now, signs = time.monotonic(), await asyncio.to_thread(self._signs)
            if signs[:2] != last[:2] or signs[2] - last[2] > _IDLE * (now - start):
                still_since = now
            elif now - still_since >= _STILL_SERVER_S and now - still_since >= await asyncio.to_thread(patience):
                return
            last = signs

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
        return Result(None if reason else command.code, command.output(), reason, 0 if reason else command.left_behind(), beginning=command.beginning() if reason == "output" else "")
    except asyncio.CancelledError:
        await command.stop()
        raise
    finally:
        command.close()


@dataclass(eq=False)
class Job:
    id: int
    text: str                   # the command as the agent wrote it
    command: Command
    background: bool            # meant to run on when it was started. Any other has only outlived its call
    given_up: bool = False      # nobody waits for its end any more
    let_go: float = 0.0         # since when what it does is not the work of the agent any more

    @property
    def wanted(self) -> bool:
        """Whether an answer has to wait for its result. That of a test run or a build is wanted wherever it runs."""
        return not self.given_up and (not self.background or ends_with_check(self.text))

    def runs_on(self) -> bool:
        """Whether it may go on with nobody waiting for it: it was meant to, or it is a server that is up. The system is asked for that, because what a program prints only sounds like it. Not a test run or a build, whose ports are nobody's to visit."""
        return not ends_with_check(self.text) and (self.background or _listens(self.command.pid))

    def patience(self) -> float:
        """How long it may stand still until the waiting for it ends."""
        return _STILL_SERVER_S if self.runs_on() else _STILL_S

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
        self._slow: list[Job] = []          # commands whose work goes on behind their call, also those that are done with
        self._watcher: threading.Thread | None = None

    def _keep(self, text: str, command: Command, background: bool) -> Job:
        self._last += 1
        self._jobs[self._last] = job = Job(self._last, text, command, background)
        self._watch()
        if job.wanted:
            self._slow.append(job)
        return job

    def _watch(self) -> None:
        """Looks after the logs for as long as something runs."""
        def look() -> None:
            while running := self.running():
                for job in running:
                    try:
                        job.command.trim()
                    except (OSError, ValueError):       # it has just ended and been read
                        pass
                time.sleep(_LOG_LOOK_S)

        if self._watcher is None or not self._watcher.is_alive():
            self._watcher = threading.Thread(target=look, daemon=True, name="koda-logs")
            self._watcher.start()

    def busy(self) -> list[tuple[float, float | None]]:
        """(start, end) of the commands whose work went on behind their call. Servers do not count: they run all the time, and what changes meanwhile is mostly not theirs."""
        return [(j.command.started, j.let_go or (None if j.command.running else j.command.ended)) for j in self._slow]

    def let_go(self) -> None:
        """What nobody waits for any more is like a server from now on, whatever it was started as."""
        for job in self._slow:
            if job.given_up and not job.let_go:
                job.let_go = time.time()

    def all(self) -> list[Job]:
        return list(self._jobs.values())

    def running(self) -> list[Job]:
        return [j for j in list(self._jobs.values()) if j.command.running]      # a copy: the thread that looks after the logs asks too

    def get(self, id: int) -> Job | None:
        return self._jobs.get(id)

    def _full(self) -> bool:
        return len(self.running()) >= MAX_JOBS

    def start(self, text: str, argv: list[str], cwd: Path, env: dict) -> Job:
        """A command that is meant to run on."""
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
        result = Result(None if reason else command.code, command.output(), reason, 0 if reason else command.left_behind(), beginning=command.beginning() if reason == "output" else "")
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

    async def stop_slow(self) -> None:
        """The user stopped the turn: what only runs on because it was slow has no purpose any more. The rest goes on, and the next answer does not wait for it."""
        for job in self.running():
            if job.background or await asyncio.to_thread(job.runs_on):
                job.given_up = True
            else:
                await job.command.stop()
                self.forget(job)


def cut_by_head(code: int | None) -> str:
    """What the exit code of a command says that wrote on after its reader had gone."""
    return "\n(koda: 141 은 파이프 뒤의 명령(`head` 등)이 먼저 끝나 앞 명령이 도중에 끊겼다는 뜻이다. 그 뒤에 `&&` 로 이은 명령은 실행되지 않았다)" if code == 128 + signal.SIGPIPE else ""


def report(r: Result, command: str, timeout: float) -> str:
    """What the model reads. The exit code or the error comes first, because the tool log and the verifier look there."""
    body = r.output or "(출력 없음)"
    if r.reason == "job":
        return (f"아직 실행 중이다(작업 {r.job}, {timeout:g}초 지남). 멈추지 않았고 뒤에서 계속 돌고 있으니 같은 명령을 다시 실행하지 마라. "
                f"끝날 때까지 기다리려면 job(action=\"wait\", id={r.job}), 필요 없으면 job(action=\"stop\", id={r.job}). 지금까지의 출력:\n{body}")
    if r.reason == "timeout":
        return f"오류: 시간 초과({timeout:g}s)로 중단했다: {command}\n더 큰 timeout 이나 더 작은 범위로 다시 실행하라. 중단 전까지의 출력:\n{body}"
    if r.reason == "output":
        return f"오류: 출력이 {MAX_OUTPUT_BYTES // 1024 // 1024}MB 를 넘어 중단했다: {command}\n출력을 줄여 다시 실행하라. 앞부분:\n{r.beginning}\n…\n마지막 부분:\n{body[-2000:]}"
    note = f"\n(이 명령이 띄운 프로세스가 아직 돌고 있다: 프로세스 그룹 {r.left_running}. koda 종료 시 함께 정리된다)" if r.left_running else ""
    return f"exit_code={r.code}\n{body}{cut_by_head(r.code)}{note}"


def sync_version(coroutine):
    """Lets sync callers use an async tool."""
    def call(**kwargs):
        return asyncio.run(coroutine(**kwargs))
    return call
