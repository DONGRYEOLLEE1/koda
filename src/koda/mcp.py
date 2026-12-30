from __future__ import annotations

import asyncio
import atexit
import errno
import hashlib
import json
import os
import re
import shlex
import shutil
import socket
import ssl
import threading
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass, field
from datetime import timedelta
from pathlib import Path
from typing import NamedTuple

import httpx
from langchain_core.tools import ToolException
from langchain_core.utils.function_calling import convert_to_openai_tool
from pydantic import ValidationError

from . import trust
from .artifacts import redact
from .config import _env_files, in_the_way, koda_home, read_env, store_of
from .facts import Fact, fact, in_words
from .proc import before_a_signal
from .prompts import load_prompt
from .textfile import tame, write_atomic
from .transcript import _sendable
from .words import phrase

_ENV_REF = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")
_ADDRESS = re.compile(r"((?<!\w)\w[\w+.-]*://)(?:[^\s/@'\"]*@)?([^\s/?#'\"]+)[^\s'\"]*")
_HEADER = re.compile(r"\bb'[^']*'|\bb\"[^\"]*\"")         # as httpx repeats one that it refuses
_LOG_BYTES = 4 * 1024 * 1024        # of the stderr of the servers. A longer log begins anew when the next one starts
# What a definition says to koda. The adapter ends at a key that it does not know.
_FOR_KODA = {"enabled", "startup_timeout", "tool_timeout"}
_STARTUP_S = 30
_TOOL_S = 15 * 60       # a build or another agent behind a server takes its time, and an answer can get lost without a sign
_SESSION_UNKNOWN = 32600        # the code of the SDK, and of nobody else, where an HTTP server no longer knows the session
_NAME_CHARS = 64        # of a tool. OpenAI and Gemini refuse the whole request when one is longer


def child_log_path(cwd: str | Path | None) -> Path:
    """Where the stderr of the stdio servers goes, one file for each folder they work in."""
    return store_of(cwd or Path.home()) / "logs" / "mcp.log"


def log_size(path: Path) -> int:
    """0 also for one that is not there, or where koda may not look."""
    try:
        return path.stat().st_size
    except OSError:
        return 0


def _env_values(project: bool = True) -> dict:
    """What ${NAME} stands for: the .env files, and the environment on top of them. project: with that of the folder, which has no say in the user's own servers."""
    values: dict = {}
    for f in _env_files():
        if project or f != ".env":
            values.update({name: value for name, value in read_env(f).items() if value})
    return values | os.environ


def _expand(spec, values: dict):
    """A variable that is not set stays as it is, so that it can be named."""
    if isinstance(spec, str):
        return _ENV_REF.sub(lambda m: values.get(m[1], m[0]), spec)
    if isinstance(spec, dict):
        return {k: _expand(v, values) for k, v in spec.items()}
    if isinstance(spec, list):
        return [_expand(v, values) for v in spec]
    return spec


_HTTP = {"http", "streamable-http", "streamable_http"}      # the names programs have for one way to a server
# What a value has to be, and an example. Another kind would only come out when the server is started, in the words of a library.
_KINDS = {
    "command": (str, '"…"'), "args": (list, '["…"]'), "env": (dict, '{"…": "…"}'), "cwd": (str, '"…"'), "url": (str, '"…"'), "headers": (dict, '{"…": "…"}'),
    "type": (str, '"…"'), "transport": (str, '"…"'), "enabled": (int, "true"), "disabled": (int, "true"), "startup_timeout": ((int, float), "30"), "tool_timeout": ((int, float), "30"),
}


