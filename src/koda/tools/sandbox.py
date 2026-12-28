"""The operating system's own guard for shell commands: bubblewrap on Linux, sandbox-exec on macOS. And the files outside the workspace that koda may touch."""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
from contextlib import suppress
from functools import lru_cache
from pathlib import Path

from .. import credentials
from ..config import load_model_settings
from ..files import _ask_git
from ..prompts import section
from ..workspace import SandboxError, Workspace

_SANDBOX_EXEC = "/usr/bin/sandbox-exec"


# --- what there is ---

@lru_cache(maxsize=None)
def _bwrap_refuses(*apart: str) -> str:
    """What bubblewrap says when it cannot do its work here, "" when it can. Many a container lets no user make namespaces, and then every command would fail.
    apart: the options of the closed form, which needs more rights."""
    try:
        tried = subprocess.run(["bwrap", *apart, "--ro-bind", "/", "/", "--dev", "/dev", "--proc", "/proc", "--", "true"],
                               capture_output=True, text=True, errors="replace", stdin=subprocess.DEVNULL, timeout=10)
    except (OSError, subprocess.SubprocessError) as e:
        return type(e).__name__
    return "" if tried.returncode == 0 else (tried.stderr.strip().splitlines() or [f"exit_code={tried.returncode}"])[0][:200]


@lru_cache(maxsize=1)
def _seatbelt_works() -> bool:
    """macOS refuses a sandbox inside another one, so ask once instead of failing every command."""
    try:
        return subprocess.run([_SANDBOX_EXEC, "-p", "(version 1)(allow default)", "/usr/bin/true"],
                              capture_output=True, stdin=subprocess.DEVNULL, timeout=10).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def _wanted() -> bool:
    """KODA_SANDBOX. That another setting is wrong is no reason to go without one."""
    try:
        return load_model_settings().koda_sandbox
    except ValueError:
        return True


def _installed() -> bool:
    return _wanted() and bool(shutil.which("bwrap"))


def _has_bwrap() -> bool:
    return _installed() and not _bwrap_refuses()


def _has_seatbelt() -> bool:
    return _wanted() and sys.platform == "darwin" and _seatbelt_works()


def can_seal() -> bool:
    return _has_bwrap() and not _bwrap_refuses("--unshare-all") or _has_seatbelt()


def _why_not() -> str:
    return f" (설치돼 있지만 이 시스템이 허용하지 않는다: {_bwrap_refuses()})" if _installed() else ""


def guard() -> str:
    """What the operating system itself keeps commands from, for /status."""
    if _has_bwrap():
        return "bubblewrap"
    return "묻지 않고 돌리는 명령에만 (sandbox-exec)" if _has_seatbelt() else f"없음{_why_not()}. 정적 차단과 승인만 있다"


@lru_cache(maxsize=1)
def _warn_once() -> None:
    """Only where the user can do something about it. guard() says it everywhere."""
    if sys.platform.startswith("linux"):
        said = f"OS 샌드박스(bubblewrap) 비활성{_why_not()}. 워크스페이스 밖 쓰기는 정적 차단과 승인으로만 막는다"
        sys.stderr.write(f"  · {said}\n")


# --- what a command may write and may not read ---

# Where package managers keep what they have downloaded: {folder in the home folder: its program}. Without these no `npm install` works.
_STORES = {
    ".cache": "",
    ".npm": "npm",
    ".cargo/registry": "cargo",
    ".cargo/git": "cargo",
    "go/pkg": "go",
    ".m2/repository": "mvn",
    ".gradle": "gradle",
    ".yarn": "yarn",
    ".bun/install/cache": "bun",
    ".local/share/pnpm": "pnpm",
    ".local/share/uv": "uv",
    ".nuget/packages": "dotnet",
}

# What a command nobody was asked about has no business with in the home folder. Not the logins of gh and the like: it would report that nobody is logged in.
_PRIVATE = (
    *credentials.FOLDERS,
    *credentials.FILES,
    ".koda",
    ".zsh_history",
    ".zsh_sessions",
    ".bash_history",
    ".python_history",
    ".node_repl_history",
    ".psql_history",
)


def _home() -> Path | None:
    try:
        return Path.home()
    except (RuntimeError, OSError):
        return None


def _stores() -> list[Path]:
    """The stores that are there, and the folders the user has added in KODA_WRITABLE."""
    home = _home()
    known = [home / name for name in _STORES] if home else []
    added = [Path(folder).expanduser() for folder in load_model_settings().koda_writable.split(os.pathsep) if folder]
    return [folder for folder in [*known, *added] if folder.is_dir()]


