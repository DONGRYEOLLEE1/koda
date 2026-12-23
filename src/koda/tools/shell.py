from __future__ import annotations

import os
import shutil
import sys
from pathlib import Path

from langchain.tools import tool

from .. import proc
from ..approvals import is_read_only
from ..workspace import Workspace
from .sandbox import readonly_prefix

# 실행 전 승인이 필요한 도구 이름 (Permission middleware 가 참조)
DANGEROUS_TOOLS = {"run_command"}

_no_sandbox_warned = False


def _warn_no_sandbox_once():
    global _no_sandbox_warned
    if not _no_sandbox_warned:
        _no_sandbox_warned = True
        sys.stderr.write("  · OS 샌드박스(bubblewrap) 비활성 — 워크스페이스 밖 쓰기는 denygate 패턴 방어만 적용됨\n")


def _bwrap_prefix(ws: Workspace) -> list[str]:
    """bubblewrap 가용 시 OS 격리 argv 접두. 루트는 read-only·워크스페이스만 쓰기·~/.cache 는 쓰기 허용. 미설치/BH_SANDBOX=off 면 빈 접두."""
    if os.environ.get("BH_SANDBOX") == "off" or not shutil.which("bwrap"):
        _warn_no_sandbox_once()  # 결정론 보장의 실제 경계가 bwrap 설치 여부임을 알린다
        return []
    prefix = [
        "bwrap",
        "--ro-bind", "/", "/",
        "--bind", str(ws.root), str(ws.root),
        "--dev", "/dev",
        "--proc", "/proc",
        "--tmpfs", "/tmp",
        "--die-with-parent",
        "--new-session",
    ]
    cache = Path.home() / ".cache"
    if cache.is_dir():
        prefix += ["--bind", str(cache), str(cache)]
    return prefix + ["--"]


# Nobody can answer a prompt or save an editor buffer behind a tool call. A folder that only looks like a bare repository can come with any clone, and its config would name programs for git to start.
NON_INTERACTIVE = {"GIT_TERMINAL_PROMPT": "0", "GIT_EDITOR": "true", "GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "safe.bareRepository", "GIT_CONFIG_VALUE_0": "explicit"}
_BASH = shutil.which("bash") or "bash"      # found once in koda's own PATH, not in a project's .venv/bin


def _workspace_env(ws: Workspace) -> dict:
    """워크스페이스에 자체 .venv 가 있으면 그 환경을 우선한다. 없으면 python 이 부모(koda) venv 로 해석돼 거짓 성공 증거가 된다."""
    env = {**os.environ, **NON_INTERACTIVE}
    venv_bin = ws.root / ".venv" / "bin"
    if venv_bin.is_dir():
        env["PATH"] = f"{venv_bin}{os.pathsep}{env.get('PATH', '')}"
        env["VIRTUAL_ENV"] = str(ws.root / ".venv")
    return env


def shell_argv(command: str) -> list[str]:
    """pipefail: 프롬프트가 권하는 `pytest … | tail` 꼴에서 exit_code 가 tail 의 0 으로 덮여 실패가 성공으로 보고되는 것을 막는다."""
    return [_BASH, "-o", "pipefail", "-c", command]


def _run_background(ws: Workspace, command: str) -> str:
    """장수명 프로세스(서버·watch)를 떼어 실행하고 즉시 반환한다."""
    pid, log = proc.start_background(_bwrap_prefix(ws) + shell_argv(command), ws.root, _workspace_env(ws), ws.root / ".koda" / "run")
    rel = os.path.relpath(log, ws.root)
    return (
        f"백그라운드 실행 시작: PID={pid}, 로그={rel}\n"
        f"반환을 기다리지 않는다(koda 종료 시 함께 정리된다). 기동 확인은 포트를 직접 두드려라"
        f"(예: `curl -s -o /dev/null -w '%{{http_code}}' URL`, `lsof -nP -iTCP:PORT -sTCP:LISTEN`). "
        f"실패로 의심되면 `cat {rel}` 로 로그를 확인하라."
    )


def make_shell_tools(ws: Workspace) -> list:
    """워크스페이스에 바인딩된 셸 도구 목록 (위험)."""

    @tool
    async def run_command(command: str, timeout: int = 60, background: bool = False) -> str:
        """워크스페이스에서 셸 명령을 실행한다(`bash -c`, 파이프·리다이렉트 사용 가능).

        테스트·린트·타입체크·빌드·진단 실행과 파일 구조 파악(`ls`·`find`)에 쓴다.
        **질의에 맞춘 최소 출력** 명령을 짜라. 큰 덤프 대신 파이프·플래그로 좁혀라(예:
        `pytest -q 2>&1 | tail -40`, `grep -rn X src | head -50`, `ls -al | head`,
        `find . -maxdepth 2 -name '*.py'`). 위험 작업이므로 실행 전 사용자 승인이 필요하다.
        입력을 기다리는 명령은 쓰지 마라(stdin 이 닫혀 있다).

        **끝나지 않는 장수명 프로세스(개발 서버 `uvicorn`·`npm run dev`, `--watch`, 데몬)는 반드시
        `background=True` 로 실행하라.** foreground(기본)로 서버를 띄우면 프로세스가 종료되지 않아
        timeout 까지 블록되고 실패로 오인된다. background 는 즉시 PID·로그경로를 돌려주며, 기동
        여부는 포트를 직접 확인하라. 명령이 끝나는 작업은 background 를 쓰지 마라.
        """
        try:
            if background:
                return _run_background(ws, command)
            # Nobody was asked about a command that only reads, so it runs where it could not write either.
            prefix = (readonly_prefix(ws) if is_read_only(command, ws.root) else None) or _bwrap_prefix(ws)
            result = await proc.run(prefix + shell_argv(command), ws.root, _workspace_env(ws), timeout)
        except FileNotFoundError:  # bash/bwrap 자체 부재
            return (
                "오류: 셸(bash)을 실행할 수 없다. 환경 구성 문제일 수 있으니 다른 방법을 "
                "시도하거나 해당 단계를 생략하고 보고하라."
            )
        except (OSError, ValueError) as e:
            return f"오류: 명령 실행 실패({type(e).__name__}: {e})."
        return proc.report(result, command, timeout)

    run_command.func = proc.sync_version(run_command.coroutine)
    return [run_command]
