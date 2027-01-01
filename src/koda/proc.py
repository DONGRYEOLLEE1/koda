"""One runner for every shell command the tools start: closed stdin, its own process group, output in a file, and nothing left running when koda ends.

A command of the shell tool that takes longer than expected is not killed. It becomes a job: it goes on, and the agent gets a number to ask for it.
"""
from __future__ import annotations

import asyncio
import atexit
import codecs
import os
import re
import shutil
import signal
import subprocess
import tempfile
import threading
import time
from collections.abc import Awaitable, Callable, Iterator
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path

from .prompts import is_section, note_text, section
from .textfile import decode_lines, printable
from .toolnames import SHELL_TOOLS

MAX_JOBS = 16
_READ_BYTES = 2 * 1024 * 1024       # of an output, as much as anybody reads: the newest part
_POLL_S = 0.1
_WATCHED_BYTES, _WATCH_S = 4096, 0.25          # of an output that somebody watches, and how often they get it
_BRIEF_S = 1.0      # a command that is over by then is not worth a look
_HELD = 12          # letters of a word that could be half a secret
Watch = Callable[[str], Awaitable[None]]
_GRACE_S = 0.5
_ANSI = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)")

_left_running: set[Command] = set()     # commands that run, or have left something running. They end with koda

_EXIT = re.compile(r"exit_code=(-?[0-9]+)(?=\s|$)")


def exit_code(tool: str, output: str) -> int | None:
    """Read only the header koda writes for commands and finished jobs. It can end there or carry a note about intervening edits."""
    if (tool in SHELL_TOOLS or tool == "job") and (match := _EXIT.match(output)):
        with suppress(ValueError):       # damaged records with thousands of digits
            return int(match[1])
    return None


def was_running(tool: str, output: str) -> bool:
    """A fact about the instant of the call. The job may be gone when the user opens the session again."""
    if tool == "job":
        return is_section(output, "command", "job_runs")
    return tool == "run_command" and (is_section(output, "command", "goes_on") or is_section(output, "command", "started"))


@dataclass(frozen=True)
class Result:
    """What became of a command. code None: it goes on as a job, or koda has stopped it because its time was over, or because it printed without end."""

    code: int | None
    output: str
    left_running: int = 0     # process group a finished command left behind (`server &`)
    job: int = 0
    flooded: bool = False

    @property
    def stopped(self) -> bool:
        return self.code is None and not self.job


def _signal(pgid: int, sig: int) -> bool:
    try:
        os.killpg(pgid, sig)
        return True
    except (ProcessLookupError, PermissionError):
        return False


def _decode(data: bytes) -> str:
    """Colours and progress-bar rewrites are dropped."""
    shown = b"\n".join(raw.rstrip(b"\r").rsplit(b"\r", 1)[-1] for raw in data.split(b"\n"))
    return "\n".join(_ANSI.sub("", line) for line in printable(decode_lines(shown)).split("\n")).strip("\n")


def _whole_letters(data: bytes) -> bytes:
    """Without the first bytes of a letter whose others are still to come."""
    decoder = codecs.getincrementaldecoder("utf-8")()
    with suppress(UnicodeDecodeError):          # another encoding
        decoder.decode(data)
        return data[:len(data) - len(decoder.getstate()[0])]
    return data


def _so_far(text: str, ended: bool) -> str:
    """The last word of a line that goes on waits for the rest of it where it could be the first half of a secret, which nobody would know. Bars and rows of dots do not."""
    word = "" if ended or text[-1:].isspace() else (text.split(None) or [""])[-1]
    held = len(word) >= _HELD and any(map(str.isalpha, word)) and any(letter.isdecimal() or letter in ":/_-" for letter in word)
    return text[:len(text) - len(word)] + "…" if held else text


_PROC = Path("/proc")


def _processes() -> Iterator[tuple[int, int, int]]:
    """(number, parent, process group) of all there are. Linux says so itself: a small image has no ps, or one that does not know these columns."""
    if _PROC.is_dir():
        for folder in _PROC.glob("[0-9]*"):
            try:
                # The name in front can hold blanks and brackets.
                state, parent, group, *_ = (folder / "stat").read_text(errors="replace").rpartition(")")[2].split()
                if state != "Z":        # it has ended, and nobody has asked how
                    yield int(folder.name), int(parent), int(group)
            except (OSError, ValueError):       # it has just ended
                pass
        return
    try:
        rows = subprocess.run(["ps", "-axo", "pid=,ppid=,pgid="], capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=2).stdout.splitlines()
    except (OSError, subprocess.SubprocessError):
        return
    for row in rows:
        pid, parent, group = map(int, row.split())
        yield pid, parent, group