def filled(spec, values: dict | None = None) -> dict:
    """A definition with its variables, the transport its address or command stands for, and `npx -y pkg` in one line taken apart.
    Other programs say `type` for the transport and `disabled` for what koda calls enabled."""
    if not isinstance(spec, dict):
        raise ValueError(fact("server_no_object"))
    spec = {k: v for k, v in _expand(spec, _env_values() if values is None else values).items() if v is not None}
    for name, (kind, example) in _KINDS.items():
        if name in spec and not isinstance(spec[name], kind):
            if spec[name]:
                raise ValueError(fact("server_bad_value", name=name, example=example))
            del spec[name]          # `"env": []` or `"args": ""`, where a program had nothing to write
    if (url := spec.get("url")) and "://" not in url and not url.startswith("${"):
        raise ValueError(fact("server_bad_value", name="url", example='"https://…"'))
    kind = spec.pop("type", "") or ("http" if "url" in spec else "stdio" if "command" in spec else "")
    if kind := spec.get("transport", kind):
        spec["transport"] = "streamable_http" if kind in _HTTP else kind
    if "disabled" in spec:
        off = spec.pop("disabled")
        spec.setdefault("enabled", not off)
    if spec.get("transport") == "stdio" and (command := spec.get("command")) and not spec.get("args"):
        spec["command"], *spec["args"] = [command] if shutil.which(command) else shlex.split(command) or [""]            # which is there: a program with a blank in its path
    return spec


def merged(old: dict, new: dict) -> dict:
    """A definition on top of an older one of the same server. A new address must not get the headers and keys of the old one."""
    return new if new.get("url") or new.get("command") else {**old, **new}


def _user_dir() -> Path | None:
    return home / "mcps" if (home := koda_home()) else None


def mcp_dirs(workspace: str | Path, mcps_dir: str | None = None) -> list[Path]:
    """The folders with definitions: the user's own, then that of the project, which is read last and wins."""
    # Not resolved itself: where it stands decides who has to agree to it, and it can be a link.
    project = Path(mcps_dir).resolve() if mcps_dir else Path(workspace).resolve() / "mcps"
    user = _user_dir()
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
    if values is None:          # and not when it is empty: _env_values() asks trust.py, and that asks here
        values = _env_values()
    found: dict[str, dict] = {}
    try:
        files = _files(folder)
    except OSError as e:
        other = isinstance(e, NotADirectoryError) and folder.name == "mcps" and folder != _user_dir()         # a program of the project, as `go build` leaves one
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
                if isinstance(spec, dict) and (spec.get("disabled") or not spec.get("enabled", True)):          # nobody has to hear of one that is not used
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


class _Session(NamedTuple):
    """What there is while a server is connected."""

    client: object              # mcp.ClientSession
    calls: dict                 # {name of a tool: how to call it}
    task: asyncio.Task          # holds the session. Its result is what has ended it
    stop: asyncio.Event


@dataclass(eq=False)       # two servers with the same fields are still two, each with a process of its own
class McpServer:
    """A server of the settings, and what became of it."""

    name: str
    scope: str                          # "user" or "project": whose folder defines it
    spec: dict = field(repr=False)      # its definition with everything filled in. It can hold keys
    tools: list = field(default_factory=list)
    left_out: list = field(default_factory=list)        # names of tools whose arguments cannot be read
    error: str = ""
    broken: bool = False                # the definition cannot be used, so there is nothing to connect to
    enabled: bool = True                # as the settings have it, until /mcp switches it for this session
    log: Path | None = None             # for the stderr of its program. None: the one that all servers of its folder share
    _session: _Session | None = field(default=None, repr=False)

    @property
    def conn(self) -> dict:
        return {k: v for k, v in self.spec.items() if k not in _FOR_KODA}

    @property
    def startup_timeout(self) -> float:
        """Seconds until its tools have to be there."""
        return self.spec.get("startup_timeout", _STARTUP_S)

    @property
    def tool_timeout(self) -> float:
        """Seconds a call may take."""
        return self.spec.get("tool_timeout", _TOOL_S)

    @property
    def transport(self) -> str:
        return {"streamable_http": "http", "stdio": "stdio"}.get(self.conn.get("transport", ""), self.conn.get("transport", "?"))

    @property
    def target(self) -> str:
        """Its address or its command line, for the user."""
        args = self.conn.get("args") or []
        words = [self.conn["url"]] if self.conn.get("url") else [self.conn.get("command", ""), *(args if isinstance(args, list) else [args])]
        return tame(_without_keys(" ".join(map(str, words))))

    @property
    def active_tools(self) -> list:
        return self.tools if self.enabled else []


