"""The shell of the agent, that of an explorer, and the jobs that go on behind a call. The texts stand in prompts/command.md and prompts/tools/."""
from __future__ import annotations

import json
import os
import shutil
import signal
import sys
from contextlib import suppress
from typing import Annotated, Literal

from langchain_core.callbacks import adispatch_custom_event
from langchain_core.tools import ToolException, tool
from pydantic import Field

from .. import proc
from ..approvals import is_read_only
from ..config import load_model_settings
from ..denygate import check_command
from ..notes import OUTPUT
from ..prompts import load_prompt, note_text, section
from ..workspace import Workspace
from .sandbox import _bwrap_prefix, readonly_prefix, sealed_prefix

_LONGEST_S = 600        # of one call. What takes longer goes on as a job
Seconds = Annotated[int, Field(ge=1, le=_LONGEST_S)]
_BASH = shutil.which("bash") or shutil.which("sh") or "sh"      # found once in koda's own PATH, not in one that begins in a project. Alpine has no bash

# Nobody can answer a prompt or save an editor buffer behind a tool call. And Python would hold back until the end what it writes into a file.
_NON_INTERACTIVE = {"GIT_TERMINAL_PROMPT": "0", "GIT_EDITOR": "true", "PYTHONUNBUFFERED": "1"}

# With these no repository makes git start a program when it only shows something. One that looks like a bare one can come with any clone.
_GIT_STARTS_NOTHING = {
    "safe.bareRepository": "explicit",
    "core.fsmonitor": "false",
    "core.hooksPath": os.devnull,
    "log.showSignature": "false",
}


def command_env() -> dict[str, str]:
    """For a command somebody has agreed to: what the user has. Not koda's own virtual environment, whose python would be taken for the project's."""
    env = {**os.environ, **_NON_INTERACTIVE}
    if env.get("VIRTUAL_ENV") == sys.prefix:
        del env["VIRTUAL_ENV"]
        env["PATH"] = os.pathsep.join(p for p in env.get("PATH", "").split(os.pathsep) if p != os.path.join(sys.prefix, "bin"))
    return env


def _shell(reads: bool = False) -> list[str]:
    """What runs a line. With pipefail, or `pytest | tail` would have gone well whatever pytest says. reads: the line only looks at things, and there
    `grep … | head -3 && …` would end at the head, which stops the grep."""
    return [_BASH, *(("-o", "pipefail") if _BASH.endswith("bash") and not reads else ()), "-c"]


def unasked_env(ws: Workspace, sealed: bool = False) -> dict[str, str]:
    """For a command nobody was asked about: where programs and the home folder are, the user's language and time, and no key of koda's.
    Nothing of the workspace decides which programs those are, unless they are sealed off."""
    own = {name: value for name, value in command_env().items() if name in ("PATH", "HOME", "LANG", "TZ") or name.startswith("LC_")}
    env = {"LANG": "C.UTF-8", **own, **_NON_INTERACTIVE}
    env["PATH"] = os.pathsep.join(p for p in env.get("PATH", os.defpath).split(os.pathsep) if sealed or not (ws.root / p).resolve().is_relative_to(ws.root))
    env |= {"GIT_NO_LAZY_FETCH": "1", "GIT_CONFIG_COUNT": str(len(_GIT_STARTS_NOTHING))}
    for i, (name, value) in enumerate(_GIT_STARTS_NOTHING.items()):
        env |= {f"GIT_CONFIG_KEY_{i}": name, f"GIT_CONFIG_VALUE_{i}": value}
    return env


async def _told(output: str) -> None:
    """To whoever shows the call. Outside of an agent there is nobody."""
    with suppress(RuntimeError):
        await adispatch_custom_event(OUTPUT, output)