def _family(*pids: int) -> dict[int, int]:
    """These processes and everything they started: {pid: process group}."""
    known, children = {}, {}
    for pid, parent, group in _processes():
        known[pid] = group
        children.setdefault(parent, []).append(pid)
    family, todo = {}, list(pids)
    while todo:
        pid = todo.pop()
        family[pid] = known.get(pid, pid)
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
        said = subprocess.run([shutil.which("lsof") or "/usr/sbin/lsof", "-a", "-nP", "-Fpn", *what],
                              capture_output=True, text=True, errors="replace", stdin=subprocess.DEVNULL, timeout=5).stdout
    except (OSError, subprocess.SubprocessError):
        return
    pid = 0
    for line in said.split("\n"):
        if line.startswith("p"):
            pid = int(line[1:])
        elif line.startswith("n"):
            yield pid, line[1:]


_LISTENING = "-iTCP", "-sTCP:LISTEN"


def _listens(*pids: int) -> set[str]:
    """The ports at which these processes, and those they started, take connections."""
    family = _family(*pids)
    if _PROC.is_dir():
        ports = _open_sockets()
        return {ports[f] for pid in family for f in _links(pid, "fd") if f in ports}
    return {name.rpartition(":")[2] for _, name in _lsof(*_LISTENING, "-p", ",".join(map(str, family)))}


def servers_in(folder: Path) -> set[str]:
    """The ports of the servers that work in this folder, whoever has started them: a user runs the back end in a terminal of their own.
    None for the home folder, where every program may be at work."""
    if Path.home().is_relative_to(folder):
        return set()
    if _PROC.is_dir():
        ports = _open_sockets()
        inside = [pid for pid, _, _ in _processes() if any(Path(at).is_relative_to(folder) for at in _links(pid, "cwd"))]
        return {ports[f] for pid in inside for f in _links(pid, "fd") if f in ports}
    listening: dict[int, set[str]] = {}
    for pid, name in _lsof(*_LISTENING):
        listening.setdefault(pid, set()).add(name.rpartition(":")[2])
    if not listening:
        return set()
    places = _lsof("-d", "cwd", "-p", ",".join(map(str, listening)))
    return {port for pid, at in places if Path(at).is_relative_to(folder) for port in listening.get(pid, ())}


def _groups_below(*pids: int) -> set[int]:
    """Process groups of these processes and of all they started. `timeout 600 pytest` moves into one of its own, which a signal to the shell's would miss."""
    return ({*_family(*pids).values()} | set(pids)) - {os.getpgrp(), 0, 1} if pids else set()


def _reap() -> None:
    """koda ends, and with it everything it has started: a server that ignores the first signal would keep its port. Nor does another Ctrl+C keep koda from that."""
    with suppress(ValueError):          # not the main thread
        signal.signal(signal.SIGINT, signal.SIG_IGN)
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


_on_a_signal: list[Callable[[], None]] = []         # what else has to be done before one ends koda


def before_a_signal(do: Callable[[], None]) -> None:
    """It may not wait for long. A terminal that has been cut off, for example, takes nothing any more."""
    _on_a_signal.append(do)


def _end(sig: int, frame) -> None:
    """A closed terminal and a plain kill end a program without its atexit handlers."""
    try:
        for do in (_reap, *_on_a_signal):
            with suppress(Exception):
                do()
    finally:
        _clear()
        signal.signal(sig, signal.SIG_DFL)
        os.kill(os.getpid(), sig)
        os._exit(128 + sig)         # still here: koda is process 1 of a container, which dies of no signal


def _clear() -> None:
    shutil.rmtree(_logs, ignore_errors=True)


def clean_up_at_exit() -> None:
    """For the start of koda: whatever ends it, the commands it has started end too, and then their outputs go."""
    atexit.register(_clear)
    atexit.register(_reap)          # the one registered last runs first
    for sig in (signal.SIGTERM, signal.SIGHUP):
        if signal.getsignal(sig) == signal.SIG_DFL:         # under nohup a hang-up stays ignored
            signal.signal(sig, _end)


def still_up() -> list[str]:
    """The commands that run on now, or have left something that does."""
    return list(dict.fromkeys(" ".join(c.text.split())[:200] for c in list(_left_running) if c.running or c.left_behind()))


_logs = ""         # the folder with the outputs. It goes when koda ends, also when a signal ends it