def server_of(name: str, spec: dict, cwd: str | Path | None = None, scope: str = "user") -> McpServer:
    """cwd: where a stdio server runs that does not say, so that its files get into the workspace."""
    if cwd and spec.get("transport") == "stdio":
        spec = {"cwd": str(cwd), **spec}
    missing, enabled = sorted(set(_ENV_REF.findall(json.dumps(spec, ensure_ascii=False)))), spec.get("enabled", True)
    error = fact("server_no_variables", names=", ".join(missing)) if missing else fact("server_no_target") if enabled and not (spec.get("url") or spec.get("command")) else ""
    return McpServer(name, scope, spec, error=error, broken=bool(error), enabled=enabled)


def mcp_servers(dirs, cwd: str | Path | None = None) -> list[McpServer]:
    """The servers that the folders define, each folder on top of those before it."""
    user = _user_dir()
    found: dict[str, tuple[str, dict, str]] = {}        # name: (scope, definition, why it cannot be used)
    for folder in map(Path, [dirs] if isinstance(dirs, (str, Path)) else dirs):
        scope = "user" if user and folder.resolve() == user.resolve() else "project"
        definitions, wrong = definitions_in(folder, _env_values(project=scope == "project"))
        if scope == "project" and folder.name == "mcps" and (cwd is None or folder.parent == Path(cwd).resolve()) and not trust.answer(folder.parent):
            # Starting a server runs whatever its definition names, and it can have come with the repository. Not one the user has named with --mcps-dir.
            asked = [name for name, spec in definitions.items() if spec != {"enabled": False}]
            wrong |= dict.fromkeys(asked, fact("server_not_allowed"))
        for name, spec in definitions.items():
            whose, old, why = found.get(name, (scope, {}, ""))
            own = spec.get("url") or spec.get("command")
            found[name] = scope if own else whose, merged(old, spec), "" if own else why
        found |= {name: (scope, {}, why) for name, why in wrong.items()}        # also in the place of the user's own: which of the two is meant nobody knows
    return [McpServer(name, scope, spec, error=why, broken=True) if why else server_of(name, spec, cwd, scope)
            for name, (scope, spec, why) in found.items()]


class _Host:
    """A thread whose loop holds all sessions. A turn has a loop of its own, and a server such as Playwright has to keep its open page between calls."""

    def __init__(self) -> None:
        self._loop: asyncio.AbstractEventLoop | None = None
        self._lock = threading.Lock()
        self.tasks: dict[asyncio.Task, tuple[asyncio.Future, asyncio.Event]] = {}       # of all sessions: (whether it is open, how to end it)
        self._locks: dict[str, asyncio.Lock] = {}

    def lock(self, server: McpServer) -> asyncio.Lock:
        """By the name, so that a server whose settings have changed has ended before it starts anew."""
        return self._locks.setdefault(server.name, asyncio.Lock())

    @property
    def loop(self) -> asyncio.AbstractEventLoop:
        with self._lock:
            if self._loop is None:
                self._loop = asyncio.new_event_loop()
                threading.Thread(target=self._loop.run_forever, name="koda-mcp", daemon=True).start()
                atexit.register(self.close_all)
                before_a_signal(self.close_all)
        return self._loop

    async def run(self, coro):
        return await asyncio.wrap_future(asyncio.run_coroutine_threadsafe(coro, self.loop))

    def close_all(self) -> None:
        """Ends all sessions, so that no server process outlives koda."""
        async def close() -> None:
            for task, (opened, stop) in self.tasks.items():
                if opened.done():
                    stop.set()
                elif not task.cancelling():       # a second one would interrupt the orderly end of the process
                    task.cancel()
            if self.tasks:
                await asyncio.wait(self.tasks)

        if self._loop:
            with suppress(Exception, KeyboardInterrupt):       # a server that does not end gets no more time
                asyncio.run_coroutine_threadsafe(close(), self._loop).result(timeout=5)


_host = _Host()


class ServerGone(ToolException):
    """There is no session behind a tool any more."""

    def __init__(self, server: McpServer, why: str):
        super().__init__(load_prompt("server_gone").format(name=server.name, why=why))


