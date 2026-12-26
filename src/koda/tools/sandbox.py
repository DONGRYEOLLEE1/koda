"""The operating system's own guard for shell commands: bubblewrap on Linux, sandbox-exec on macOS."""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
from contextlib import suppress
from functools import lru_cache
from pathlib import Path

from .. import proc
from ..files import _ask_git
from ..workspace import SandboxError, Workspace

_no_sandbox_warned = False


def _warn_no_sandbox_once():
    """Only where the user can do something about it. guard() says it everywhere."""
    global _no_sandbox_warned
    if not _no_sandbox_warned and sys.platform.startswith("linux"):
        _no_sandbox_warned = True
        sys.stderr.write(f"  · OS 샌드박스(bubblewrap) 비활성{_why_not()}. 워크스페이스 밖 쓰기는 정적 차단과 승인으로만 막는다\n")


@lru_cache(maxsize=None)
def _bwrap_refuses(*apart: str) -> str:
    """What bubblewrap says when it cannot do its work here, "" when it can. A container, and a distribution with rules of its own, does not let a user make namespaces, and then every command would fail. apart: the options of the closed form, which needs more rights."""
    try:
        tried = subprocess.run(["bwrap", *apart, "--ro-bind", "/", "/", "--dev", "/dev", "--proc", "/proc", "--", "true"],
                               capture_output=True, text=True, errors="replace", stdin=subprocess.DEVNULL, timeout=10)
    except (OSError, subprocess.SubprocessError) as e:
        return type(e).__name__
    return "" if tried.returncode == 0 else (tried.stderr.strip().splitlines() or [f"exit_code={tried.returncode}"])[0][:200]


def _installed() -> bool:
    return os.environ.get("BH_SANDBOX") != "off" and bool(shutil.which("bwrap"))


def _has_bwrap() -> bool:
    return _installed() and not _bwrap_refuses()


def _why_not() -> str:
    return f" (설치돼 있지만 이 시스템이 허용하지 않는다: {_bwrap_refuses()})" if _installed() else ""


def guard() -> str:
    """What the operating system itself keeps commands from, for /status."""
    return "bubblewrap" if _has_bwrap() else "묻지 않고 돌리는 명령에만 (sandbox-exec)" if _has_seatbelt() else f"없음{_why_not()}. 정적 차단과 승인만 있다"


# Where package managers keep what they have downloaded. Without these no `npm install` works.
_STORES = (".cache", ".npm", ".cargo/registry", ".cargo/git", "go/pkg", ".m2/repository", ".gradle", ".yarn", ".bun/install/cache", ".local/share/pnpm", ".local/share/uv", ".nuget/packages")
_MADE_FOR = {".npm": "npm", ".cargo/registry": "cargo", "go/pkg": "go", ".m2/repository": "mvn"}        # a first install could not make these itself where the home folder is read-only
# What --dev leaves out and a program that computes needs.
_DEVICES = ("/dev/dri", "/dev/kfd", "/dev/dxg", "/dev/kvm")
_tmp = ""


def _shared_tmp() -> str:
    """The /tmp of all commands of this koda. With a new one each, `pytest > /tmp/log` would leave nothing for the next command to read."""
    global _tmp
    if not os.path.isdir(_tmp):         # the system clears /tmp of what nobody has touched for days
        _tmp = tempfile.mkdtemp(prefix="koda-tmp-")
        proc.temp_folders.append(_tmp)
    return _tmp


def _home() -> Path | None:
    try:
        return Path.home()
    except (RuntimeError, OSError):
        return None


def _written_too(ws: Workspace) -> list[str]:
    """What a command has to write outside the workspace: the stores, the environment that is active, and the data of git where the workspace is a part or a worktree of a repository."""
    home, out = _home(), [os.environ.get(name, "") for name in ("VIRTUAL_ENV", "CONDA_PREFIX")]
    if home:
        for name, program in _MADE_FOR.items():
            if shutil.which(program):
                with suppress(OSError):
                    (home / name).mkdir(parents=True, exist_ok=True)
        out += [str(home / name) for name in _STORES]
    if (r := _ask_git(ws.root, "rev-parse", "--git-common-dir")) and r.stdout.strip():
        out.append(str((ws.root / os.fsdecode(r.stdout.strip())).resolve()))
    return [p for p in dict.fromkeys(out) if os.path.isdir(p) and not Path(p).resolve().is_relative_to(ws.root)]


