"""One runner for every shell command the tools start: closed stdin, its own process group, output in a file, and nothing left running when koda ends.

A command of the shell tool that takes longer than expected is not killed. It becomes a job: it goes on, the agent gets a number to ask for it, and nothing that was computed is lost.
"""
from __future__ import annotations

import asyncio
import atexit
import json
import os
import re
import shutil
import signal
import subprocess
import tempfile
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path

from .approvals import ELSEWHERE, ends_with_check

MAX_OUTPUT_BYTES = 20 * 1024 * 1024   # a runaway command must not fill the disk
_READ_BYTES = 2 * 1024 * 1024         # as much of it as anybody reads: the newest part
_LOG_BYTES, _LOG_LOOK_S = 64 * 1024 * 1024, 2       # a program in the background may print for days
MAX_JOBS = 16
_LOOK_S = 2                             # between two looks at a command that nobody stands and waits for
_STILL_S, _STILL_SERVER_S = 60, 4       # how long it may stand still, and how long when it was meant to run on or is a server that is up
_ENDS_BYTES = 65536                     # of its output, at the beginning and at the end, where a server says that it is up
_ADDRESS = re.compile(r"(?i)https?://(?:localhost|127\.0\.0\.1|0\.0\.0\.0|\[::1?\])|\b(?:listening|serving|ready) (?:on|at)\b")
# How a server says at which port it is up. A script that has the port open for itself may print it too, among its settings.
_AT_PORT = r"(?i)(?:https?://\S{,80}:|(?<!/)\b(?:localhost|127\.0\.0\.1|0\.0\.0\.0):|\bon port\W{,3}|포트\D{,8}|\b(?:available|listening|ready|running|serving|started)\b.{,80}?(?<!\d)){port}(?!\d)|(?<!\d){port} ?번? ?포트"
_IDLE = 0.05                            # share of a processor under which it only waits
_POLL_S = 0.1
_GRACE_S = 0.5
_ANSI = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)")

# Commands that run, or have left something running. They end with koda.
ENDS_WITH_KODA = "koda 가 끝날 때 함께 정리된다."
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


_PROC = Path("/proc")


def _processes() -> Iterator[tuple[int, int, int, float, str]]:
    """(number, parent, process group, processor time in seconds, name) of all there are. Linux says so itself: a small image has no ps, or one that does not know these columns."""
    if _PROC.is_dir():
        for folder in _PROC.glob("[0-9]*"):
            try:
                about, _, rest = (folder / "stat").read_text(errors="replace").rpartition(")")      # the name can hold blanks and brackets
                values = rest.split()
                if values[0] == "Z":        # it has ended, and nobody has asked how
                    continue
                yield int(folder.name), int(values[1]), int(values[2]), (int(values[11]) + int(values[12])) / os.sysconf("SC_CLK_TCK"), about.partition("(")[2]
            except (OSError, ValueError, IndexError):       # it has just ended
                pass
        return
    try:
        rows = subprocess.run(["ps", "-axo", "pid=,ppid=,pgid=,time=,ucomm="], capture_output=True, text=True, errors="replace", stdin=subprocess.DEVNULL, timeout=2).stdout.split("\n")
    except (OSError, subprocess.SubprocessError):
        return
    for row in rows:
        try:
            pid, parent, group, spent, name = row.split(None, 4)
            yield int(pid), int(parent), int(group), _seconds(spent), name.strip()
        except ValueError:
            pass


def _family(*pids: int) -> dict[int, tuple[int, float, str]]:
    """These processes and everything they started: {pid: (process group, processor time in seconds, name)}."""
    known, children = {}, {}
    for pid, parent, *rest in _processes():
        known[pid] = tuple(rest)
        children.setdefault(parent, []).append(pid)
    family, todo = {}, list(pids)
    while todo:
        pid = todo.pop()
        family[pid] = known.get(pid, (pid, 0.0, ""))
        todo += children.pop(pid, [])
    return family


def _open_sockets() -> dict[str, str]:
    """Linux: {a socket that takes connections, as the open files of a process name it: its port}."""
    found = {}
    for table in ("tcp", "tcp6"):
        try:
            rows = [row.split() for row in (_PROC / "net" / table).read_text().splitlines()[1:]]
        except OSError:
            continue
        found |= {f"socket:[{row[9]}]": str(int(row[1].rpartition(":")[2], 16)) for row in rows if len(row) > 9 and row[3] == "0A"}
    return found


def _links(pid: int, name: str) -> Iterator[str]:
    """Linux: where a link of a process leads, or all links in a folder of it. Nothing of a process that has just ended or belongs to somebody else."""
    try:
        place = _PROC / str(pid) / name
        yield from (os.readlink(f) for f in (place.iterdir() if name == "fd" else (place,)))
    except OSError:
        pass