def _log(path: Path):
    """The log of the servers, open for what they have to say. One that cannot be written keeps none of them from its work."""
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        if log_size(path) > _LOG_BYTES:
            path.write_text("")         # the others who write into it go on behind this
        return open(path, "a", encoding="utf-8", errors="replace")
    except OSError:
        return open(os.devnull, "w")


_LAST, _WIDE = 10, 300          # lines of what a program has said that are shown, and letters of each


def last_words(spec: dict, path: Path) -> list[str]:
    """What a program has written into its log, without the keys that its definition names. One that stands in a single line prints all of itself with its error."""
    try:
        with open(path, "rb") as f:
            f.seek(max(0, log_size(path) - 65_536))
            text = f.read().decode("utf-8", "replace")
    except OSError:
        return []
    values = _env_values()
    for name in _ENV_REF.findall(json.dumps(spec)):
        if len(values.get(name, "")) > 7:           # a shorter one is no key, and other words can have it in them
            text = text.replace(values[name], f"${{{name}}}")
    lines = [line[:9 * _WIDE] for line in text.splitlines() if line.strip()][-_LAST:]            # looking for addresses in all of a long one takes seconds
    return [line[:_WIDE] + "…" * (len(line) > _WIDE) for line in _without_keys("\n".join(lines)).splitlines()]


@asynccontextmanager
async def _connected(server: McpServer, **options):
    """A client session. koda starts a stdio server itself: the adapter leaves its stderr on the terminal, where Textual draws."""
    from langchain_mcp_adapters import sessions
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    conn = server.conn
    if not conn.get("transport"):
        raise ValueError(fact("server_no_target"))
    if conn["transport"] != "stdio":
        # Without a time of its own five minutes of silence end the connection.
        conn = {"sse_read_timeout": server.tool_timeout, **conn, "session_kwargs": options}
        takes = {"sse": sessions.SSEConnection, "websocket": sessions.WebsocketConnection}.get(conn["transport"], sessions.StreamableHttpConnection)
        async with sessions.create_session({k: v for k, v in conn.items() if k in takes.__annotations__}) as session:
            yield session
        return
    with _log(server.log or child_log_path(conn.get("cwd"))) as log:
        async with stdio_client(StdioServerParameters(**conn), errlog=log) as (read, write), ClientSession(read, write, **options) as session:
            yield session


async def _serve(server: McpServer, opened: asyncio.Future, stop: asyncio.Event) -> Exception | None:
    """Holds a session until stop, because an anyio scope has to be left by the task that entered it. Returns what has ended it before that."""
    from langchain_mcp_adapters.tools import load_mcp_tools as adapter_tools
    from mcp.shared.message import SessionMessage
    from mcp.types import JSONRPCMessage

    async def unreadable(message) -> None:
        # The SDK drops an answer with half an emoji in it, as slice() in JavaScript leaves one, and its call would wait until the time is over.
        with suppress(Exception):       # any other line that is no message, such as a log on stdout
            answer = _sendable(json.loads(message.errors()[0]["input"]))
            await session._handle_response(SessionMessage(JSONRPCMessage.model_validate(answer)))

    try:
        async with _connected(server, read_timeout_seconds=timedelta(seconds=server.tool_timeout), message_handler=unreadable) as session:
            await session.initialize()
            opened.set_result((session, await adapter_tools(session)))
            await stop.wait()
    except BaseException as e:          # also of a cancelled one: nobody would hear an exception of this task
        return e if isinstance(e, Exception) else None


