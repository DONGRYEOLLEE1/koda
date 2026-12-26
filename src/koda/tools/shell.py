from __future__ import annotations

import json
import os
import shutil
import subprocess
from functools import lru_cache
from typing import Literal

from langchain_core.tools import tool

from .. import proc
from ..approvals import check_result, is_read_only
from ..workspace import Workspace
from .sandbox import _bwrap_prefix, readonly_prefix

# 실행 전 승인이 필요한 도구 이름 (Permission middleware 가 참조)
DANGEROUS_TOOLS = {"run_command"}

# Nobody can answer a prompt or save an editor buffer behind a tool call.
NON_INTERACTIVE = {"GIT_TERMINAL_PROMPT": "0", "GIT_EDITOR": "true",
                   "PYTHONUNBUFFERED": "1"}     # output goes to a file, where Python would hold it back until the end: a script that still runs looks stuck then
_BASH = shutil.which("bash") or shutil.which("sh") or "sh"      # found once in koda's own PATH, not in a project's .venv/bin. Alpine has no bash


@lru_cache(maxsize=1)
def _knows_pipefail() -> bool:
    """bash and the ash of BusyBox do, dash does not."""
    return _BASH.endswith("bash") or subprocess.run([_BASH, "-o", "pipefail", "-c", ":"], capture_output=True, stdin=subprocess.DEVNULL).returncode == 0


def only_real_repositories(env: dict) -> dict:
    """The environment of a command nobody was asked about. A folder that only looks like a bare repository can come with any clone, and its config would name programs for git to start; an unpacked archive can bring a real one with a monitor. Commands somebody agreed to do without this, because the tests of a project may work with bare repositories."""
    n = int(count) if (count := env.get("GIT_CONFIG_COUNT", "")).isdecimal() else 0       # the user's own pairs stay
    pairs = {"safe.bareRepository": "explicit", "core.fsmonitor": "false", "core.hooksPath": os.devnull, "log.showSignature": "false"}
    return {**env, "GIT_NO_LAZY_FETCH": "1", "GIT_CONFIG_COUNT": str(n + len(pairs)), **{f"GIT_CONFIG_{part}_{i}": text for i, pair in enumerate(pairs.items(), n) for part, text in zip(("KEY", "VALUE"), pair)}}


def _workspace_env(ws: Workspace) -> dict:
    """워크스페이스에 자체 .venv 가 있으면 그 환경을 우선한다. 없으면 python 이 부모(koda) venv 로 해석돼 거짓 성공 증거가 된다."""
    env = {**os.environ, **NON_INTERACTIVE}
    venv_bin = ws.root / ".venv" / "bin"
    if venv_bin.is_dir():
        env["PATH"] = f"{venv_bin}{os.pathsep}{env.get('PATH') or os.defpath}"
        env["VIRTUAL_ENV"] = str(ws.root / ".venv")
    return env


def for_unasked(env: dict, ws: Workspace) -> dict:
    """The environment of a command nobody was asked about: nothing of the repository decides what it starts. `npm --version` looks for its node in PATH, too."""
    own = f"{ws.root / '.venv' / 'bin'}{os.pathsep}"
    return only_real_repositories({name: value.removeprefix(own) if name == "PATH" else value for name, value in env.items()})


_ENDS_WITH_ANSWER = "koda 는 이번 답을 내면 바로 끝나고 뒤에서 도는 것도 그때 함께 꺼진다. 사용자가 이어서 쓸 서버면 켜 두었다고 하지 말고 직접 띄울 명령을 알려 줘라."


def shell_argv(command: str, reads: bool = False) -> list[str]:
    """With pipefail, or the exit code of `pytest … | tail` would be the 0 of tail. Not for a line that only reads: there `grep … | head -3 && …` would end at the head, which stops the grep once it has its three lines."""
    return [_BASH, *(() if reads or not _knows_pipefail() else ("-o", "pipefail")), "-c", command]


