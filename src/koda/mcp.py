from __future__ import annotations

import asyncio
import atexit
import hashlib
import json
import os
import re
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
from .credentials import redact
from .config import in_the_way, store_of
from .facts import Fact, fact, in_words
from .mcpconfig import (
    ENV_REF,
    checked_switch,
    config_path as config_path,
    definitions_in,
    env_values,
    filled as filled,
    find_config as find_config,
    mcp_dirs as mcp_dirs,
    merged,
    read_servers as read_servers,
    remove_config as remove_config,
    set_enabled as set_enabled,
    user_dir,
    write_config as write_config,
)
from .proc import before_a_signal
from .prompts import load_prompt
from .textfile import tame
from .transcript import _sendable
from .words import phrase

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


class _Session(NamedTuple):
    """What there is while a server is connected."""

    client: object              # mcp.ClientSession
    calls: dict                 # {name of a tool: how to call it}
    task: asyncio.Task          # holds the session. Its result is what has ended it
    stop: asyncio.Event
    read_only: frozenset[str] = frozenset()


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
    project: Path | None = None         # only when a project contributes settings that require trust
    _cwd: str | Path | None = field(default=None, repr=False)
    _session: _Session | None = field(default=None, repr=False)

    def __post_init__(self) -> None:
        if not self.broken:
            try:
                if checked_switch(self.spec) is False:
                    self.enabled = False
            except ValueError as e:
                self.broken, self.error = True, e.args[0]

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
    missing, enabled = sorted(set(ENV_REF.findall(json.dumps(spec, ensure_ascii=False)))), spec.get("enabled", True)
    error = fact("server_no_variables", names=", ".join(missing)) if missing else fact("server_no_target") if enabled and not (spec.get("url") or spec.get("command")) else ""
    return McpServer(name, scope, spec, error=error, broken=bool(error), enabled=enabled)


def mcp_servers(dirs, cwd: str | Path | None = None) -> list[McpServer]:
    """The servers that the folders define, each folder on top of those before it."""
    user = user_dir()
    projects: dict[str, Path] = {}
    found: dict[str, tuple[str, dict, str]] = {}        # name: (scope, definition, why it cannot be used)
    for folder in map(Path, [dirs] if isinstance(dirs, (str, Path)) else dirs):
        scope = "user" if user and folder.resolve() == user.resolve() else "project"
        definitions, wrong = definitions_in(folder, env_values(project=scope == "project"))
        if scope == "project" and folder.name == "mcps" and (cwd is None or folder.parent.resolve() == Path(cwd).resolve()):
            # Starting a server runs whatever its definition names, and it can have come with the repository. Not one the user has named with --mcps-dir.
            asked = [name for name, spec in definitions.items() if spec != {"enabled": False}]
            projects.update(dict.fromkeys(asked, folder.parent.resolve()))
            if asked and not trust.answer(folder.parent):
                wrong |= dict.fromkeys(asked, fact("server_not_allowed"))
        for name, spec in definitions.items():
            whose, old, why = found.get(name, (scope, {}, ""))
            own = spec.get("url") or spec.get("command")
            found[name] = scope if own else whose, merged(old, spec), "" if own else why
        found |= {name: (scope, {}, why) for name, why in wrong.items()}        # also in the place of the user's own: which of the two is meant nobody knows
    servers = []
    for name, (scope, spec, why) in found.items():
        server = McpServer(name, scope, spec, error=why, broken=True) if why else server_of(name, spec, cwd, scope)
        server.project, server._cwd = projects.get(name), cwd
        servers.append(server)
    return servers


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

    def __init__(self, server: McpServer, why: str, *, uncertain: bool = False):
        self.uncertain = uncertain         # a request may have taken effect before its answer was lost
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
    values = env_values()
    for name in ENV_REF.findall(json.dumps(spec)):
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


def _still_trusted(server: McpServer) -> bool:
    """An empty folder needs no approval. That does not authorize a tool whose original definition was removed or replaced."""
    if server.project is None:
        return True
    for current in mcp_servers(mcp_dirs(server.project), server._cwd):
        if current.name == server.name:
            return not current.broken and current.project == server.project and current.conn == server.conn
    return False


async def _allowed(server: McpServer) -> bool:
    """A running turn may hold a tool from before the user withdrew trust."""
    if server.project and not await asyncio.to_thread(_still_trusted, server):
        server.error = fact("server_not_allowed")
        await _shut(server)
        return False
    return True


def read_only_hint(tool) -> bool:
    """Only a literal true counts. The approval policy still decides whether to accept the hint."""
    return (tool.metadata or {}).get("readOnlyHint") is True