async def _open(server: McpServer) -> None:
    """Connects a server, under its lock. What goes wrong stands in server.error."""
    await _shut(server)
    opened, stop = asyncio.get_running_loop().create_future(), asyncio.Event()
    task = asyncio.create_task(_serve(server, opened, stop))
    _host.tasks[task] = opened, stop
    task.add_done_callback(_host.tasks.pop)
    try:
        await asyncio.wait({opened, task}, timeout=server.startup_timeout, return_when=asyncio.FIRST_COMPLETED)
        if not opened.done():
            raise task.done() and task.result() or TimeoutError(fact("server_slow", seconds=server.startup_timeout))
        client, tools = opened.result()
        named, server.left_out = {}, []
        for t in tools:
            try:
                convert_to_openai_tool(t)           # as every request does with it, and one that cannot be read would fail them all
                named[name_of(server.name, t.name)] = t
            except Exception:
                server.left_out.append(tame(t.name))
        server._session, server.error = _Session(client, {name: t.coroutine for name, t in named.items()}, task, stop), ""
        server.tools = [_hop(server, name, t) for name, t in named.items()]
    except Exception as e:
        server.error = _describe(e)
    finally:
        if not opened.done():
            task.cancel()


async def _shut(server: McpServer) -> None:
    """Ends the session. The tools stay in the list, or nobody could call the server back."""
    if session := server._session:
        server._session = None
        session.stop.set()
        await asyncio.wait({session.task}, timeout=5)


async def _close(server: McpServer, force: bool = False) -> None:
    async with _host.lock(server):
        if force or not server.enabled:         # the user can have switched it on again while this waited
            await _shut(server)
            server.tools = []


def name_of(server: str, tool: str) -> str:
    """What the agent calls a tool of a server. Never by a name of koda's own, and in the letters that every service takes."""
    given = f"mcp__{server}__{tool}"
    name = re.sub(r"[^A-Za-z0-9_-]", "_", given)
    if name == given and len(name) <= _NAME_CHARS:
        return name
    return f"{name[:_NAME_CHARS - 9]}_{hashlib.sha256(given.encode()).hexdigest()[:8]}"         # or two that had to be changed could become one


def _hop(server: McpServer, name: str, tool):
    """A tool as a turn gets it. The turn keeps it while the server may be connected anew, so the session is looked up at every call."""
    async def call(**kw):
        return await _host.run(_call(server, name, kw))

    tool.name, tool.coroutine = name, call
    return tool


async def _call(server: McpServer, name: str, args: dict):
    """A server that is not connected is connected first. A session that turns out to be over fails the call: only the agent can decide what to repeat."""
    async with _host.lock(server):          # two calls side by side open it once
        if server._session is None and server.enabled:
            await _open(server)
        session = server._session
    if session is None or name not in session.calls:
        raise ServerGone(server, fact("server_off") if not server.enabled else server.error or fact("server_no_tool"))
    try:
        return await _answer(session, session.calls[name](**args))
    except Exception as e:
        if not await _has_ended(server, session, e):
            raise
        async with _host.lock(server):
            if first := server._session is session:
                await _shut(server)
            why = _describe(session.task.done() and session.task.result() or e)
            if first:
                server.error = why
        raise ServerGone(server, why) from e


async def _answer(session: _Session, request):
    """What the server answers. An HTTP session that breaks off never tells those who wait for an answer, so its end is watched too."""
    asked = asyncio.ensure_future(request)
    try:
        await asyncio.wait({asked, session.task}, return_when=asyncio.FIRST_COMPLETED)
        if asked.done():
            return asked.result()
        raise ConnectionError(fact("server_ended"))
    finally:
        asked.cancel()


async def _has_ended(server: McpServer, session: _Session, e: Exception) -> bool:
    """Whether the error of a call means that the session is over, and not this call alone."""
    from anyio import BrokenResourceError, ClosedResourceError, EndOfStream
    from mcp import McpError
    from mcp.types import CONNECTION_CLOSED

    code = e.error.code if isinstance(e, McpError) else 0
    if code == CONNECTION_CLOSED:       # servers give this code to failures of their own too, and then they still answer
        try:
            await asyncio.wait_for(session.client.send_ping(), server.startup_timeout)
        except Exception as silence:
            e = silence
    return session.task.done() or code == _SESSION_UNKNOWN or isinstance(e, (BrokenResourceError, ClosedResourceError, EndOfStream))


def _without_keys(text: str) -> str:
    """Of an address only the host stays: hosted servers hand out some with the key in the path."""
    return redact(_HEADER.sub("…", _ADDRESS.sub(r"\1\2/…", text)))[0]