async def _run(jobs: proc.Jobs, ws: Workspace, command: str, seconds: int, sealed: bool = False) -> tuple[str, int]:
    """(what the agent reads of a command, the number of its job when it goes on). sealed: nobody was asked about it, and nobody could ask for it later."""
    if not command.strip():         # it would end with exit code 0 and look like a check that passed
        raise ToolException(section("command", "empty"))
    reads = is_read_only(command, ws.root)
    prefix = readonly_prefix(ws) if reads else sealed_prefix(ws) if sealed else _bwrap_prefix(ws)
    try:
        r = await jobs.run(command, [*prefix, *_shell(reads), command], ws.root, unasked_env(ws, sealed and not reads) if reads or sealed else command_env(), seconds, stop=sealed, watch=_told)
    except (OSError, ValueError) as e:
        raise ToolException(section("command", "not_started", error=f"{type(e).__name__}: {e}")) from e
    output = r.output or section("command", "no_output")
    if r.flooded:
        raise ToolException(section("command", "flooded", megabytes=proc.Command.LOG_BYTES // 1024 // 1024, command=command, output=output))
    if r.stopped:
        raise ToolException(section("command", "stopped", seconds=seconds, command=command, output=output))
    if r.job:
        return section("command", "goes_on", job=r.job, seconds=seconds, output=output), r.job
    notes = [note_text("left_running", group=r.left_running, until=_until(jobs))] if r.left_running else []
    if r.code == 128 + signal.SIGPIPE:
        notes.append(section("command", "cut_by_head"))
    if sealed and not reads and prefix and r.code:
        notes.append(note_text("ran_sealed"))
    return "\n".join([section("command", "ended", code=r.code, output=output), *notes]), 0


def _until(jobs: proc.Jobs) -> str:
    """How long something in the background goes on."""
    return section("command", "until_answer" if jobs.until_answer else "until_koda_ends")


def _timeout(seconds: int | None) -> int:
    return load_model_settings().koda_command_timeout if seconds is None else seconds


def make_shell_tools(ws: Workspace, jobs: proc.Jobs | None = None, *, command_timeout: int | None = None) -> list:
    """jobs: commands of the session that go on after their call."""
    jobs, usual = jobs if jobs is not None else proc.Jobs(), _timeout(command_timeout)

    @tool(description=load_prompt("tools/run_command"), response_format="content_and_artifact")
    async def run_command(command: str, timeout: Seconds = usual, background: bool = False, description: str = "") -> tuple[str, int]:
        if not background or not command.strip():
            return await _run(jobs, ws, command, timeout)
        try:
            job = jobs.start(command, [*_bwrap_prefix(ws), *_shell(), command], ws.root, command_env())
        except (OSError, ValueError) as e:
            raise ToolException(section("command", "not_started", error=e)) from e
        return section("command", "started", job=job.id, pid=job.command.pid, until=_until(jobs)), job.id

    @tool(description=load_prompt("tools/job").format(longest=_LONGEST_S), response_format="content_and_artifact")
    async def job(action: Literal["list", "read", "wait", "stop"], id: int = 0, seconds: int = 120) -> tuple[str, tuple | None]:
        listed = "\n".join(map(str, jobs.all())) or section("command", "no_jobs")
        if action == "list":
            return listed, None
        found = jobs.get(id) if id else jobs.all()[0] if len(jobs.all()) == 1 else None
        if found is None:
            raise ToolException(section("command", "no_such_job", job=id, jobs=listed))
        if action == "wait":
            await found.command.wait(max(1, min(seconds, _LONGEST_S)), watch=_told)
        elif action == "stop":
            await jobs.stop(found)
            said = section("command", "job_stopped", job=found, output=found.command.output() or section("command", "no_output"))
            jobs.forget(found)
            return said, None
        return job_report(jobs, found)

    return [run_command, job]


def job_report(jobs: proc.Jobs, job: proc.Job) -> tuple[str, tuple[int, str, str] | None]:
    """(what the model reads, what ToolLog.job_done() takes once the job has ended). A finished one reads like the command itself would have,
    exit code first, and is done with. The command stands next to it, because the call that started it can be long ago."""
    c = job.command
    running, output = c.running, c.output() or section("command", "no_output")        # in this order, or its last words could be missing
    if running:
        return section("command", "job_output", job=job, output=output), None
    jobs.forget(job)
    return (section("command", "job_result", code=c.code, job=job.id, command=json.dumps(job.text, ensure_ascii=False), seconds=c.seconds, output=output),
            (job.id, job.text, section("command", "ended", code=c.code, output=output)))


def make_readonly_shell_tools(ws: Workspace, *, command_timeout: int | None = None) -> list:
    """The shell of an explorer. What does more than read runs sealed off."""
    jobs, usual = proc.Jobs(), _timeout(command_timeout)

    @tool(description=load_prompt("tools/run_readonly_command"))
    async def run_readonly_command(command: str, timeout: Seconds = usual, description: str = "") -> str:
        if hit := check_command(command, ws.root):
            raise ToolException(section("command", "refused", reason=hit[1]))
        return (await _run(jobs, ws, command, timeout, sealed=True))[0]

    return [run_readonly_command]
