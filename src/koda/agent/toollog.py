from __future__ import annotations

import asyncio
import json
import os
import re
import time
from contextlib import suppress
from pathlib import Path
from typing import NamedTuple
from uuid import uuid4

from langchain_core.callbacks import BaseCallbackHandler

from ..approvals import acts_on_a_server, check_result, is_read_only
from ..artifacts import redact
from ..config import store_of
from ..files import content_id, fold, folders, trail
from ..notes import DECLINED, SUB_AGENTS
from ..textfile import printable
from ..tools import SAFE_TOOLS
from ..transcript import text_of
from ..ways import why
from ..workspace import Workspace

_ARG_LIMIT = 200
_CMD_HEAD, _CMD_TAIL = 200, 120      # of a longer command both ends: the check behind a long script was taken for one that nobody had run
_OUT_LIMIT = 160      # 도구 출력 요약 한 건
_SHELL_OUT_LIMIT = 280
_BLOCK_LIMIT = 9000   # evidence block, newest calls first
_LOOKUP_LIMIT = 3000  # share of the block that reads and searches may take from edits and commands
_BRIEF_LIMIT = 3000   # for older edits and commands, named without their output
_DIGEST_LIMIT = 900
_HEAD_LIMIT = 200             # first output line of a screen tool call in the timeline
_SCREEN_OUT_LIMIT = 600       # the last screen_diff output is kept whole for the verifier
_SCREEN_TIMELINE_LIMIT = 30
_FAILED = ("오류:", "실패:", "실패(", "거부됨", "실행하지 않음")   # how koda's tools and gates report a call that did not do its job
_EXIT = re.compile(r"^exit_code=(-?\d+)\n")
_EXIT_IN_SUMMARY = re.compile(r"^exit_code=(-?\d+)")
_JOB_STARTED = re.compile(r"^(?:아직 실행 중이다\(|뒤에서 실행을 시작했다: )작업 (\d+)")
_JOB_DONE = re.compile(r"^(exit_code=-?\d+\n)\[작업 (\d+): (\".*\")\] \d+초\n")
_RENDERS_DIR = ".koda/renders/"
_RENDER_HEAD = re.compile(r"렌더 완료 · (\S+\.png)")   # the path on the first line is the render's canonical name
_RENDER_SUFFIXES = (".parse.json", ".dom.json", ".meta.json", ".png")

SCREEN_TOOLS = ("render_page", "parse_screen", "screen_diff")
EDIT_TOOLS = ("write_file", "edit_file", "multi_edit", "patch_file", "delete_path", "create_dir")
SHELL_TOOLS = ("run_command", "run_readonly_command")
_last: dict[tuple, tuple] = {}      # (workspace, file): (log, content, time) of the edit tool that was last at it. Sessions work side by side in one folder
_LOOKUP_TOOLS = ("read_file", "search_text", "list_files", "run_readonly_command", "read_artifact", "explore", "skill")


def _cut(text: str, limit: int) -> str:
    return text[:limit] + "…" if len(text) > limit else text


def _command(cmd) -> str:
    text = " ".join(str(cmd).split())
    return text if len(text) <= _CMD_HEAD + _CMD_TAIL else f"{text[:_CMD_HEAD]} … {text[-_CMD_TAIL:]}"


def _brief(name: str, args) -> str:
    """One-line argument summary. It is verification evidence, so the target must survive uncut."""
    args = args if isinstance(args, dict) else {}
    if name in ("run_command", "run_readonly_command"):
        return _command(args.get("command") or "")
    target = ""
    for key in ("path", "target", "query", "question", "request", "title"):
        if args.get(key):
            target = str(args[key])
            break
    if not target and (args.get("before") or args.get("after")):
        target = f"{args.get('before') or ''} vs {args.get('after') or ''}"
    if target and args.get("name"):
        target += f" → {args['name']}"
    return _cut(target, _ARG_LIMIT)


def _text(output) -> str:
    content = getattr(output, "content", output)
    text = content if isinstance(content, str) else text_of(content) or str(content)        # tools of servers give a list of blocks
    return redact(printable(text))[0]