def _describe(e: BaseException) -> str:
    """An error for the user and for the agent."""
    while isinstance(e, BaseExceptionGroup):        # of anyio, around the error that began it all
        e = e.exceptions[0]
    from anyio import BrokenResourceError, ClosedResourceError, EndOfStream
    from mcp import McpError
    from mcp.types import CONNECTION_CLOSED
    if e.args and isinstance(e.args[0], Fact):
        return e.args[0]
    if isinstance(e, (BrokenResourceError, ClosedResourceError, EndOfStream, BrokenPipeError)):
        return fact("server_ended")
    if isinstance(e, McpError):
        if e.error.code == _SESSION_UNKNOWN:
            return fact("server_unknown")
        # Servers give this code to failures of their own too, and these they put into words.
        return fact("server_ended") if (e.error.code, e.error.message) == (CONNECTION_CLOSED, "Connection closed") else _without_keys(e.error.message)
    if isinstance(e, ValidationError):          # its own text repeats the values
        return "; ".join(f"{'.'.join(map(str, p['loc']))}: {p['msg']}" for p in e.errors())
    if isinstance(e, FileNotFoundError) and e.filename:         # its command, or the folder it shall run in
        return fact("server_not_found", path=e.filename)
    if isinstance(e, (httpx.ConnectError, ConnectionError, ssl.SSLError, socket.gaierror)):
        return fact("server_not_reached", why=_without_keys(re.sub(r"^\[Errno -?\d+\] ", "", str(e))))
    if words := in_the_way(e):
        return in_words(e, words)
    if isinstance(e, OSError) and e.strerror:
        return in_words(e)
    response = getattr(e, "response", None)     # of httpx
    if hasattr(response, "status_code"):
        return f"{response.status_code} {response.reason_phrase}".strip()
    return _without_keys(f"{type(e).__name__}: {e}").removesuffix(": ")


async def connect_server(server: McpServer) -> McpServer:
    """Connects a server, anew if it was connected. What goes wrong stands in server.error."""
    async def connect() -> None:
        async with _host.lock(server):
            await _open(server)

    if not server.broken:
        await _host.run(connect())
        if server.error:
            server.tools = []
    return server


async def disconnect_server(server: McpServer) -> McpServer:
    """Ends the session of a server that is switched off, and with it the process of a stdio server."""
    await _host.run(_close(server))
    return server


def close_mcp() -> None:
    """Ends all sessions. To be called while the threads of koda still run."""
    _host.close_all()


async def connect_mcp(dirs, cwd: str | Path | None = None, before=(), in_use: bool = False) -> list[McpServer]:
    """Connects every server of the settings; one that fails does not touch the others.

    before: the servers of the last call. Those with the same settings go on as they are, and the others are closed.
    in_use: not yet, because a turn is at work and may hold their tools. Whoever calls closes them later.
    """
    async def connect() -> list[McpServer]:
        have, servers = {s.name: s for s in before}, []
        for new in mcp_servers(dirs, cwd):
            old = have.get(new.name)
            servers.append(old if old and not new.broken and old.spec == new.spec else new)
        gone = [] if in_use else [s for s in before if s not in servers or not s.enabled]
        absent = [s for s in servers if s.enabled and s._session is None]       # one that is switched off stays out of the prompt too
        await asyncio.gather(*(_close(s, force=True) for s in gone), *map(connect_server, absent))
        return servers

    return await _host.run(connect())       # connecting imports the adapter, and that second must not stop the loop of a screen


async def load_mcp_tools(dirs, on_log=None, cwd: str | Path | None = None) -> list:
    """The tools of all servers that could be connected."""
    tools: list = []
    for s in await connect_mcp(dirs, cwd):
        tools += s.tools
        if on_log:
            on_log(phrase("mcp.not_loaded", server=s.name, why=s.error) if s.error else phrase("mcp.loaded", server=s.name, n=len(s.tools)))
            if s.left_out:
                on_log(phrase("mcp.left_out", server=s.name, tools=", ".join(s.left_out)))
    return tools
