"""Read, validate and update MCP definitions without opening a server connection."""
from __future__ import annotations

import errno
import json
import os
import re
import shlex
import shutil
from contextlib import suppress
from datetime import timedelta
from pathlib import Path

from . import trust
from .config import _env_files, koda_home, read_env
from .facts import fact, in_words
from .textfile import tame, write_atomic

ENV_REF = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")


def env_values(project: bool = True) -> dict:
    """What ${NAME} stands for: the .env files, and the environment on top of them. project: with that of the folder, which has no say in the user's own servers."""
    values: dict = {}
    for f in _env_files():
        if project or f != ".env":
            values.update({name: value for name, value in read_env(f).items() if value})
    return values | os.environ


def expanded(spec, values: dict):
    """A variable that is not set stays as it is, so that it can be named."""
    if isinstance(spec, str):
        return ENV_REF.sub(lambda m: values.get(m[1], m[0]), spec)
    if isinstance(spec, dict):
        return {k: expanded(v, values) for k, v in spec.items()}
    if isinstance(spec, list):
        return [expanded(v, values) for v in spec]
    return spec


_HTTP = {"http", "streamable-http", "streamable_http"}      # the names programs have for one way to a server
# What a value has to be, and an example. Another kind would only come out when the server is started, in the words of a library.
_KINDS = {
    "command": (str, '"…"'), "args": (list, '["…"]'), "env": (dict, '{"…": "…"}'), "cwd": (str, '"…"'), "url": (str, '"…"'), "headers": (dict, '{"…": "…"}'),
    "type": (str, '"…"'), "transport": (str, '"…"'),
}


def _switch(spec: dict) -> bool | None:
    """A missing switch inherits the previous setting. Older files also use 0 and 1."""
    for name in ("enabled", "disabled"):
        if name in spec and (not isinstance(spec[name], int) or spec[name] not in (0, 1)):
            raise ValueError(fact("server_bad_value", name=name, example="true"))
    if "enabled" in spec:
        return bool(spec["enabled"])
    return not spec["disabled"] if "disabled" in spec else None


def _disabled(spec) -> bool:
    if isinstance(spec, dict):
        with suppress(ValueError):
            return _switch(spec) is False
    return False


def checked_switch(spec: dict) -> bool | None:
    """Validate koda's options and return the optional switch. A timeout must fit the SDK's timedelta and not round down to zero."""
    # A stdio client would start the command even if the trust prompt showed a URL.
    if spec.get("command") and spec.get("url"):
        raise ValueError(fact("server_conflicting_targets"))
    for name in ("startup_timeout", "tool_timeout"):
        if name not in spec:
            continue
        seconds = spec[name]
        if type(seconds) in (int, float):
            with suppress(ValueError, OverflowError):
                if timedelta(seconds=seconds) > timedelta(0):
                    continue
        raise ValueError(fact("server_bad_value", name=name, example="30"))
    return _switch(spec)


def filled(spec, values: dict | None = None) -> dict:
    """A definition with its variables, the transport its address or command stands for, and `npx -y pkg` in one line taken apart.
    Other programs say `type` for the transport and `disabled` for what koda calls enabled."""
    if not isinstance(spec, dict):
        raise ValueError(fact("server_no_object"))
    enabled = checked_switch(spec)
    spec = {k: v for k, v in expanded(spec, env_values() if values is None else values).items() if v is not None and k != "disabled"}
    if enabled is not None:
        spec["enabled"] = enabled
    for name, (kind, example) in _KINDS.items():
        if name in spec and not isinstance(spec[name], kind):
            if name in ("args", "env", "headers") and spec[name] in ("", [], {}):
                del spec[name]          # `"env": []` or `"args": ""`, where a program had nothing to write
            else:
                raise ValueError(fact("server_bad_value", name=name, example=example))
    for name in ("args", "env", "headers"):
        items = spec.get(name, [])
        for key, value in (items.items() if isinstance(items, dict) else enumerate(items)):
            if not isinstance(value, str):
                raise ValueError(fact("server_bad_value", name=f"{name}.{key}", example='"…"'))
    if (url := spec.get("url")) and "://" not in url and not url.startswith("${"):
        raise ValueError(fact("server_bad_value", name="url", example='"https://…"'))
    kind = spec.pop("type", "") or ("http" if "url" in spec else "stdio" if "command" in spec else "")
    if kind := spec.get("transport", kind):
        spec["transport"] = "streamable_http" if kind in _HTTP else kind
    if spec.get("transport") == "stdio" and (command := spec.get("command")) and not spec.get("args"):
        spec["command"], *spec["args"] = [command] if shutil.which(command) else shlex.split(command) or [""]            # which is there: a program with a blank in its path
    return spec


def merged(old: dict, new: dict) -> dict:
    """A definition on top of an older one of the same server. A new address must not get the headers and keys of the old one."""
    return new if new.get("url") or new.get("command") else {**old, **new}


def user_dir() -> Path | None:
    return home / "mcps" if (home := koda_home()) else None


def mcp_dirs(workspace: str | Path, mcps_dir: str | None = None) -> list[Path]:
    """The folders with definitions: the user's own, then that of the project, which is read last and wins."""
    # Not resolved itself: where it stands decides who has to agree to it, and it can be a link.
    project = Path(mcps_dir).resolve() if mcps_dir else Path(workspace).resolve() / "mcps"
    user = user_dir()
    return [user, project] if user and user.resolve() != project.resolve() else [project]


def _data(path: Path):
    return json.loads(path.read_text(encoding="utf-8-sig"))         # some editors on Windows put a mark in front


def _files(folder: Path) -> list[Path]:
    """Those with definitions. The later ones win."""
    return sorted(folder / name for name in os.listdir(folder) if name.endswith(".json"))