def _bwrap_prefix(ws: Workspace, writable: bool = True) -> list[str]:
    """bubblewrap for run_command: everything is as the user has it, the machine's processes and ports included, but only the workspace, a /tmp of koda's own and the stores of package managers can be written, or nothing. Empty without bwrap or with BH_SANDBOX=off."""
    if not _has_bwrap():
        _warn_no_sandbox_once()     # the user should know whether there is a real boundary
        return []
    root = ["--bind" if writable else "--ro-bind", str(ws.root), str(ws.root)]
    if ws.root.is_relative_to("/tmp"):      # bwrap cannot make this folder itself where /tmp is read-only
        (Path(_shared_tmp()) / ws.root.relative_to("/tmp")).mkdir(parents=True, exist_ok=True)
    stores = _written_too(ws) if writable else []
    devices = [d for d in (*_DEVICES, *map(str, Path("/dev").glob("nvidia*"))) if os.path.exists(d)]
    agent = os.path.dirname(os.environ.get("SSH_AUTH_SOCK", ""))
    return ["bwrap", "--ro-bind", "/", "/", *root, "--dev", "/dev", *(arg for d in devices for arg in ("--dev-bind", d, d)), "--proc", "/proc", "--bind" if writable else "--ro-bind", _shared_tmp(), "/tmp",
            *(root if ws.root.is_relative_to("/tmp") else []),      # the new /tmp hides what was mounted there before
            *(("--ro-bind-try", agent, agent) if writable and agent.startswith("/tmp/") else ()),        # of a connection with ssh -A. Below a /tmp that is read-only no folder can be made for it
            *(arg for p in stores for arg in ("--bind", p, p)),
            *(() if writable else _without([p for p in _private_places(ws) if p.is_relative_to(ws.root) or not p.is_relative_to("/tmp")])),        # what lies below /tmp is hidden already, and nothing can be made there
            *(arg for name in ("TMPDIR", "TMP", "TEMP") if name in os.environ for arg in ("--setenv", name, "/tmp")),
            "--die-with-parent", "--"]         # no --new-session: koda has started one, and what a command leaves running has to stay in its group


def _temp_folders() -> list[tuple[str, str]]:
    """Every temp folder as a command names it, and where it is for koda itself."""
    if _has_bwrap():
        return [("/tmp", _shared_tmp())]
    return [(name, place) for place in ("/tmp", tempfile.gettempdir()) for name in dict.fromkeys((place, os.path.realpath(place)))]


def put_out(files: dict[str, bytes]) -> str:
    """Lays files into a fresh folder of the temp folder, for a command to take from there. Returns the folder as commands name it."""
    name, place = _temp_folders()[0]
    folder = Path(tempfile.mkdtemp(prefix="koda-", dir=place))
    proc.temp_folders.append(str(folder))
    for path, data in files.items():
        (folder / path).parent.mkdir(parents=True, exist_ok=True)
        (folder / path).write_bytes(data)
    return f"{name}/{folder.name}"


def temp_file(path: str, root: Path) -> Path | None:
    """What a command finds in the temp folder under this path, None for a path that leads elsewhere."""
    for name, place in _temp_folders():
        if path.startswith(name + "/"):
            folder = Path(place).resolve()
            found = (folder / path[len(name) + 1:].lstrip("/")).resolve()
            if found != folder and found.is_relative_to(folder) and not found.is_relative_to(root):
                return found
    return None


def find_file(ws: Workspace, path: str) -> Path:
    """Where the file tools find a path: in the workspace, or in the temp folder. Commands can write there too, and a helper script is better kept out of the project."""
    try:
        return ws.resolve(path)
    except SandboxError:
        if found := temp_file(path, ws.root):
            return found
        raise


def writable_places() -> str:
    """For the system prompt: what a command can write, where that is not everything."""
    if not _has_bwrap():
        return ""
    stores = ", ".join(f"~/{name}" for name in _STORES if (home := _home()) and (home / name).is_dir())
    return "셸이 쓸 수 있는 곳: 작업 폴더, `/tmp`(이 koda 의 명령끼리만 보인다)" + (f", {stores}" if stores else "") + ". 다른 곳은 읽기 전용이니 `Read-only file system` 이 나오면 쓰는 위치를 바꿔라"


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
    if not _has_bwrap() or _bwrap_refuses("--unshare-all"):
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
    for d in ("/etc/ld.so.conf.d", "/etc/alternatives"):        # awk and others are links into the second on Debian
        if os.path.isdir(d):
            prefix += ["--ro-bind", d, d]
    return [*prefix, *_without(_private_places(ws)), "--chdir", str(ws.root), "--"]