def _written_too(ws: Workspace) -> list[str]:
    """What a command has to write outside the workspace: the temp folder, the stores, the active environment, and the data of the repository around it."""
    if home := _home():
        for name, program in _STORES.items():
            if program and shutil.which(program):       # a first install could not make its store itself where the home folder is read-only
                with suppress(OSError):
                    (home / name).mkdir(parents=True, exist_ok=True)
    active = [place for name in ("VIRTUAL_ENV", "CONDA_PREFIX") if (place := os.environ.get(name, "")) != sys.prefix]       # not koda's own
    out = [*map(str, [*_temp_folders(), *_stores()]), *active]
    if (r := _ask_git(ws.root, "rev-parse", "--git-common-dir")) and r.stdout.strip():
        out.append(str((ws.root / os.fsdecode(r.stdout.strip())).resolve()))
    return [p for p in dict.fromkeys(out) if os.path.isdir(p) and not Path(p).resolve().is_relative_to(ws.root)]


def writable_places() -> str:
    """For the system prompt: what a command can write, where that is not everything."""
    if not _has_bwrap():
        return ""
    home = _home()
    places = ["/tmp", *(f"~/{p.relative_to(home)}" if home and p.is_relative_to(home) else str(p) for p in _stores())]
    return section("command", "writable", places=", ".join(f"`{p}`" for p in places))


def _private_places(ws: Workspace) -> list[Path]:
    home = _home()
    places = [(home / name).resolve() for name in _PRIVATE if os.path.exists(home / name)] if home else []
    # Who wants no history makes it a link to /dev/null, which every command needs.
    return [p for p in places if not ws.root.is_relative_to(p) and not p.is_relative_to("/dev")]


# --- what stands in front of a command ---

def _bwrap_prefix(ws: Workspace, writable: bool = True) -> list[str]:
    """Everything is as the user has it, processes and ports included, but only the workspace and _written_too() can be written, or nothing.
    Empty where bubblewrap cannot work."""
    if not _has_bwrap():
        _warn_once()     # the user should know whether there is a real boundary
        return []
    # No --new-session: koda has started one, and what a command leaves running has to stay in its group.
    prefix = ["bwrap", "--ro-bind", "/", "/", "--proc", "/proc", "--die-with-parent"]
    if writable:
        prefix += ["--dev-bind", "/dev", "/dev"]
        for place in [*_written_too(ws), str(ws.root)]:
            prefix += ["--bind", place, place]
    else:
        prefix += ["--dev", "/dev"]
        for place in _private_places(ws):           # an empty folder or file in the place of each
            prefix += ["--tmpfs", str(place)] if place.is_dir() else ["--ro-bind", "/dev/null", str(place)]
    return [*prefix, "--"]


# No network and no sockets (docker), no other processes, settings or programs. What is left can look at everything and compute.
_SEALED = ('(deny lsopen)(deny network*)(deny signal)(allow signal (target same-sandbox))(deny appleevent-send)(deny user-preference-write)'
           '(deny process-exec* (literal "/usr/bin/open") (literal "/usr/bin/osascript") (literal "/bin/launchctl"))')


def _seatbelt_prefix(ws: Workspace) -> list[str] | None:
    """macOS counterpart of the read-only forms. One is enough: ps, lsof and git tell the same in it as outside."""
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


def readonly_prefix(ws: Workspace) -> list[str]:
    """For a command that only reads. It sees everything as it is, whether a server runs for one. Empty when the system offers nothing."""
    return _seatbelt_prefix(ws) or _bwrap_prefix(ws, writable=False)


def sealed_prefix(ws: Workspace) -> list[str]:
    """For a command nobody was asked about that may do more: it has no network either and no hold on other processes. Empty when the system offers nothing."""
    if _has_bwrap() and not _bwrap_refuses("--unshare-all"):
        return ["bwrap", "--unshare-all", *_bwrap_prefix(ws, writable=False)[1:]]
    return _seatbelt_prefix(ws) or []


# --- the temp folder ---

def _temp_folders() -> list[Path]:
    return [Path(folder).resolve() for folder in ("/tmp", tempfile.gettempdir())]


def temp_file(path: str, root: Path) -> Path | None:
    """The file in a temp folder that a path means, None for one that leads elsewhere."""
    if not os.path.isabs(path) or "\0" in path:
        return None
    found = Path(path).resolve()
    return found if any(folder in found.parents for folder in _temp_folders()) and not found.is_relative_to(root) else None


def find_file(ws: Workspace, path: str) -> Path:
    """Where the file tools find a path: in the workspace, or in the temp folder, where a helper script is better kept than in the project."""
    try:
        return ws.resolve(path)
    except SandboxError:
        if found := temp_file(path, ws.root):
            return found
        raise
