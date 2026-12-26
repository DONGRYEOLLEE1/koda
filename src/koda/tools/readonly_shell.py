from __future__ import annotations

import os
import sys

from langchain_core.tools import tool

from .. import proc
from ..approvals import is_read_only
from ..denygate import check_command
from ..workspace import Workspace
from .sandbox import _readonly_home, _readonly_path, readonly_prefix, sealed_prefix
from .shell import NON_INTERACTIVE, only_real_repositories, shell_argv

_no_sandbox_warned = False


def _warn_no_sandbox_once() -> None:
    global _no_sandbox_warned
    if not _no_sandbox_warned:
        _no_sandbox_warned = True
        sys.stderr.write("  · 조사 셸 OS 샌드박스(bwrap, macOS sandbox-exec) 비활성 — denygate 재앙-플로어만 적용\n")


def _readonly_env(ws: Workspace) -> dict:
    """조사 셸의 env. PATH 와 HOME 은 사용자 환경을 그대로 계승한다.

    이 둘을 좁히면 조사 경로가 사용자와 다른 환경을 관측하고, 모델은 그 관측을 정직하게 해석해
    사실과 다른 결론을 보고한다 — 설치된 gh·uv·node 를 '없음' 으로, 로그인된 계정을 '로그인 안 됨'
    으로 답했다(#96). 축소는 안전 경계도 아니다: 절대경로로 부르면 그대로 실행되고, 실제 차단은
    denygate(자격증명 경로는 confirm 등급까지 하드 차단)와 bwrap 읽기 전용 바인드가 맡는다.
    """
    return only_real_repositories({
        "PATH": _readonly_path(),
        "LANG": os.environ.get("LANG", "C.UTF-8"),
        "HOME": _readonly_home(ws),
        "PYTHONDONTWRITEBYTECODE": "1",
        "UV_NO_CACHE": "1",         # uv refuses to start when it cannot write its cache
        **NON_INTERACTIVE,
    })


def make_readonly_shell_tools(ws: Workspace) -> list:
    """The shell of an explorer. What does more than read runs sealed off (sandbox.sealed_prefix)."""

    @tool
    async def run_readonly_command(command: str, timeout: int = 60, description: str = "") -> str:
        """조사용 셸 명령을 실행한다(`bash -c`, 파이프·글롭·순차 조합 가능).

        **파일을 하나씩 반복해서 읽지 마라 — 파이프·글롭으로 한 콜에 훑어라.** 예:
          - 구조: `find tests -type f | sort` / `ls -al tests` / `find src -maxdepth 2`
          - 일괄 발췌: `head -n 40 tests/*.py`
          - 검색: `grep -rn "def test_" tests | head -50`
        **파일을 바꾸거나 테스트를 실행하는 명령은 넣지 마라**(그건 편집 경로가 필요하다). 재앙적 명령
        (rm -rf·sudo·자격증명 접근 등)은 자동 차단된다. 읽기만 하는 명령이 아니면 쓰기, 네트워크, 다른
        프로세스가 막힌 곳에서 돈다.

        Args:
            command: 한 줄 셸 명령(파이프·글롭 허용). 예 `grep -rn TODO src | head`
            timeout: 초 단위 실행 상한
            description: 이 명령이 하는 일을 사용자가 알아볼 한 구절
        """
        if not isinstance(command, str) or not command.strip():
            return "오류: command 는 비어 있지 않은 문자열이어야 한다."
        hit = check_command(command, ws.root)  # 유한한 재앙 deny-list 만 하드 차단
        if hit is not None:
            return f"거부됨(안전 차단): {hit[1]}. 이 명령은 조사 경로에서 실행할 수 없다."
        reads = is_read_only(command, ws.root)
        prefix = readonly_prefix(ws) if reads else sealed_prefix(ws)
        if prefix is None:
            _warn_no_sandbox_once()
        try:
            result = await proc.run((prefix or []) + shell_argv(command, reads), ws.root, _readonly_env(ws), timeout)
        except (OSError, ValueError) as e:
            return f"오류: 명령 실행 실패({type(e).__name__}: {e})."
        hint = "\n(koda: 이 명령은 네트워크와 쓰기가 막힌 곳에서 돌았다. 그 때문에 실패했을 수 있으니 '없다' 나 '로그인되지 않았다' 로 결론 내지 마라)" if not reads and prefix and result.code else ""
        return proc.report(result, command, timeout) + hint

    run_readonly_command.func = proc.sync_version(run_readonly_command.coroutine)
    return [run_readonly_command]