_SANDBOX_EXEC = "/usr/bin/sandbox-exec"


@lru_cache(maxsize=1)
def _seatbelt_works() -> bool:
    """macOS refuses a sandbox inside another one, so ask once instead of failing every command."""
    try:
        return subprocess.run([_SANDBOX_EXEC, "-p", "(version 1)(allow default)", "/usr/bin/true"],
                              capture_output=True, stdin=subprocess.DEVNULL, timeout=10).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def _has_seatbelt() -> bool:
    return os.environ.get("BH_SANDBOX") != "off" and sys.platform == "darwin" and _seatbelt_works()


# No network and no sockets (docker), no other processes, settings or programs. What is left can look at everything and compute. Nobody was asked about these commands, and git alone can start whatever the config of a repository names.
_SEALED = ('(deny lsopen)(deny network*)(deny signal)(allow signal (target same-sandbox))(deny appleevent-send)(deny user-preference-write)'
           '(deny process-exec* (literal "/usr/bin/open") (literal "/usr/bin/osascript") (literal "/bin/launchctl"))')


# What no command nobody was asked about has to read, however it comes to the name. Not the logins of gh and the like: without them it would report that nobody is logged in.
_PRIVATE = (".ssh", ".aws", ".gnupg", ".netrc", ".git-credentials", ".pgpass", ".docker/config.json", ".koda", ".zsh_history", ".zsh_sessions", ".bash_history", ".python_history", ".node_repl_history", ".psql_history")


def _private_places(ws: Workspace) -> list[Path]:
    home = _home()
    places = [(home / name).resolve() for name in _PRIVATE if os.path.exists(home / name)] if home else []
    return [p for p in places if not ws.root.is_relative_to(p) and not p.is_relative_to("/dev")]        # who wants no history makes it a link to /dev/null, which every command needs


def _without(places: list[Path]) -> list[str]:
    """For bubblewrap: an empty folder or file in the place of each."""
    return [arg for p in places for arg in (("--tmpfs", str(p)) if p.is_dir() else ("--ro-bind", "/dev/null", str(p)))]


def _seatbelt_prefix(ws: Workspace) -> list[str] | None:
    """macOS counterpart of the bwrap prefixes. One is enough: ps, lsof and git tell the same in it as outside."""
    if not _has_seatbelt():
        return None
    root = str(ws.root).replace("\\", "\\\\").replace('"', '\\"')
    profile = ('(version 1)(allow default)(deny file-write*)'
               '(allow file-write* (literal "/dev/null") (literal "/dev/tty") (regex #"^/dev/fd/") (regex #"^/dev/ttys")'
               ' (subpath "/private/tmp") (subpath "/private/var/folders"))'
               f'(deny file-write* (subpath "{root}"))'    # last rule wins, also for a workspace under a temp directory
               # ps and top are setuid programs, which a sandbox does not start. They cannot write.
               '(allow process-exec* (literal "/bin/ps") (literal "/usr/bin/top") (with no-sandbox))')
    private = "".join(f'(deny file-read* (subpath "{p}"))' for p in _private_places(ws) if '"' not in str(p) and "\\" not in str(p))
    return [_SANDBOX_EXEC, "-p", profile + _SEALED + private]


def readonly_prefix(ws: Workspace) -> list[str] | None:
    """What to put in front of a command so that it cannot write, and sees everything else as it is: whether a server runs, for one. None when the system offers nothing."""
    return _seatbelt_prefix(ws) or _bwrap_prefix(ws, writable=False) or None


def can_seal() -> bool:
    return _has_bwrap() and not _bwrap_refuses("--unshare-all") or _has_seatbelt()


def sealed_prefix(ws: Workspace) -> list[str] | None:
    """For a command nobody was asked about that may do more than print: it cannot write and has no network and no hold on other processes. On Linux it does not see the machine's other files either."""
    return _readonly_bwrap_prefix(ws) or _seatbelt_prefix(ws)