def make_shell_tools(ws: Workspace, jobs: proc.Jobs | None = None, seen=None) -> list:
    """워크스페이스에 바인딩된 셸 도구 목록 (위험). jobs: commands of the session that go on after their call. seen: where it is noted what the agent has read."""
    jobs = jobs if jobs is not None else proc.Jobs()

    @tool
    async def run_command(command: str, timeout: int = 60, background: bool = False, description: str = "") -> str:
        """워크스페이스에서 셸 명령을 실행한다(`bash -c`, 파이프·리다이렉트 사용 가능).

        테스트·린트·타입체크·빌드·진단 실행과 파일 구조 파악(`ls`·`find`)에 쓴다.
        **질의에 맞춘 최소 출력** 명령을 짜라. 큰 덤프 대신 파이프·플래그로 좁혀라(예:
        `pytest -q 2>&1 | tail -40`, `grep -rn X src | head -50`, `ls -al | head`,
        `find . -maxdepth 2 -name '*.py'`). 승인이 필요한 명령이면 koda 가 사용자에게 묻는다.
        입력을 기다리는 명령은 쓰지 마라(stdin 이 닫혀 있다).

        timeout 초 안에 끝나지 않으면 명령은 멈추지 않고 뒤에서 계속 돌며 작업 번호를 돌려준다. `job` 으로
        기다리거나 멈춘다. 개발 서버·`--watch` 처럼 **끝나지 않는 프로세스는 `background=True`** 로 띄워라.
        바로 작업 번호를 돌려주니, 기동 여부는 포트를 두드리거나 `job(action="read")` 로 확인한다.

        description 에는 이 명령이 하는 일을 사용자가 알아볼 한 구절로 적는다(예: "전체 테스트 실행", "수량 계산 재현"). 화면에 명령 대신 보인다.
        """
        if not command.strip():         # it would end with exit code 0 and look like a check that passed
            return "오류: command 가 비어 있다. 실행할 명령을 적어라."
        reads = is_read_only(command, ws.root)
        argv, env = shell_argv(command, reads), _workspace_env(ws)
        ends = _ENDS_WITH_ANSWER if jobs.until_answer else proc.ENDS_WITH_KODA
        try:
            if background:
                job = jobs.start(command, _bwrap_prefix(ws) + argv, ws.root, env)
                return (f"뒤에서 실행을 시작했다: 작업 {job.id} (PID={job.command.pid}). {ends} 기동은 포트로 확인하라"
                        f"(예: `curl -s -o /dev/null -w '%{{http_code}}' URL`). 출력은 job(action=\"read\", id={job.id}).")
            prefix = None
            if reads:       # nobody was asked, so it runs where it could not write either
                prefix, env = readonly_prefix(ws), for_unasked(env, ws)
            ended = seen.watch(command, ws.root) if seen else None
            result = await jobs.run(command, (prefix or _bwrap_prefix(ws)) + argv, ws.root, env, timeout)
            said = proc.report(result, command, timeout, ends)
            if ended and result.reason != "job":
                ended(said)
        except FileNotFoundError:  # bash/bwrap 자체 부재
            return (
                "오류: 셸(bash)을 실행할 수 없다. 환경 구성 문제일 수 있으니 다른 방법을 "
                "시도하거나 해당 단계를 생략하고 보고하라."
            )
        except (OSError, ValueError) as e:
            return f"오류: 명령 실행 실패({type(e).__name__}: {e})."
        return said

    @tool
    async def job(action: Literal["list", "read", "wait", "stop"], id: int = 0, seconds: int = 120) -> str:
        """뒤에서 도는 명령(작업)을 다룬다.

        Args:
            action: list(작업 목록), read(지금까지의 출력), wait(끝날 때까지 기다려 종료코드와 출력을 받는다), stop(멈춘다)
            id: run_command 가 알려 준 작업 번호. 작업이 하나뿐이면 생략할 수 있다
            seconds: wait 가 기다릴 최대 시간(초, 600 까지). 다른 할 일이 없으면 sleep 을 되풀이하지 말고 wait 를 쓴다
        """
        if action == "list":
            return "\n".join(map(str, jobs.all())) or "(뒤에서 도는 작업이 없다)"
        found = jobs.get(id) if id else jobs.all()[0] if len(jobs.all()) == 1 else None
        if found is None:
            return f"오류: 작업 {id or '번호'} 을(를) 찾지 못했다. 지금 작업: {'; '.join(map(str, jobs.all())) or '없음'}"
        if action == "wait":
            await found.command.wait(max(1, min(seconds, 600)), bounded=False)
        elif action == "stop":
            await jobs.stop(found)
            said = f"멈췄다: {found}\n마지막 출력:\n{found.command.output() or '(출력 없음)'}"
            jobs.forget(found)
            return said
        return job_report(jobs, found)

    run_command.func = proc.sync_version(run_command.coroutine)
    return [run_command, job]


def job_report(jobs: proc.Jobs, job: proc.Job) -> str:
    """A finished job reads like the command itself would have, exit code first, and is done with. The command stands next to it, because the call that started it can be long ago."""
    c = job.command
    if c.running:
        return f"{job}\n지금까지의 출력:\n{c.output() or '(출력 없음)'}"
    text = f"exit_code={c.code}\n[작업 {job.id}: {json.dumps(job.text, ensure_ascii=False)}] {c.seconds}초\n{c.output() or '(출력 없음)'}{proc.cut_by_head(c.code)}"
    jobs.forget(job)
    return text