async def _open(server: McpServer) -> None:
    """Connects a server, under its lock. What goes wrong stands in server.error."""
    await _shut(server)
    if not await _allowed(server):
        return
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
        reads = frozenset(name for name, t in named.items() if read_only_hint(t))
        server._session, server.error = _Session(client, {name: t.coroutine for name, t in named.items()}, task, stop, reads), ""
        server.tools = [_hop(server, name, t, name in reads) for name, t in named.items()]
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
    # A separator inside either part, or an underscore touching it, can give two tools the same grant.
    ambiguous = "__" in server or "__" in tool or server.endswith("_") or tool.startswith("_")
    if not ambiguous and name == given and len(name) <= _NAME_CHARS:
        return name
    identity = json.dumps([server, tool]) if ambiguous else given
    return f"{name[:_NAME_CHARS - 9]}_{hashlib.sha256(identity.encode()).hexdigest()[:8]}"


def _hop(server: McpServer, name: str, tool, read_only: bool):
    """A tool as a turn gets it. The turn keeps it while the server may be connected anew, so the session is looked up at every call."""
    async def call(**kw):
        return await _host.run(_call(server, name, kw, read_only=read_only))

    tool.name, tool.coroutine = name, call
    return tool


async def _call(server: McpServer, name: str, args: dict, *, read_only: bool = False):
    """A server that is not connected is connected first. A session that turns out to be over fails the call: only the agent can decide what to repeat."""
    async with _host.lock(server):          # two calls side by side open it once
        if server._session is None and server.enabled:
            await _open(server)
        elif server._session is not None:
            await _allowed(server)
        session = server._session          # switching a server off applies to the next turn. A held tool can finish on the existing connection.
    # A turn bound as read-only may omit the snapshot and the guard against repeated writes.
    if session is None or name not in session.calls or read_only and name not in session.read_only:
        raise ServerGone(server, fact("server_off") if not server.enabled else server.error or fact("server_no_tool"))
    active = not session.task.done()
    try:
        return await _answer(session, session.calls[name](**args))
    except Exception as e:
        ended = await _has_ended(server, session, e)
        if not ended:
            if active and _lost_response(e):
                raise ServerGone(server, _describe(e), uncertain=True) from e
            raise
        async with _host.lock(server):
            if first := server._session is session:
                await _shut(server)
            error = session.task.done() and not session.task.cancelled() and session.task.result() or e
            why = _describe(error)
            if first:
                server.error = why
        lost = _lost_response(error, ended=True)
        if lost is None and error is not e:       # a generic failure during shutdown says nothing about a pending call
            lost = _lost_response(e, ended=True)
        raise ServerGone(server, why, uncertain=active and lost is True) from e


def _lost_response(error: BaseException, *, ended: bool = False) -> bool | None:
    """True for a lost reply, False for a refusal or failed connection, None for an unrelated error."""
    from anyio import BrokenResourceError, ClosedResourceError, EndOfStream
    from mcp import McpError
    from mcp.types import CONNECTION_CLOSED

    if isinstance(error, BaseExceptionGroup):
        known = [_lost_response(exc, ended=ended) for exc in error.exceptions]
        return any(known) if any(value is not None for value in known) else None
    if isinstance(error, McpError):
        # The SDK wraps its read timeout in an MCP error. The same numeric code can also be a reply from the server.
        return (error.error.code == CONNECTION_CLOSED and ended or
                error.error.code == httpx.codes.REQUEST_TIMEOUT and isinstance(error.__context__, TimeoutError))
    if isinstance(error, httpx.HTTPStatusError):
        return error.response.status_code in (httpx.codes.BAD_GATEWAY, httpx.codes.GATEWAY_TIMEOUT)
    if isinstance(error, (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout, ConnectionRefusedError, socket.gaierror)):
        return False
    if type(error) is ConnectionError or isinstance(error, (TimeoutError, ConnectionResetError, BrokenPipeError, BrokenResourceError, ClosedResourceError,
                                                            EndOfStream, httpx.ReadError, httpx.ReadTimeout, httpx.WriteError, httpx.WriteTimeout, httpx.RemoteProtocolError)):
        return True
    return None


async def _answer(session: _Session, request):
    """What the server answers. An HTTP session that breaks off never tells those who wait for an answer, so its end is watched too."""
    asked = asyncio.ensure_future(request)
    try:
        await asyncio.wait({asked, session.task}, return_when=asyncio.FIRST_COMPLETED)
        if asked.done():
            return asked.result()
        raise ConnectionError(fact("server_ended"))
    finally:
        if not asked.done():
            asked.cancel()
            await asyncio.gather(asked, return_exceptions=True)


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
            same = old and not (old.broken or new.broken) and old.project == new.project and old.spec == new.spec
            servers.append(old if same else new)
        gone = [] if in_use else [s for s in before if s not in servers or not s.enabled]
        absent = [s for s in servers if s.enabled and not s.broken and s._session is None]       # one that is switched off stays out of the prompt too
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