def _lsof(*what: str) -> Iterator[tuple[int, str]]:
    """macOS: (process, name) of the open files that are asked for."""
    try:
        said = subprocess.run([shutil.which("lsof") or "/usr/sbin/lsof", "-a", "-nP", "-Fpn", *what], capture_output=True, text=True, errors="replace", stdin=subprocess.DEVNULL, timeout=5).stdout
    except (OSError, subprocess.SubprocessError):
        return
    pid = 0
    for line in said.split("\n"):
        if line.startswith("p"):
            pid = int(line[1:])
        elif line.startswith("n"):
            yield pid, line[1:]


def _folders_of(*pids: int) -> list[str]:
    """Where these processes work."""
    if _PROC.is_dir():
        return [at for pid in pids for at in _links(pid, "cwd")]
    return [at for _, at in _lsof("-d", "cwd", "-p", ",".join(map(str, pids)))]


_LISTENING = "-iTCP", "-sTCP:LISTEN"


def _listens(*pids: int) -> set[str]:
    """The ports at which these processes, and those they started, take connections."""
    family = _family(*pids)
    if _PROC.is_dir():
        ports = _open_sockets()
        return {ports[f] for pid in family for f in _links(pid, "fd") if f in ports}
    return {name.rpartition(":")[2] for _, name in _lsof(*_LISTENING, "-p", ",".join(map(str, family)))}


def servers_in(folder: Path) -> set[str]:
    """The ports at which programs take connections that work in this folder, whoever has started them: a user runs the back end in a terminal of their own. None for the home folder, where every program may be at work."""
    if Path.home().is_relative_to(folder):
        return set()
    if _PROC.is_dir():
        ports = _open_sockets()
        return {ports[f] for pid, *_ in _processes() if any(Path(at).is_relative_to(folder) for at in _links(pid, "cwd")) for f in _links(pid, "fd") if f in ports}
    listening: dict[int, set[str]] = {}
    for pid, name in _lsof(*_LISTENING):
        listening.setdefault(pid, set()).add(name.rpartition(":")[2])
    return {port for pid, at in (_lsof("-d", "cwd", "-p", ",".join(map(str, listening))) if listening else ()) if Path(at).is_relative_to(folder) for port in listening.get(pid, ())}


def _groups_below(*pids: int) -> set[int]:
    """Process groups of these processes and of everything they started. `timeout 600 pytest` moves into a group of its own, so a signal to the shell's group alone would miss it."""
    return ({group for group, *_ in _family(*pids).values()} | set(pids)) - {os.getpgrp(), 0, 1} if pids else set()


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


before_end: list[Callable[[], None]] = []       # what else has to happen then
_LAST_WORDS_S = 5


def _end(sig: int, frame) -> None:
    """A closed terminal and a plain kill end a program without its atexit handlers."""
    def last_words() -> None:
        for last in list(before_end):
            with suppress(Exception):
                last()

    try:
        saying = threading.Thread(target=last_words, daemon=True)
        saying.start()
        saying.join(_LAST_WORDS_S)      # a slow reader gets them, and a full pipe nobody reads does not hold koda
        _reap()
    finally:
        _clear()
        signal.signal(sig, signal.SIG_DFL)
        os.kill(os.getpid(), sig)
        os._exit(128 + sig)         # still here: koda is process 1 of a container, which dies of no signal


def still_up() -> list[str]:
    """The commands that run on now, or have left something that does."""
    return list(dict.fromkeys(" ".join(c.text.split())[:200] for c in list(_left_running) if c.text and (c.running or c.left_behind())))


temp_folders: list[str] = []        # they go when koda ends, also when a signal ends it


def _clear() -> None:
    for folder in temp_folders:
        shutil.rmtree(folder, ignore_errors=True)