def _outcome(text: str, name: str = "") -> str:
    """Tool output summary. For side effects outside files (killed processes, started services) this is the only evidence."""
    prefix = ""
    if m := _EXIT.match(text):
        prefix, text = f"exit_code={m.group(1)} · ", text[m.end():]
    lines = [" ".join(ln.split()) for ln in text.splitlines()
             if ln.strip() and ln.strip() not in ("stdout:", "stderr:")]
    if not lines:
        return prefix or "(출력 없음)"
    if name in SHELL_TOOLS and len(lines) > 3:      # a test run or a build reports at the end
        head, tail = _cut(lines[0], 80), " / ".join(lines[-3:])
        return f"{prefix}{head} … {tail[-(_SHELL_OUT_LIMIT - len(head)):]}"
    return prefix + _cut(" / ".join(lines[:3]), _OUT_LIMIT)


def is_error(text: str) -> bool:
    return text.lstrip().startswith(_FAILED)


def _head(text: str) -> str:
    first = (text.strip().splitlines() or [""])[0]
    return _cut(" ".join(first.split()), _HEAD_LIMIT)


def _render_stem(path: str) -> str:
    """'.koda/renders/before.png', '.koda/renders/before.dom.json' -> 'before'. Not a render: ''."""
    path = path.strip()
    if not path.startswith(_RENDERS_DIR):
        return ""
    base = path[len(_RENDERS_DIR):]
    for suffix in _RENDER_SUFFIXES:
        if base.endswith(suffix):
            return base[: -len(suffix)]
    return ""


class ScreenCall(NamedTuple):
    """One screen tool call in the timeline. ordinal is the call's position among every tool call of the turn."""

    ordinal: int
    name: str
    arg: str
    ok: bool
    head: str
    output: str


class Sight(NamedTuple):
    """A call of an edit tool, from the file's side: what it found there and what it left, as files.content_id says it. None: the log cannot know."""

    found: str | None
    times: list[tuple[float, float]]        # files.trail when it was found
    left: str | None
    start: float
    end: float


ME = f"{os.getpid()}-{time.time_ns() // 1_000_000}"         # this process. Its number alone is given to another one some day
_KEPT_S = 14 * 86400        # so long after a crash a turn can still be taken back


def _tell_others(root: Path, turn: str, path: str, sight: Sight) -> None:
    """Every koda process has a file with what its edit tools did, for the others that work in the same folder, and for the next one should this be killed."""
    try:
        folder = store_of(root) / "edits"
        folder.mkdir(parents=True, exist_ok=True)
        with open(folder / f"{ME}.jsonl", "a", encoding="utf-8") as f:
            f.write(json.dumps([sight.end, path, sight.left, sight.found, sight.start, turn]) + "\n")
    except OSError:
        pass


def _left_by_others(root: Path, since: float) -> dict[str, str | None]:
    """{path: the content that another koda process has left there last, since that time}."""
    rows = []
    try:
        files = [(p, p.stat().st_mtime) for p in (store_of(root) / "edits").glob("*.jsonl") if p.stem != ME]
        for p, changed in files:
            if changed < time.time() - _KEPT_S:
                p.unlink(missing_ok=True)
            elif changed >= since:
                rows += [(at, fold(name), left) for at, name, left, *_ in map(json.loads, p.read_text(encoding="utf-8").splitlines()) if at >= since]
    except (OSError, ValueError):
        pass
    return {name: left for _, name, left in sorted(rows, key=lambda row: row[0])}


