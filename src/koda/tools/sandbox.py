"""The operating system's own guard for shell commands: bubblewrap on Linux, sandbox-exec on macOS."""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
from functools import lru_cache
from pathlib import Path

from ..workspace import Workspace

_no_sandbox_warned = False


def _warn_no_sandbox_once():
    global _no_sandbox_warned
    if not _no_sandbox_warned:
        _no_sandbox_warned = True
        sys.stderr.write("  · OS 샌드박스(bubblewrap) 비활성. 워크스페이스 밖 쓰기는 정적 차단과 승인으로만 막는다\n")


def _bwrap_prefix(ws: Workspace, writable: bool = True) -> list[str]:
    """bubblewrap for run_command: everything is as the user has it, the machine's processes and ports included, but only the workspace and ~/.cache can be written, or nothing. Empty without bwrap or with BH_SANDBOX=off."""
    if os.environ.get("BH_SANDBOX") == "off" or not shutil.which("bwrap"):
        _warn_no_sandbox_once()     # the user should know whether there is a real boundary
        return []
    root = ["--bind" if writable else "--ro-bind", str(ws.root), str(ws.root)]
    cache = Path.home() / ".cache"
    return ["bwrap", "--ro-bind", "/", "/", *root, "--dev", "/dev", "--proc", "/proc", "--tmpfs", "/tmp",
            *(root if ws.root.is_relative_to("/tmp") else []),      # the new /tmp hides what was mounted there before
            *(["--bind", str(cache), str(cache)] if writable and cache.is_dir() else []), "--die-with-parent", "--new-session", "--"]


# PATH 가 통째로 비어 있는 환경에서만 쓰는 최후 폴백. 평시에는 사용자 PATH 를 그대로 계승한다.
_FALLBACK_PATH = "/usr/bin:/bin:/usr/sbin:/sbin"
def _readonly_path() -> str:
    """조사 셸이 볼 PATH. 사용자 환경을 그대로 계승한다."""
    return os.environ.get("PATH") or _FALLBACK_PATH


def _readonly_home(ws: Workspace) -> str:
    """조사 셸이 볼 HOME. 실제 홈을 계승하되, 홈을 정할 수 없는 환경에서는 워크스페이스로 물러선다."""
    try:
        return str(Path.home())
    except (RuntimeError, OSError):
        return str(ws.root)


# bwrap 안에 항상 들여야 하는 시스템 디렉터리 (PATH 계승분은 여기에 더해서 계산한다)
_BASE_RO_DIRS = ("/usr", "/bin", "/sbin", "/lib", "/lib64")


def _path_dirs() -> list[str]:
    """PATH 에 실린 디렉터리 목록. bwrap 바인드 대상을 뽑는 데 쓴다."""
    return [d for d in _readonly_path().split(os.pathsep) if d]


def _ro_binds(paths) -> list[str]:
    """실재하는 디렉터리만 골라 --ro-bind 인자열로 만든다. 이미 들인 경로의 하위는 건너뛰고(중복 마운트
    방지), 심볼릭 링크는 정규화하지 않는다 — /bin 이 /usr/bin 의 링크인 배포판에서 /bin 자체가
    컨테이너에서 사라져 `#!/bin/sh` 스크립트가 깨지기 때문이다."""
    bound: list[str] = []
    args: list[str] = []
    for p in paths:
        if not p or not os.path.isdir(p):
            continue
        p = os.path.normpath(p)
        if any(p == b or p.startswith(b + os.sep) for b in bound):
            continue
        bound.append(p)
        args += ["--ro-bind", p, p]
    return args


def _readonly_bwrap_prefix(ws: Workspace) -> list[str] | None:
    """있으면 read-only 심층방어 샌드박스: 호스트 루트는 노출하지 않고 필요한 경로만 읽기 전용으로 들인다. 부재/off 면 None."""
    if os.environ.get("BH_SANDBOX") == "off" or not shutil.which("bwrap"):
        return None
    prefix = ["bwrap", "--unshare-all", "--die-with-parent", "--new-session",
              "--proc", "/proc", "--dev", "/dev", "--tmpfs", "/tmp"]
    # PATH 의 디렉터리와 홈도 들인다 — env 에서 PATH 를 계승해도 여기서 바인드하지 않으면
    # /opt·~/.local/bin·nvm 경로의 바이너리는 여전히 command not found 다. 읽기 전용이라 쓰기는 막힌다.
    prefix += _ro_binds([*_BASE_RO_DIRS, *_path_dirs(), _readonly_home(ws), str(ws.root)])
    for f in ("/etc/passwd", "/etc/group", "/etc/nsswitch.conf", "/etc/ld.so.cache",
              "/etc/ld.so.conf", "/etc/localtime"):
        if os.path.exists(f):
            prefix += ["--ro-bind", f, f]
    if os.path.isdir("/etc/ld.so.conf.d"):
        prefix += ["--ro-bind", "/etc/ld.so.conf.d", "/etc/ld.so.conf.d"]
    prefix += ["--chdir", str(ws.root), "--"]
    return prefix


_SANDBOX_EXEC = "/usr/bin/sandbox-exec"


@lru_cache(maxsize=1)
def _seatbelt_works() -> bool:
    """macOS refuses a sandbox inside another one, so ask once instead of failing every command."""
    try:
        return subprocess.run([_SANDBOX_EXEC, "-p", "(version 1)(allow default)", "/usr/bin/true"],
                              capture_output=True, stdin=subprocess.DEVNULL, timeout=10).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def _seatbelt_prefix(ws: Workspace) -> list[str] | None:
    """macOS counterpart of the bwrap prefix. Only writes are denied: reads, the network and the keychain stay as the user has them, or `gh auth status` would report a logged-out account."""
    if os.environ.get("BH_SANDBOX") == "off" or sys.platform != "darwin" or not _seatbelt_works():
        return None
    root = str(ws.root).replace("\\", "\\\\").replace('"', '\\"')
    profile = ('(version 1)(allow default)(deny file-write*)'
               '(allow file-write* (literal "/dev/null") (literal "/dev/tty") (regex #"^/dev/fd/") (regex #"^/dev/ttys")'
               ' (subpath "/private/tmp") (subpath "/private/var/folders"))'
               f'(deny file-write* (subpath "{root}"))'    # last rule wins, also for a workspace under a temp directory
               # ps and top are setuid programs, which a sandbox does not start. They cannot write.
               '(allow process-exec* (literal "/bin/ps") (literal "/usr/bin/top") (with no-sandbox))')
    return [_SANDBOX_EXEC, "-p", profile]


def readonly_prefix(ws: Workspace) -> list[str] | None:
    """What to put in front of a command so that it cannot write, and sees everything else as it is: whether a server runs, for one. None when the system offers nothing."""
    return _seatbelt_prefix(ws) or _bwrap_prefix(ws, writable=False) or None


def sealed_prefix(ws: Workspace) -> list[str] | None:
    """The same for a shell that runs anything without asking. On Linux it does not see the machine's processes, ports and other files either."""
    return _readonly_bwrap_prefix(ws) or _seatbelt_prefix(ws)