def _new_log() -> Path:
    """A file for the output of a command. Not in the workspace: `grep -r` would read its own output there, without end. Only the user can read it."""
    global _logs
    if not os.path.isdir(_logs):
        _logs = tempfile.mkdtemp(prefix="koda-")
    fd, path = tempfile.mkstemp(prefix="cmd-", suffix=".log", dir=_logs)
    os.close(fd)
    return Path(path)


class Command:
    """A started command and what it has printed so far. That goes to a file, because a child left in the background would hold a pipe open for good."""

    LOG_BYTES = 64 * 1024 * 1024        # a program may print for days

    def __init__(self, text: str, argv: list[str], cwd: Path, env: dict):
        """text: the line as the agent wrote it."""
        self.text, self.log = text, _new_log()
        self.trimmed = self.stopped = False
        self._out, self._trimming = open(self.log, "a+b"), threading.Lock()        # a: what follows a cut of the file goes to its new end
        try:
            self._proc = subprocess.Popen(argv, cwd=str(cwd), env=env, stdin=subprocess.DEVNULL, stdout=self._out, stderr=subprocess.STDOUT,
                                          start_new_session=True)
        except BaseException:
            self.close()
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
        return not self.running and self.code != 0

    @property
    def seconds(self) -> int:
        return int((self.ended or time.time()) - self.started)

    def _size(self) -> int:
        return os.fstat(self._out.fileno()).st_size

    def output(self) -> str:
        """The newest part of what it has printed."""
        start = max(0, self._size() - _READ_BYTES)
        text = _decode(os.pread(self._out.fileno(), _READ_BYTES, start))
        return f"{note_text('newest_output', megabytes=_READ_BYTES // 1024 // 1024)}\n{text}" if start or self.trimmed else text

    def newest(self) -> str:
        """The end of what it has printed, for somebody who watches it."""
        start = max(0, self._size() - _WATCHED_BYTES)
        data = os.pread(self._out.fileno(), _WATCHED_BYTES, start)
        if start:           # not half a line at its beginning, nor half a state of a progress bar, which writes each over the one before. Else at least not half a secret, which nobody would know
            whole = re.split(rb"[\r\n]", data, maxsplit=1)[1:]
            data = whole[0] if whole and whole[0].strip() else data[_WATCHED_BYTES // 8:]
        return _so_far(_decode(_whole_letters(data)), data.endswith((b"\r", b"\n")))

    def trim(self) -> None:
        """Keeps the output of a program that prints without end from filling the disk."""
        with self._trimming:
            if (size := self._size()) > self.LOG_BYTES:
                newest = os.pread(self._out.fileno(), _READ_BYTES, size - _READ_BYTES)
                os.ftruncate(self._out.fileno(), 0)
                os.write(self._out.fileno(), newest)
                self.trimmed = True

    async def wait(self, seconds: float, much: bool = True, watch: Watch | None = None) -> bool:
        """Whether it has ended within this time. much: whether it may print more than LOG_BYTES meanwhile. watch: gets the end of its output as that grows."""
        end, pause, seen, look = time.monotonic() + seconds, 0.005, 0, time.monotonic() + _BRIEF_S
        while self.running:
            self.trim()
            if watch and time.monotonic() >= look and (size := self._size()) != seen:
                seen, look = size, time.monotonic() + _WATCH_S
                await watch(self.newest())
            if time.monotonic() >= end or self.trimmed and not much:
                return False
            await asyncio.sleep(pause)
            pause = min(_POLL_S, pause * 1.5)
        return True

    async def stop(self) -> None:
        """SIGTERM, a short grace period, then SIGKILL for the command and everything it started."""
        if not self.running and not self.left_behind():
            return
        self.stopped, groups = True, {self.pid}
        try:
            groups |= _groups_below(self.pid)       # a second Ctrl+C can come while it looks for them
            alive = [g for g in groups if _signal(g, signal.SIGTERM)]
            end = time.monotonic() + _GRACE_S
            while any(_signal(g, 0) for g in alive) and time.monotonic() < end:
                self._proc.poll()       # a child nobody waits for would look alive for ever
                await asyncio.sleep(0.02)
        finally:
            for _ in range(2):          # what a shell was just starting as it was killed is there only afterwards
                for group in groups:
                    _signal(group, signal.SIGKILL)
                self._proc.wait()
            _left_running.discard(self)
            self.ended = self.ended or time.time()

    def left_behind(self) -> int:
        """The process group, when a finished command left something running in it (`server &`)."""
        if _signal(self.pid, 0) and (not _PROC.is_dir() or any(group == self.pid for _, _, group in _processes())):       # Linux finds a group of zombies too
            return self.pid
        _left_running.discard(self)
        return 0

    def close(self) -> None:
        with self._trimming:        # or the thread that trims would cut whatever file gets this number next
            self._out.close()
        self.log.unlink(missing_ok=True)


@dataclass(eq=False)
class Job:
    """A command that goes on behind its call."""

    id: int
    command: Command
    background: bool            # it may run on: nobody waits for it, it outlives the turn, and what changes meanwhile is not its work

    @property
    def text(self) -> str:
        return self.command.text

    @property
    def wanted(self) -> bool:
        """Whether an answer has to wait for its result."""
        return not self.background

    def __str__(self) -> str:
        c = self.command
        line = " ".join(self.text.split())[:160]
        return section("command", "job_runs" if c.running else "job_ended", job=self.id, seconds=c.seconds, code=c.code, command=line)


class Jobs:
    """The commands of one session that go on after their call has returned."""

    _LOOK_S = 0.2       # between two looks at the logs. `yes` writes more than a gigabyte a second

    def __init__(self) -> None:
        self._jobs: dict[int, Job] = {}
        self._last = 0
        self._left: list[Command] = []      # those that have ended and left something running, `server &`
        self._watcher: threading.Thread | None = None
        self.until_answer = False           # koda ends with the answer, as `koda run` does, and these with it

    def _keep(self, command: Command, background: bool) -> Job:
        self._last += 1
        self._jobs[self._last] = job = Job(self._last, command, background)
        self._watch()
        return job

    def _watch(self) -> None:
        """Looks after the logs for as long as something runs."""
        def look() -> None:
            while commands := [*(j.command for j in self.running()), *self._behind()]:
                for command in commands:
                    try:
                        command.trim()
                    except (OSError, ValueError):       # it has just ended and been read
                        pass
                time.sleep(self._LOOK_S)

        if self._watcher is None or not self._watcher.is_alive():
            self._watcher = threading.Thread(target=look, daemon=True, name="koda-logs")
            self._watcher.start()

    def _behind(self) -> list[Command]:
        """The commands that have ended and left something running. What it prints still goes to their log, so that stays as long."""
        for command in [c for c in list(self._left) if not c.left_behind()]:
            self._left.remove(command)
            command.close()
        return list(self._left)

    @property
    def at_rest(self) -> bool:
        """Whether nothing that the session has started can still change a file."""
        return not self.running() and not self._behind()

    def ports(self) -> set[str]:
        """Where the servers of this session take connections."""
        groups = {command.pid for command in (*(j.command for j in self.all()), *self._left) if command.running or command.left_behind()}
        return _listens(*groups, *(pid for pid, _, group in _processes() if group in groups)) if groups else set()

    def give_up(self) -> None:
        """Nobody waits any more for what runs now."""
        for job in self.running():
            job.background = True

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
            raise ValueError(section("command", "too_many", most=MAX_JOBS))
        return self._keep(Command(text, argv, cwd, env), background=True)

    async def run(self, text: str, argv: list[str], cwd: Path, env: dict, seconds: float, stop: bool = False, watch: Watch | None = None) -> Result:
        """A command that should end. One that takes longer goes on as a job, or is stopped where there are too many. One that prints without end is stopped.
        stop: nobody could ask for it later. watch: see Command.wait."""
        command = Command(text, argv, cwd, env)
        try:
            ended = await command.wait(seconds, much=False, watch=watch)
            if not ended and not stop and not command.trimmed and not self._full():
                return Result(None, command.output(), job=self._keep(command, background=False).id)
            if not ended:
                await command.stop()
        except asyncio.CancelledError:
            await command.stop()
            command.close()
            raise
        result = Result(command.code if ended else None, command.output(), command.left_behind() if ended else 0, flooded=not ended and command.trimmed)
        self._leave(command)
        return result

    def _leave(self, command: Command) -> None:
        """It is over. Its log goes, unless something it has left behind still writes there."""
        if command.left_behind():
            self._left.append(command)
            self._watch()
        else:
            command.close()

    def forget(self, job: Job) -> None:
        """A job that ended and whose result has been read."""
        if self._jobs.pop(job.id, None):
            self._leave(job.command)

    async def stop(self, job: Job) -> None:
        await job.command.stop()

    async def stop_slow(self) -> None:
        """The user stopped the turn: what only runs on because it was slow has no purpose any more."""
        for job in self.running():
            if not job.background:
                await job.command.stop()
                self.forget(job)