class ToolLog(BaseCallbackHandler):
    """Records the tools that actually ran this turn and their output. The verifier's evidence and the no-tool gate read it.

    calls holds every call in completion order as (tool, args, ok, output summary); a call's ordinal is
    its 1-based position in that list. screen_calls keeps the screen tools apart with their full output.
    """

    def __init__(self, root: str | Path | None = None) -> None:
        """root: the workspace. With it the log also sees what the edit tools do to their files."""
        self.root, self.id = Path(root).resolve() if root else None, uuid4().hex[:12]
        self.began = time.time()
        self.calls: list[tuple[str, str, bool, str]] = []
        self.runs: list[tuple[str, int, str] | None] = []       # what koda learns about the project from, see ways.found()
        self.refused: list[tuple[str, str, str]] = []        # (tool, argument, who or what stopped it); these calls never ran
        self.screen_calls: list[ScreenCall] = []
        self.checkpoint = None      # the workspace before the turn (Checkpoints.take), set by an edit turn
        self.blind = False          # whether commands of the turn may have changed something that this log does not know
        self._pending: dict[str, tuple[str, str]] = {}
        self._commands: dict[str, str] = {}         # shell commands in full; calls only keep their beginning
        self._full: dict[int, str] = {}             # ... by position in calls
        self._spans: dict[str, tuple[float, float | None, bool]] = {}       # start, end and whether it only reads, of the commands and the tools of servers
        self._sights: dict[str, list[Sight]] = {}
        self.along: dict[str, tuple[str, str]] = {}         # what it has moved without a snapshot, as in checkpoint.Work.along
        self.returned: set[str] = set()             # paths the undo tool has been at, letter by letter: two names can differ in their case alone
        self._looks: dict[str, tuple[str, Sight]] = {}      # edit tools at work
        self._folders, self._looked = None, 0.0     # files.folders at the last look, and when that was
        self._movers: set[str] = set()              # calls at work that may move or make folders
        self._placed: dict[str, list[tuple[float, float, bool | None]]] = {}         # folders that have come to their place in this turn: between which two looks, and whether it was the turn, None when that has to be asked
        self._foreign: set[int] = set()             # folders somebody else has brought into the project meanwhile
        self.jobs = None            # proc.Jobs of the session: commands that went on after their call
        self._started: dict[int, int] = {}          # number of a job: how many calls the turn had made when it began
        self._others, self._asked = {}, 0.0         # what other koda processes have left in the files, and when they were asked
        self._since: dict[int, int] = {}            # position in calls of its result: the same number, -1 for a job of an earlier turn

    @classmethod
    def rescued(cls, root: str | Path, checkpoint: str, by: str, turn: str, began: float) -> ToolLog:
        """The log of a turn whose koda was killed, as far as it had told the others of it: what its edit tools did, those of its sub-agents too. Of commands it knows nothing, so what they have changed counts as somebody else's."""
        log = cls(root)
        log.checkpoint, log.began, log.blind = checkpoint, began, True
        with suppress(OSError, ValueError):
            for line in (store_of(log.root) / "edits" / f"{by}.jsonl").read_text(encoding="utf-8").splitlines():
                end, path, left, found, start, whose = json.loads(line)
                if whose == turn:
                    log._sights.setdefault(path, []).append(Sight(found, [], left, start, end))
        return log

    def on_tool_start(self, serialized, input_str, *, run_id=None, inputs=None, metadata=None, **kwargs) -> None:
        name, call, now = (serialized or {}).get("name") or "tool", str(run_id), time.time()
        args = inputs if isinstance(inputs, dict) else {}
        self._pending[call] = (name, _brief(name, inputs))
        if name in SHELL_TOOLS:
            self._commands[call] = str(args.get("command") or "")
        if name in EDIT_TOOLS:
            path = self._place(name, str(args.get("path") or ""))
            if self._in_project(path):
                if self.root and (self._folders is None or name == "create_dir" or not (self.root / path).parent.is_dir()):
                    now = self._watch(call)
                self._looks[call] = path, Sight(self._content(path), trail(self.root, path) if self.root else [], None, now, now)
        elif name != "undo" and (name not in SAFE_TOOLS or acts_on_a_server(name, args)):      # undo says of each file what it did
            only_reads = any(is_read_only(self._commands[call], root) for root in (None, self.root)) if name == "run_command" else bool((metadata or {}).get("readOnlyHint"))
            self._spans[call] = now if only_reads else self._watch(call), None, only_reads

    def _watch(self, call: str) -> float:
        """Looks before a call that may move or make folders, and says when it begins."""
        self.look()
        self._movers.add(call)
        return time.time()

    def look(self, at_work: bool = False) -> None:
        """Sees where the folders are. One that is new, or somewhere else than at the last look, was put there by whoever was at work in between. Its times stop telling that as soon as anything is written into it."""
        if not self.root or self._looked < 0:
            return
        before, since = self._folders, self._looked
        self._folders, self._looked = folders(self.root), time.time()
        if self._folders is None:       # too many: the times have to do from now on
            self._folders, self._looked = {}, -1.0
        elif before is not None:
            if not at_work and not any(end >= since for _, end in self.busy()):
                self._foreign |= self._folders.keys() - before.keys()
            for number, path in self._folders.items():
                if before.get(number) != path:
                    self._placed.setdefault(path, []).append((since, self._looked, False if number in self._foreign else at_work or None))

    def placed(self, folder: str, until: float = float("inf")) -> bool | None:
        """Whether it was this turn that has put a folder where it is, or was at that time. None when nobody has, or when only the times can tell: a command was at work for a part of the time between two looks."""
        for since, at, ours in reversed(self._placed.get(folder, ())):
            if at <= until:
                spans = [(start, end) for start, end in self.busy() if start < at and end >= since] if ours is None else []         # asked now: a command that runs on counts once it is known how it has ended
                return ours if ours is not None else False if not spans else True if any(start <= since and end >= at for start, end in spans) else None
        return None

    def _place(self, name: str, path: str) -> str:
        """The file an edit tool will change, relative to the workspace. delete_path takes a link itself, the others what it points to."""
        if self.root is None:
            return path
        p = Workspace(self.root).place(path)
        try:
            p = p.parent.resolve() / p.name if name == "delete_path" else p.resolve()
        except (OSError, ValueError, RuntimeError):
            pass
        return os.path.relpath(p, self.root)

    @staticmethod
    def _in_project(place: str) -> bool:
        """Not a helper script in the temp folder, which changes nothing of the project."""
        return place.split(os.sep)[0] != ".."

    def _content(self, path: str) -> str | None:
        return content_id(self.root / path) if self.root else None

    def _done(self, run_id, ok: bool) -> None:
        call, now = str(run_id), time.time()
        if span := self._spans.get(call):
            self._spans[call] = span[0], now, span[2]
        if call in self._movers:
            self._movers.discard(call)
            self.look(True)
        if look := self._looks.pop(call, None):
            path, sight = look
            left = self._content(path)
            if left != sight.found or (left is None and ok):
                self._sights.setdefault(path, []).append(seen := sight._replace(left=left, end=now))
                _last[self.root, fold(path)] = self, left, now
                if self.root:
                    _tell_others(self.root, self.id, path, seen)

    def was_put_back(self, path: str, found: str, start: float) -> None:
        """The undo tool has been at this file, which is as certain as a call of an edit tool."""
        path, now = path.rstrip("/"), time.time()
        left = self._content(path)
        self._sights.setdefault(path, []).append(seen := Sight(found, [], left, start, now))
        self.returned.add(path)
        _last[self.root, fold(path)] = self, left, now
        _tell_others(self.root, self.id, path, seen)

    @property
    def sights(self) -> dict[str, list[Sight]]:
        """What the edit tools changed, by path and in order. A call that was cut off may have changed its file or not."""
        out = {path: list(sights) for path, sights in self._sights.items()}
        for path, sight in self._looks.values():
            out.setdefault(path, []).append(sight._replace(end=time.time()))
        return out

    def left_by_another(self, path: str, content: str) -> bool:
        """Whether an edit tool of another session has put this content there since the turn began."""
        log, left, at = _last.get((self.root, fold(path)), (self, "", 0.0))
        if log is not self and left == content and at >= self.began:
            return True
        if self.root and time.time() - self._asked > 1:         # once for all the files of a turn
            self._others, self._asked = _left_by_others(self.root, self.began), time.time()
        return self._others.get(fold(path), self) == content

    def busy(self) -> list[tuple[float, float]]:
        """When commands and tools of servers were at work, which can change any file, also behind their call. One that only reads is left out: what changed meanwhile was the user or another session. One that was cancelled counts until now."""
        now = time.time()
        spans = [(start, end or now, only_reads) for start, end, only_reads in self._spans.values()]
        out = [(start, end) for start, end, only_reads in spans if not only_reads]
        if self.jobs:
            idle = [(start, end) for start, end, only_reads in spans if only_reads] + [(j.command.started, j.command.started) for j in self.jobs.all() if is_read_only(j.text)]
            out += [(max(start, self.began), end or now) for start, end in self.jobs.busy() if (end or now) >= self.began and not any(a <= start <= b for a, b in idle)]
        return out

    def on_tool_end(self, output, *, run_id=None, **kwargs) -> None:
        text = _text(output)
        self._done(run_id, not is_error(text))
        if entry := self._pending.pop(str(run_id), None):
            command = self._commands.pop(str(run_id), entry[1])
            if self.job_done(text):
                return
            if m := _JOB_STARTED.match(text):
                self._started[int(m.group(1))] = len(self.calls)
            self._full[len(self.calls)] = command
            self._record(entry, not is_error(text), _outcome(text, entry[0]), text)

    def job_done(self, report: str) -> bool:
        """Takes the end of a command that was started earlier for the result of that command. False when the text is something else."""
        m = _JOB_DONE.match(report)
        if not m:
            return False
        command, text = json.loads(m.group(3)), m.group(1) + report[m.end():]
        self._full[len(self.calls)], self._since[len(self.calls)] = command, self._started.get(int(m.group(2)), -1)
        self._record(("run_command", _command(command)), not is_error(text), _outcome(text, "run_command"), text)
        return True

    def on_tool_error(self, error, *, run_id=None, **kwargs) -> None:
        if isinstance(error, asyncio.CancelledError):
            return          # it stays among those that were stopped halfway. Older versions of langchain-core do not tell of it
        self._done(run_id, False)
        if entry := self._pending.pop(str(run_id), None):
            message = f"{type(error).__name__}: {error}"
            self._record(entry, False, message[:_OUT_LIMIT], message)

    def _record(self, entry: tuple[str, str], ok: bool, summary: str, text: str) -> None:
        name, arg = entry
        self.calls.append((name, arg, ok, summary))
        if name == "run_command" and (m := _EXIT.match(text)):
            self.runs.append((self._full.get(len(self.calls) - 1, arg), int(m.group(1)), why(text[m.end():]) if int(m.group(1)) else ""))
        elif name in EDIT_TOOLS and ok:
            self.runs.append(None)
        if name in SCREEN_TOOLS:
            self.screen_calls.append(
                ScreenCall(len(self.calls), name, arg, ok, _head(text), _cut(text.strip(), _SCREEN_OUT_LIMIT)))

    def refuse(self, call: dict, why: str) -> None:
        """A gate stopped this call. Without a record a declined call looks like an agent that did not try."""
        name = call.get("name") or "tool"
        self.refused.append((name, _brief(name, call.get("args")), why))

    @property
    def declined(self) -> bool:
        return any(why == DECLINED for _, _, why in self.refused)

    def names(self, folder: str) -> bool:
        """Whether a call of the turn speaks of a folder."""
        name = re.escape(folder.rstrip("/").rpartition("/")[2])
        return any(re.search(rf"(?<![\w.-]){name}(?![\w.-])", text) for text in [*self._commands.values(), *self._full.values(), *(arg for _, arg, *_ in self.calls)])

    def commands_that_write(self) -> list[str]:
        """Shell commands of the turn that may have changed files. A job of an earlier turn is not its work, although its end is on record here."""
        return [arg for i, (name, arg, *_) in enumerate(self.calls) if name == "run_command" and self._since.get(i) != -1 and not is_read_only(self._full.get(i, arg))]

    def _edits(self) -> list[int]:
        """Positions in calls of the edit tools that changed the project."""
        return [i for i, (name, arg, ok, _) in enumerate(self.calls) if name in EDIT_TOOLS and ok and self._in_project(self._place(name, arg))]

    def _changes(self) -> list[int]:
        """The same with what the undo tool has put back."""
        return sorted([*self._edits(), *(i for i, (name, _, ok, out) in enumerate(self.calls) if name == "undo" and out in self.put_back)])

    @property
    def edited(self) -> list[str]:
        """Paths changed through the edit tools, in order, each once."""
        return list(dict.fromkeys(self.calls[i][1] for i in self._edits()))

    @property
    def put_back(self) -> list[str]:
        """What the undo tool has reported, of the calls that put files back."""
        return [out for name, _, ok, out in self.calls if name == "undo" and ok and out.startswith("되돌림")]

    def last_check(self) -> str:
        """The newest test, lint or build, with what its exit code and its place in the turn say. Facts for the verifier, so nothing is guessed: "" when there was none."""
        found = None
        for i, (name, arg, ok, summary) in enumerate(self.calls):
            if name == "run_command" and (m := _EXIT_IN_SUMMARY.match(summary)) and (says := check_result(self._full.get(i, arg), int(m.group(1)))):
                found = i, arg, m.group(0) if says == "decides" else "종료코드만으로는 결과를 알 수 없어 출력으로 봐야 함"
        if not found:
            return ""
        at, arg, outcome = found
        edits = self._changes()
        others = sum(name == "run_command" and not is_read_only(self._full.get(i, a)) and not check_result(self._full.get(i, a)) for i, (name, a, *_) in enumerate(self.calls) if i > at)
        later = list(dict.fromkeys(self.calls[i][1] if self.calls[i][0] in EDIT_TOOLS else "undo 가 되돌린 파일" for i in edits if i > self._since.get(at, at)))
        place = "수정 도구 호출이 없었음" if not edits else "마지막 수정 이후에 실행됨" if not later else f"그 뒤에 파일이 더 수정됨: {', '.join(later[:5])}" + (f" 외 {len(later) - 5}개" if len(later) > 5 else "")
        return f"{arg} → {outcome}, {place}" + (f". 그 뒤 다른 명령이 {others}건 더 실행됨" if others else "")

    def digest(self) -> str:
        """What this turn really did, for the next turn. Written by koda, so it cannot claim work that did not happen."""
        parts = []
        if self.edited:
            parts.append("수정한 파일: " + ", ".join(self.edited))
        parts += [_cut(out, _OUT_LIMIT) for out in self.put_back]
        commands = [f"`{_cut(arg, 90)}` ({m.group(0)})" if (m := _EXIT_IN_SUMMARY.match(out)) else f"`{_cut(arg, 90)}`"
                    for name, arg, _, out in self.calls if name == "run_command"]
        if commands:
            parts.append(("실행한 명령: " if len(commands) <= 5 else f"실행한 명령 {len(commands)}건 중 마지막 5건: ") + ", ".join(commands[-5:]))
        if cut_off := [f"`{_cut(arg, 90)}`" for name, arg in self._pending.values() if name not in (*_LOOKUP_TOOLS, *SUB_AGENTS)]:         # of a sub-agent its own calls stand here
            parts.append("도중에 멈춘 호출(어디까지 됐는지 모른다): " + ", ".join(cut_off[:3]))
        if looked := sum(name in _LOOKUP_TOOLS for name, *_ in self.calls):
            parts.append(f"읽기·검색 {looked}회")
        if stopped := [f"{name}({_cut(arg, 60)})" for name, arg, why in self.refused if why == DECLINED]:
            parts.append("사용자가 거부한 호출: " + ", ".join(stopped[:3]))
        return _cut(" · ".join(parts), _DIGEST_LIMIT)

    @property
    def first_edit_ordinal(self) -> int:
        """Ordinal of the first edit, 0 when the turn edited nothing."""
        return next((i + 1 for i in self._edits()), 0)

    def summary(self) -> str:
        """'run_command×5 · edit_file×2' 꼴 집계. 히스토리에 남길 한 줄."""
        counts: dict[str, int] = {}
        for call in self.calls:
            counts[call[0]] = counts.get(call[0], 0) + 1
        return " · ".join(f"{n}×{c}" if c > 1 else n for n, c in counts.items())

    def evidence(self) -> str:
        """The observation record for the verifier: each command with its output, then the screen evidence block."""
        if not self.calls:
            block = "(없음: 이 턴에서 실행된 도구가 하나도 없다)"
        else:
            lines = [f"- #{i} {name}({arg})\n  → {'성공' if ok else '실패'}: {out}"
                     for i, (name, arg, ok, out) in enumerate(self.calls, 1)]
            if (changes := self._changes()) and changes[-1] + 1 < len(lines) and any(name == "run_command" for name, *_ in self.calls[:changes[-1]]):
                lines[changes[-1]] += "\n(마지막 수정이다. 이 위에 있는 실행의 출력은 고치기 전의 상태이고, 지금 상태를 보여 주는 것은 아래의 실행이다)"        # the fault an agent has reproduced before it was mended was taken for one that is still there
            block = self._fit(lines)
        for name, arg, why in self.refused[-10:]:
            block += f"\n- (실행되지 않음) {name}({arg}): {why}"
        if check := self.last_check():
            block += f"\n\n[마지막 확인 명령] {check}"
        return block + "\n\n" + self.screen_evidence()

    def _fit(self, lines: list[str]) -> str:
        """Newest calls first, because the last edits and checks decide the verdict. Older edits and commands lose their output before they are left out, and what is left out is counted: an honest answer may speak of it."""
        kept, size, brief, full = [], 0, 0, False
        dropped = {"수정": 0, "명령": 0, "읽기·검색": 0}
        for i in range(len(lines) - 1, -1, -1):
            name, arg, ok, _ = self.calls[i]
            lookup = name in _LOOKUP_TOOLS
            full = full or size + len(lines[i]) > _BLOCK_LIMIT
            if not full and not (lookup and size > _LOOKUP_LIMIT):
                kept.append(lines[i])
                size += len(lines[i])
                continue
            short = f"- #{i + 1} {name}({arg}) → {'성공' if ok else '실패'} (출력 생략)"
            if not lookup and brief + len(short) <= _BRIEF_LIMIT:
                kept.append(short)
                brief += len(short)
            else:
                dropped["읽기·검색" if lookup else "수정" if name in EDIT_TOOLS else "명령"] += 1
        left_out = ", ".join(f"{kind} {n}건" for kind, n in dropped.items() if n)
        note = f"(길이 때문에 뺀 앞선 호출: {left_out}. 실행되지 않았다는 뜻이 아니다)\n" if left_out else ""
        return note + "\n".join(reversed(kept))

    def screen_evidence(self) -> str:
        """The [화면 증거] block: counts, whether a baseline render preceded the first edit, the timeline, and the diffs."""
        lines = ["[화면 증거]"]
        if not self.screen_calls:
            lines.append("(없음: 이 턴에서 화면 도구 호출이 없다)")
            return "\n".join(lines)
        counts = {name: [0, 0] for name in SCREEN_TOOLS}
        for call in self.screen_calls:
            counts[call.name][0 if call.ok else 1] += 1
        lines.append(" · ".join(f"{n} 성공 {counts[n][0]}/실패 {counts[n][1]}" for n in SCREEN_TOOLS))
        first_edit = self.first_edit_ordinal
        if not first_edit:
            lines.append("기준 렌더: 편집 없음")
        else:
            lines.append(self._baseline_line(first_edit))
        for call in self.screen_calls[:_SCREEN_TIMELINE_LIMIT]:
            lines.append(f"#{call.ordinal} {call.name}({call.arg}) {'성공' if call.ok else '실패'}: {call.head}")
        if len(self.screen_calls) > _SCREEN_TIMELINE_LIMIT:
            lines.append(f"... 외 {len(self.screen_calls) - _SCREEN_TIMELINE_LIMIT}건")
        diffs = [c for c in self.screen_calls if c.name == "screen_diff"]
        if diffs:
            lines.append(f"첫 screen_diff(#{diffs[0].ordinal}): {diffs[0].head}")
            lines.append(f"마지막 screen_diff(#{diffs[-1].ordinal}) 전문:")
            lines.append(diffs[-1].output)
        return "\n".join(lines)

    def _baseline_line(self, first_edit: int) -> str:
        """Whether the render the last screen_diff compared against was taken before the first edit.

        The baseline is the last successful render_page, before that diff, whose output names the
        diff's `before` render. A render of the same name taken after the first edit overwrites the
        files, so an earlier one no longer counts. Without a diff on a render, any successful
        render_page before the first edit is reported.
        """
        renders = [c for c in self.screen_calls if c.name == "render_page" and c.ok]
        diffs = [c for c in self.screen_calls if c.name == "screen_diff"]
        prefix = f"기준 렌더: 첫 편집(#{first_edit}) 이전 render_page 호출 "
        stem = _render_stem(diffs[-1].arg.split(" vs ")[0]) if diffs else ""
        if stem:
            same = [c for c in renders if c.ordinal < diffs[-1].ordinal
                    and _render_stem((_RENDER_HEAD.search(c.head) or [None, ""])[1]) == stem]
            if not same:
                return prefix + "없음"
            if same[-1].ordinal < first_edit:
                return prefix + f"있음(#{same[-1].ordinal})"
            return prefix + f"없음(비교 기준으로 쓴 렌더가 첫 편집 뒤의 #{same[-1].ordinal})"
        baseline = next((c for c in renders if c.ordinal < first_edit), None)
        return prefix + (f"있음(#{baseline.ordinal})" if baseline else "없음")