atexit.register(_clear)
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
        self.path, self.trimmed, self.text = path, False, ""       # text: the line as the agent wrote it, for whoever wants to know what runs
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
        return self._size(), frozenset(family), sum(spent for _, spent, _ in family.values())

    def serves(self) -> bool:
        """Whether it is a server that is up: it takes connections, and its output says where. One of the two says little: a script that drives a browser has a port open as well, and one that writes to a server names its address."""
        said = "\n".join(_decode(os.pread(self._out.fileno(), _ENDS_BYTES, at)) for at in sorted({0, max(0, self._size() - _ENDS_BYTES)}))
        if any(re.search(_AT_PORT.replace("{port}", port), said) for port in _listens(self.pid)):
            return True
        return bool(_ADDRESS.search(said)) and any(name in ELSEWHERE for *_, name in _family(self.pid).values())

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
        groups = {self.pid}
        try:
            groups |= _groups_below(self.pid)       # a second Ctrl+C can come while it looks for them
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
        if _signal(self.pid, 0) and (not _PROC.is_dir() or any(group == self.pid for _, _, group, *_ in _processes())):       # Linux finds a group of zombies too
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
    given_up: float = 0.0       # since when nobody waits for its end any more
    let_go: float = 0.0         # since when what it does is not the work of the agent any more

    @property
    def wanted(self) -> bool:
        """Whether an answer has to wait for its result. That of a test run or a build is wanted wherever it runs."""
        return not self.given_up and (not self.background or ends_with_check(self.text))

    def runs_on(self) -> bool:
        """Whether it may go on with nobody waiting for it: it was meant to, or it is a server that is up. Not a test run or a build, whose ports are nobody's to visit."""
        return not ends_with_check(self.text) and (self.background or self.command.serves())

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
        temp_folders.append(str(_logs))
    fd, path = tempfile.mkstemp(prefix="cmd-", suffix=".log", dir=str(_logs))
    os.close(fd)
    return Path(path)


def survivors(book: Path, root: Path) -> list[tuple[int, str, set[str]]]:
    """(process group, command, ports) of what still runs in the workspace since a koda was killed, which could end nothing then. book: see Jobs."""
    found = []
    for folder in (f for f in book.glob("[0-9]*") if f.name.isdecimal() and len(f.name) < 10):
        with suppress(ProcessLookupError, PermissionError):
            os.kill(int(folder.name), 0)
            continue            # that koda is at work
        noted: dict[int, str] = {}
        for path in folder.glob("*.json"):
            with suppress(OSError, ValueError, TypeError, AttributeError):         # half a file, or none of koda's
                noted |= {int(group): str(text) for group, text in json.loads(path.read_text(encoding="utf-8")).items()}
        members: dict[int, list[int]] = {}
        for pid, _, group, *_ in _processes():
            members.setdefault(group, []).append(pid)
        up = [(group, text, pids) for group, text in noted.items() if (pids := members.get(group)) and any(Path(at).is_relative_to(root) for at in _folders_of(*pids))]       # a number can belong to somebody else by now
        found += [(group, text, _listens(*pids)) for group, text, pids in up]
        if not up:
            shutil.rmtree(folder, ignore_errors=True)
    return found