def read_servers(path: Path) -> dict:
    """{name: definition} as the file has them. ValueError with the reason when it has none."""
    if not path.is_file():
        raise ValueError(fact("server_no_file"))         # whoever opens a pipe waits without end
    data = _data(path)
    servers = data.get("mcpServers") if isinstance(data, dict) else None
    if servers is None:
        raise ValueError(fact("server_no_servers"))
    if not isinstance(servers, dict):
        raise ValueError(fact("server_wrong_shape"))
    return servers


def definitions_in(folder: Path, values: dict | None = None) -> tuple[dict[str, dict], dict[str, str]]:
    """({server: definition}, {file or server that cannot be used: why}). values: what ${NAME} stands for."""
    if values is None:          # and not when it is empty: env_values() asks trust.py, and that asks here
        values = env_values()
    found: dict[str, dict] = {}
    try:
        files = _files(folder)
    except OSError as e:
        other = isinstance(e, NotADirectoryError) and folder.name == "mcps" and folder != user_dir()         # a program of the project, as `go build` leaves one
        return {}, {} if other or isinstance(e, FileNotFoundError) else {folder.name: in_words(e)}
    wrong = {f.name: fact("server_only_json") for f in folder.glob("*.y*ml")}         # koda 0.2 read them too. This goes with 0.4
    for f in files:
        try:
            servers = read_servers(f)
        except Exception as e:
            wrong[f.name] = in_words(e) if isinstance(e, OSError) else fact("server_bad_file", why=e)
            continue
        for name, spec in servers.items():
            if tame(name) != name:
                wrong[tame(name)] = fact("server_bad_name", file=f.name)
                continue
            wrong.pop(name, None)
            try:
                found[name] = merged(found.get(name, {}), filled(spec, values))
            except ValueError as e:         # also a command with a quote that is not closed
                if _disabled(spec):          # nobody has to hear of one that is not used
                    found[name] = {**found.get(name, {}), "enabled": False}
                else:
                    wrong[name] = fact("server_bad_entry", file=f.name, why=e)
    return found, wrong


def _defines(folder: Path, name: str) -> Path | None:
    """The file of a folder whose definition of a server counts."""
    with suppress(OSError):
        for f in reversed(_files(folder)):
            with suppress(OSError, ValueError):
                if name in read_servers(f):
                    return f
    return None


def config_path(name: str, scope: str = "user", workspace: str | Path = ".", mcps_dir: str | None = None) -> Path:
    """The file for a server: the one that has it already, or a new one. A name such as io.github.acme/tickets must not lead into a folder below, where nobody looks."""
    dirs = mcp_dirs(workspace, mcps_dir)
    folder = dirs[0] if scope == "user" and len(dirs) > 1 else dirs[-1]
    return _defines(folder, name) or folder / f"{re.sub(r'[^\w.@-]+', '-', name)}.json"


def find_config(name: str, workspace: str | Path = ".", mcps_dir: str | None = None) -> Path | None:
    """The file that defines a server, that of the project first."""
    return next(filter(None, (_defines(folder, name) for folder in reversed(mcp_dirs(workspace, mcps_dir)))), None)


def _save(path: Path, data: dict) -> None:
    """Writes a file with definitions, or takes it away when nothing is left in it. Whole or not at all, because other servers stand in it too."""
    with trust.by_the_user(path.parent.parent):
        if data.keys() == {"mcpServers"} and not data["mcpServers"]:
            path.unlink()
            return
        text = (json.dumps(data, ensure_ascii=False, indent=2) + "\n").encode("utf-8", "backslashreplace")         # a path with a byte that is no UTF-8, as JSON writes it
        if old := path.is_file():
            path.open("r+b").close()        # one that the user has closed is not replaced either
        try:
            write_atomic(path.resolve(), text, mode=0o600)
        except OSError as e:
            if not old or e.errno not in (errno.EACCES, errno.EPERM, errno.EBUSY, errno.EROFS):
                raise
            path.write_bytes(text)      # its folder is closed, or it is mounted by itself into a container
        with suppress(OSError):         # it can belong to somebody else
            path.chmod(0o600)       # headers and variables with keys


def _to_change(path: Path) -> tuple[dict, dict]:
    """(what stands in a file, its servers). ValueError when it cannot be read, or the others would be gone."""
    data = _data(path) if path.is_file() else {}
    servers = data.get("mcpServers") or {} if isinstance(data, dict) else None
    if not isinstance(servers, dict):
        raise ValueError(fact("server_wrong_shape"))
    return data, servers


def write_config(path: Path, name: str, spec: dict) -> Path:
    """Puts a server beside those that the file has."""
    data, servers = _to_change(path)
    _save(path, {**data, "mcpServers": {**servers, name: spec}})
    return path


def set_enabled(path: Path, name: str, on: bool) -> Path:
    """Switches a server on or off for good. Where its definition stands in another file, this one gets no more than the switch. ValueError when what stands there is no definition."""
    spec = _to_change(path)[1].get(name, {})
    if not isinstance(spec, dict):
        raise ValueError(fact("server_no_object"))
    return write_config(path, name, {**{k: v for k, v in spec.items() if k != "disabled"}, "enabled": on})


def remove_config(name: str, workspace: str | Path = ".", mcps_dir: str | None = None) -> Path | None:
    """Takes a server out of the folder that defines it. None when none does."""
    path = find_config(name, workspace, mcps_dir)
    if path is None:
        return None
    data = _data(path)
    was = data["mcpServers"].pop(name)
    _save(path, data)
    if isinstance(was, dict) and was.keys() <= {"enabled"} or _defines(path.parent, name):       # this file has only switched it off here, or one beside it has the server too
        return remove_config(name, workspace, mcps_dir) or path
    return path