class Jobs:
    """The commands of one session that go on after their call has returned."""

    def __init__(self, book: Path | None = None) -> None:
        """book: a folder to note them in, for the koda that comes after one that was killed."""
        self._book = book / str(os.getpid()) if book else None
        self._jobs: dict[int, Job] = {}
        self._last = 0
        self._kept: list[Job] = []          # all there ever were, also those that are done with
        self._left: list[Command] = []      # those that have ended and left something running, `server &`
        self._watcher: threading.Thread | None = None
        self.until_answer = False           # koda ends with the answer, as `koda run` does, and these with it

    def _keep(self, text: str, command: Command, background: bool) -> Job:
        self._last += 1
        command.text = text
        self._jobs[self._last] = job = Job(self._last, text, command, background)
        self._note()
        self._watch()
        self._kept.append(job)
        return job

    def _note(self) -> None:
        if self._book is None:
            return
        page, up = self._book / f"{id(self)}.json", {c.pid: c.text for c in (*(j.command for j in self.running()), *self._left)}
        with suppress(OSError):
            if up:
                self._book.mkdir(parents=True, exist_ok=True)
                page.write_text(json.dumps(up, ensure_ascii=False), encoding="utf-8")
                if str(self._book) not in temp_folders:
                    temp_folders.append(str(self._book))
            else:
                page.unlink(missing_ok=True)

    def _watch(self) -> None:
        """Looks after the logs for as long as something runs."""
        def look() -> None:
            while commands := [*(j.command for j in self.running()), *self._behind()]:
                for command in commands:
                    try:
                        command.trim()
                    except (OSError, ValueError):       # it has just ended and been read
                        pass
                time.sleep(_LOG_LOOK_S)

        if self._watcher is None or not self._watcher.is_alive():
            self._watcher = threading.Thread(target=look, daemon=True, name="koda-logs")
            self._watcher.start()

    def _behind(self) -> list[Command]:
        """The commands that have ended and left something running. What it prints still goes to their log, so that stays as long."""
        for command in [c for c in list(self._left) if not c.left_behind()]:
            self._left.remove(command)
            self._drop(command)
        return list(self._left)

    def busy(self) -> list[tuple[float, float | None]]:
        """(start, end) of the commands whose work went on behind their call. Servers do not count: they run all the time, and what changes meanwhile is mostly not theirs. Of what was meant to run on only that counts which has ended well, as the agent has heard in the same turn, for then it was none. One that failed can be a server that crashed."""
        return [(j.command.started, j.let_go or (None if j.command.running else j.command.ended)) for j in self._kept
                if not j.background or ends_with_check(j.text) or not j.let_go and j.id not in self._jobs and j.command.code == 0]

    def ports(self) -> set[str]:
        """Where the servers of this session take connections."""
        groups = {command.pid for command in (*(j.command for j in self.all()), *self._left) if command.running or command.left_behind()}
        return _listens(*groups, *(pid for pid, _, group, *_ in _processes() if group in groups)) if groups else set()

    def let_go(self) -> None:
        """What nobody waits for any more is like a server from now on, whatever it was started as."""
        for job in self._kept:
            if job.command.running and not job.wanted and not job.let_go:
                job.let_go = time.time()

    def all(self) -> list[Job]:
        return list(self._jobs.values())

    async def end(self) -> None:
        """Nobody can ask for them any more, so nothing the session has started goes on."""
        for command in [*(j.command for j in self.all()), *self._left]:         # also of a job that is over: its shell has ended, and `server &` in it has not
            await command.stop()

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
        command.text = text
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
        self._leave(command)
        return result

    def _leave(self, command: Command) -> None:
        """It is over. Its log goes, unless something it has left behind still writes there."""
        if command.left_behind():
            self._left.append(command)
            self._note()
            self._watch()
        else:
            self._drop(command)

    @staticmethod
    def _drop(command: Command) -> None:
        command.close()
        if command.path:
            command.path.unlink(missing_ok=True)

    def forget(self, job: Job) -> None:
        """A job that ended and whose result has been read."""
        if self._jobs.pop(job.id, None):
            self._leave(job.command)

    async def stop(self, job: Job) -> None:
        await job.command.stop()
        job.let_go = job.let_go or time.time()

    async def stop_slow(self, answered: float = 0.0) -> None:
        """The user stopped the turn: what only runs on because it was slow has no purpose any more. The rest goes on, and so does what koda has given up waiting for once an answer has told the user that it does, that of an earlier turn or one of this turn. answered: when the newest answer of this turn came. The next answer does not wait for them."""
        for job in self.running():
            if job.background or job.let_go or 0 < job.given_up <= answered or await asyncio.to_thread(job.runs_on):
                job.given_up = job.given_up or time.time()
            else:
                await job.command.stop()
                self.forget(job)


def cut_by_head(code: int | None) -> str:
    """What the exit code of a command says that wrote on after its reader had gone."""
    return "\n(koda: 141 은 파이프 뒤의 명령(`head` 등)이 먼저 끝나 앞 명령이 도중에 끊겼다는 뜻이다. 그 뒤에 `&&` 로 이은 명령은 실행되지 않았다)" if code == 128 + signal.SIGPIPE else ""


def report(r: Result, command: str, timeout: float, ends: str = ENDS_WITH_KODA) -> str:
    """What the model reads. The exit code or the error comes first, because the tool log and the verifier look there. ends: until when what the command left behind goes on."""
    body = r.output or "(출력 없음)"
    if r.reason == "job":
        return (f"아직 실행 중이다(작업 {r.job}, {timeout:g}초 지남). 멈추지 않았고 뒤에서 계속 돌고 있으니 같은 명령을 다시 실행하지 마라. "
                f"끝날 때까지 기다리려면 job(action=\"wait\", id={r.job}), 필요 없으면 job(action=\"stop\", id={r.job}). 지금까지의 출력:\n{body}")
    if r.reason == "timeout":
        return f"오류: 시간 초과({timeout:g}s)로 중단했다: {command}\n더 큰 timeout 이나 더 작은 범위로 다시 실행하라. 중단 전까지의 출력:\n{body}"
    if r.reason == "output":
        return f"오류: 출력이 {MAX_OUTPUT_BYTES // 1024 // 1024}MB 를 넘어 중단했다: {command}\n출력을 줄여 다시 실행하라. 앞부분:\n{r.beginning}\n…\n마지막 부분:\n{body[-2000:]}"
    note = f"\n(이 명령이 띄운 프로세스가 아직 돌고 있다: 프로세스 그룹 {r.left_running}. {ends})" if r.left_running else ""
    return f"exit_code={r.code}\n{body}{cut_by_head(r.code)}{note}"


def sync_version(coroutine):
    """Lets sync callers use an async tool."""
    def call(**kwargs):
        return asyncio.run(coroutine(**kwargs))
    return call
