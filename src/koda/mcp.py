from __future__ import annotations

import asyncio
import atexit
import json
import os
import sys
import re
import shlex
import threading
import time
from dataclasses import dataclass, field
from datetime import timedelta
from pathlib import Path

from . import trust
from .artifacts import redact
from .config import _env_files, koda_home, read_env, store_of
from .textfile import tame
from .transcript import _sendable

# 설정 값의 ${VAR} 는 .env·환경변수로 치환한다. API 키를 JSON 에 평문으로 두지 않기 위한 것.
_ENV_REF = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")
# 표시용 마스킹: URL 쿼리의 키·토큰 값은 /mcp 화면에 그대로 내보내지 않는다.
_SECRET_PARAM = re.compile(r"(?i)([?&][\w.\-]*(?:key|token|secret|password|auth)[\w.\-]*=)([^&\s]+)")


_CHILD_LOG_MAX = 4 * 1024 * 1024   # 서버가 수다스러우면 로그가 무한히 자란다. 열 때 이 크기를 넘으면 비운다
_CONNECT_S, _PING_S = 20.0, 3.0
_ANSWER_S = 15 * 60     # the longest a call may take. An answer can get lost without a sign, and nobody may be there to press Esc
_AGAIN_S = 60           # how soon a server that could not be opened is tried again
_patched_stdio = False


def child_log_path(cwd: str | Path | None) -> Path:
    """stdio MCP 서버의 stderr 를 모을 파일. 서버의 작업 디렉터리(=워크스페이스)마다 하나다."""
    return store_of(cwd or Path.home()) / "logs" / "mcp.log"


def _patch_stdio_errlog() -> None:
    """stdio 서버의 stderr 를 로그 파일로 돌린다.

    어댑터가 `stdio_client(server_params)` 를 errlog 없이 부르는 탓에 자식이 koda 의 stderr 를 그대로
    물려받는다. Textual 은 바로 그 stderr 에 화면을 그리므로(linux_driver 의 sys.__stderr__) 서버 로그가
    화면을 덮어 렌더링이 깨진다. fd 2 자체를 돌리면 화면이 파일로 새어 나가므로, 자식에게 넘기는
    errlog 만 바꾼다.
    """
    global _patched_stdio
    if _patched_stdio:
        return
    try:
        from contextlib import asynccontextmanager

        from langchain_mcp_adapters import sessions as _sessions

        original = _sessions.stdio_client

        @asynccontextmanager
        async def _to_log(server, errlog=None):
            path = child_log_path(getattr(server, "cwd", None))
            path.parent.mkdir(parents=True, exist_ok=True)
            if path.is_file() and path.stat().st_size > _CHILD_LOG_MAX:
                path.write_text("", encoding="utf-8")
            with open(path, "a", buffering=1, encoding="utf-8", errors="replace") as log:
                async with original(server, errlog=log) as ctx:
                    yield ctx

        _sessions.stdio_client = _to_log
        _patched_stdio = True
    except Exception:
        pass   # 어댑터 구조가 바뀌면 그냥 예전처럼 동작한다(화면이 지저분해질 뿐 기능은 유지)


def _env_values() -> dict:
    """치환에 쓸 값. 계층 .env 파일을 깔고 실제 환경변수가 덮는다(설정 로딩과 같은 우선순위)."""
    values: dict = {}
    for f in _env_files():
        values.update({name: value for name, value in read_env(f).items() if value})
    values.update(os.environ)
    return values


def _expand(spec, values: dict):
    """문자열 값의 ${VAR} 를 치환한다. 없는 변수는 그대로 두어 미설정을 드러낸다."""
    if isinstance(spec, str):
        return _ENV_REF.sub(lambda m: values.get(m.group(1), m.group(0)), spec)
    if isinstance(spec, dict):
        return {k: _expand(v, values) for k, v in spec.items()}
    if isinstance(spec, list):
        return [_expand(v, values) for v in spec]
    return spec


# 연결로 해소되지 않는 설정 단계 오류. 연결을 시도하지 않고 그대로 보여 준다 — 시도하면
# connect_server 가 성공 처리로 error 를 지워, 도구 0개인 정상 서버처럼 보인다.
_CONFIG_ERRORS = ("환경변수 미설정", "형식 오류", "허용 필요")


def is_config_error(error: str) -> bool:
    return error.startswith(_CONFIG_ERRORS)


def _unresolved(conn: dict) -> list[str]:
    return sorted(set(_ENV_REF.findall(json.dumps(conn, ensure_ascii=False))))


def _normalize(spec: dict) -> dict:
    """설정 축약형을 어댑터가 받는 형태로 채운다. url→streamable_http, command→stdio 이며, 널리 쓰이는 `"command": "npx -y pkg url"` 한 줄 표기는 command 와 args 로 쪼갠다(어댑터가 stdio 에 args 를 요구한다)."""
    spec = dict(spec)
    if "transport" not in spec:
        if "url" in spec:
            spec["transport"] = "streamable_http"
        elif "command" in spec:
            spec["transport"] = "stdio"
    if spec.get("transport") == "stdio" and isinstance(spec.get("command"), str) and not spec.get("args"):
        parts = shlex.split(spec["command"])
        if len(parts) > 1:
            spec["command"], spec["args"] = parts[0], parts[1:]
        spec.setdefault("args", [])
    return spec


def _global_dir() -> Path | None:
    """전역 MCP 폴더 ~/.koda/mcps. .env 탐색과 같은 위치를 쓴다."""
    home = koda_home()
    return home / "mcps" if home else None


def mcp_dirs(workspace: str | Path, mcps_dir: str | None = None) -> list[Path]:
    """로드 순서: 전역(~/.koda/mcps) → 프로젝트(<workspace>/mcps 또는 --mcps-dir). 같은 서버명은 뒤(프로젝트)가 이긴다."""
    project = Path(mcps_dir).resolve() if mcps_dir else Path(workspace).resolve() / "mcps"        # its own name even where it is a link: who has to agree to it depends on where it stands
    g = _global_dir()
    return [g, project] if g and g.resolve() != project.resolve() else [project]


def load_mcp_configs(dirs) -> dict:
    """폴더들의 *.json|*.yaml 을 순서대로 읽어 {서버명: connection} 으로 병합한다. 단일 경로도 받는다."""
    if isinstance(dirs, (str, Path)):
        dirs = [dirs]
    conns: dict = {}
    for d in dirs:
        for name, spec in _read_dir(Path(d))[0].items():
            conns[name] = _normalize({**conns.get(name, {}), **spec})
    return conns


def _config_files(d: Path) -> list[Path]:
    return [f for kind in ("*.json", "*.yaml", "*.yml") for f in sorted(d.glob(kind))]


def read_servers(path: Path) -> dict:
    """{name: definition} as the file has them. An exception with the reason when it has none."""
    if path.suffix not in (".json", ".yaml", ".yml"):
        return {}
    if not path.is_file():
        raise ValueError("파일이 아니다")         # whoever opens a pipe waits without end
    text = path.read_text(encoding="utf-8")
    if path.suffix == ".json":
        data = json.loads(text)
    else:
        import yaml  # yaml 파일을 쓸 때만 필요(선택적)
        data = yaml.safe_load(text)
    if not isinstance(data, dict) or not (data.get("mcpServers") or {}):
        raise ValueError("mcpServers 항목이 없다")
    if not isinstance(data["mcpServers"], dict):
        raise ValueError('mcpServers 는 {"서버 이름": {…}} 꼴이어야 한다')
    return data["mcpServers"]


def definitions_in(d: Path) -> dict[str, dict]:
    """{name: definition} of all files in a folder, as they stand there."""
    found: dict[str, dict] = {}
    for f in _config_files(d):
        try:
            found |= {str(name): {**found.get(str(name), {}), **spec} for name, spec in read_servers(f).items() if isinstance(spec, dict)}
        except Exception:
            continue
    return found


def _read_dir(d: Path) -> tuple[dict, dict]:
    """(서버 설정, 읽지 못한 파일이나 서버와 그 이유). 깨진 파일을 조용히 버리면 쉼표 하나에 서버가 사라져도 아무 표시가 없다(#78). One odd entry leaves the others alone."""
    if not d.is_dir():
        return {}, {}
    values = _env_values()
    conns: dict = {}
    broken: dict[str, str] = {}
    for f in _config_files(d):
        try:
            servers = read_servers(f)
        except Exception as e:
            broken[f.name] = f"형식 오류: {e if type(e) is ValueError else f'{type(e).__name__}: {e}'}"[:160]
            continue
        for name, spec in servers.items():
            if tame(str(name)) != name:
                broken[tame(str(name))] = f"형식 오류: {f.name} 의 이 서버 이름에 쓸 수 없는 문자가 있다"
                continue
            broken.pop(name, None)
            try:
                # 같은 이름이면 뒤(프로젝트)가 키 단위로 덮는다. enabled 한 줄만 둔 오버라이드가 url·command 를 잃지 않게 한다.
                conns[name] = _normalize({**conns.get(name, {}), **_expand(spec, values)})
            except (TypeError, ValueError) as e:        # not an object, or a command with a quote that is not closed
                broken[name] = f"형식 오류: {f.name} 의 이 서버 설정을 읽지 못했다({e})"
    return conns, broken


def config_path(name: str, scope: str = "user", workspace: str | Path = ".", mcps_dir: str | None = None) -> Path:
    """서버 설정 파일 경로. 파일명은 서버명으로 고정해 목록과 파일이 어긋나지 않게 한다. A name such as io.github.acme/tickets must not lead into a folder below, where nobody looks."""
    dirs = mcp_dirs(workspace, mcps_dir)
    base = dirs[0] if scope == "user" and len(dirs) > 1 else dirs[-1]
    return base / f"{_file_name(name)}.json"


def _file_name(name: str) -> str:
    return re.sub(r"[^\w.@-]+", "-", name)


def find_config(name: str, workspace: str | Path = ".", mcps_dir: str | None = None) -> Path | None:
    """이 서버를 정의한 파일. 프로젝트가 전역을 덮으므로 뒤에서부터 찾는다."""
    for d in reversed(mcp_dirs(workspace, mcps_dir)):
        for f in _config_files(Path(d)):
            try:
                if name in read_servers(f):
                    return f
            except Exception:
                continue
    return None


def write_config(path: Path, name: str, spec: dict) -> Path:
    """서버 하나를 파일에 기록한다. 기존 파일이 있으면 그 서버 항목만 갈아 끼운다."""
    data = {}
    if path.is_file():
        try:
            data = json.loads(path.read_text(encoding="utf-8")) or {}
        except ValueError:
            data = {}
    servers = data.get("mcpServers") or {}
    servers[name] = spec
    data["mcpServers"] = servers
    path.parent.mkdir(parents=True, exist_ok=True)
    with trust.by_the_user(path.parent.parent):
        path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        path.chmod(0o600)       # headers and variables with keys
    return path


def set_enabled(path: Path, name: str, on: bool) -> Path:
    """Switches a server on or off for good, in the file that defines it."""
    if path.suffix == ".json":
        return write_config(path, name, {**read_servers(path)[name], "enabled": on})
    return write_config(path.with_name(f"{_file_name(name)}.json"), name, {"enabled": on})          # beside a YAML file, whose comments koda would lose


def remove_config(name: str, workspace: str | Path = ".", mcps_dir: str | None = None) -> Path | None:
    """서버 항목을 지운다. 파일에 남는 서버가 없으면 파일도 지운다. 정의를 못 찾으면 None."""
    path = find_config(name, workspace, mcps_dir)
    if path is None:
        return None
    if path.suffix != ".json" and len(read_servers(path)) > 1:
        raise ValueError(f"YAML 파일은 koda 가 고치지 않는다. 이 파일에서 직접 지워라: {path}")       # its comments would be lost
    servers = read_servers(path)
    switch = servers.pop(name).keys() <= {"enabled"}
    with trust.by_the_user(path.parent.parent):
        if servers:
            path.write_text(json.dumps({"mcpServers": servers}, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        else:
            path.unlink()
    return remove_config(name, workspace, mcps_dir) or path if switch else path        # a file that only switches the server off here does not hold it


@dataclass(eq=False)       # two servers with the same fields are still two, each with a process of its own
class McpServer:
    """설정 파일에서 읽은 서버 하나와 연결 결과. enabled 는 세션 안에서만 유지되는 사용자 토글이다."""

    name: str
    source: str            # "전역" | "프로젝트"
    conn: dict = field(repr=False)      # can hold keys
    tools: list = field(default_factory=list)
    error: str = ""
    enabled: bool = True   # 설정 파일의 enabled(영구) 를 시작값으로 받고, /mcp 토글이 세션 안에서 바꾼다
    saved: bool = True     # enabled as the settings file has it
    ended: int = 0         # how often it has ended by itself
    _stop: asyncio.Event | None = field(default=None, repr=False)   # 세션을 붙든 태스크의 종료 신호
    _task: asyncio.Task | None = field(default=None, repr=False)
    _session: object = field(default=None, repr=False)
    _calls: dict = field(default_factory=dict, repr=False)          # tool name: its coroutine in the session that is open now
    _reopened: bool = field(default=False, repr=False)              # after it ended by itself, and no call has gone well since
    _again: float = field(default=0.0, repr=False)                  # when a call may try to open it again
    _cause: BaseException | None = field(default=None, repr=False)  # why the last session ended

    @property
    def transport(self) -> str:
        return {"streamable_http": "http", "stdio": "stdio"}.get(self.conn.get("transport", ""), self.conn.get("transport", "?"))

    @property
    def target(self) -> str:
        """표시용 대상. http 는 URL, stdio 는 명령줄. URL 쿼리에 실린 키 값은 가린다."""
        if self.conn.get("url"):
            return tame(_SECRET_PARAM.sub(r"\1***", str(self.conn["url"])))
        return tame(redact(" ".join([str(self.conn.get("command", "")), *map(str, self.conn.get("args") or [])]).strip())[0])

    @property
    def active_tools(self) -> list:
        return self.tools if self.enabled else []


def mcp_servers(dirs, cwd: str | Path | None = None) -> list[McpServer]:
    """폴더들을 순서대로 읽어 서버 목록을 만든다. 같은 이름은 뒤(프로젝트)가 키 단위로 덮으므로 enabled 한 줄짜리 오버라이드도 정의를 잃지 않는다. stdio 서버의 작업 디렉터리는 설정에 없으면 cwd(워크스페이스)로 둔다."""
    if isinstance(dirs, (str, Path)):
        dirs = [dirs]
    _patch_stdio_errlog()
    g = _global_dir()
    merged: dict[str, dict] = {}
    sources: dict[str, str] = {}
    broken: dict[str, tuple[str, str]] = {}
    for d in dirs:
        d = Path(d)
        source = "전역" if g and d.resolve() == g.resolve() else "프로젝트"
        conns, bad = _read_dir(d)
        if source == "프로젝트" and d.name == "mcps" and (cwd is None or d.parent == Path(cwd).resolve()) and not trust.answer(d.parent):       # starting a server runs whatever its definition names, and it can have come with the repository. One the user has named with --mcps-dir has not
            asked = [name for name, spec in conns.items() if spec != {"enabled": False}]
            bad |= dict.fromkeys(asked, "허용 필요: 이 폴더가 정한 서버라 묻기 전에는 시작하지 않는다. 터미널에서 `koda trust` 로 보고 허용한다")
            conns = {name: spec for name, spec in conns.items() if name not in asked}
        for name, spec in conns.items():
            try:
                merged[name] = _normalize({**({} if spec.get("url") or spec.get("command") else merged.get(name, {})), **spec})        # a new address must not get the headers and keys of the old one
            except ValueError as e:
                bad[name] = f"형식 오류: {source} 설정과 합친 명령을 읽지 못했다({e})"
            if spec.get("url") or spec.get("command"):
                sources[name] = source      # 정의(url·command)를 준 곳이 출처다. enabled 만 덮은 파일은 출처가 아니다
                broken.pop(name, None)
            sources.setdefault(name, source)
        # 읽지 못한 파일은 파일명 그대로 항목에 올린다 — 서버명을 알 수 없으니 고칠 파일을 가리킨다.
        # 서버명과 겹치지 않도록 확장자를 포함한 파일명을 쓴다. A server that cannot be read stands under its own name, in place of one that a folder before has defined: what the user wants of it is unknown.
        for fname, why in bad.items():
            broken[fname] = (source, why)
    servers: dict[str, McpServer] = {}
    for name, conn in merged.items():
        if cwd and conn.get("transport") == "stdio" and not conn.get("cwd"):
            conn = {**conn, "cwd": str(cwd)}   # 서버가 koda 의 CWD 가 아니라 워크스페이스에서 파일을 쓰게 한다
        # enabled 는 koda 설정이지 어댑터 인자가 아니다. 서버 상태로 옮기고 conn 에서는 뺀다.
        conn = dict(conn)
        enabled = bool(conn.pop("enabled", True))
        missing = _unresolved(conn)
        error = f"환경변수 미설정: {', '.join(missing)}" if missing else ""
        servers[name] = McpServer(name, sources[name], conn, error=error, enabled=enabled, saved=enabled)
    for name, (source, why) in broken.items():
        servers[name] = McpServer(name, source, {}, error=why)
    return list(servers.values())


class _Host:
    """MCP 세션을 붙들어 두는 전용 이벤트 루프 스레드. koda 는 턴마다 asyncio.run 을 새로 돌리므로 세션은 여기서 열어 두고 도구 호출만 넘겨 받는다. Playwright 처럼 서버 프로세스에 상태(열린 페이지)를 두는 서버가 호출 사이에 초기화되지 않게 한다."""

    def __init__(self) -> None:
        self._loop: asyncio.AbstractEventLoop | None = None
        self._lock = threading.Lock()
        self.servers: list[McpServer] = []
        self.sessions: set[asyncio.Task] = set()    # also those that are still being opened or closed
        self._locks: dict[str, asyncio.Lock] = {}   # 서버별 연결·해제 직렬화 (host 루프에서만 만든다)

    def lock(self, server: McpServer) -> asyncio.Lock:
        return self._locks.setdefault(server.name, asyncio.Lock())

    @property
    def loop(self) -> asyncio.AbstractEventLoop:
        with self._lock:
            if self._loop is None:
                self._loop = asyncio.new_event_loop()
                threading.Thread(target=self._loop.run_forever, name="koda-mcp", daemon=True).start()
                atexit.register(self.close_all)
        return self._loop

    async def run(self, coro):
        """다른 루프에서 host 루프의 코루틴을 기다린다."""
        return await asyncio.wrap_future(asyncio.run_coroutine_threadsafe(coro, self.loop))

    def close_all(self) -> None:
        """Ends all sessions, so that no server process outlives koda. Nobody waits any more for one that is still being opened, and a server that does not answer gets no more than the time to end."""
        if self._loop is None:
            return

        async def close() -> None:
            opening = self.sessions - {s._task for s in self.servers}
            for task in opening:
                if not task.cancelling():       # a second cancel would interrupt the orderly end of the server process
                    task.cancel()
            await asyncio.gather(*opening, *(_close(s, force=True) for s in self.servers), return_exceptions=True)

        try:
            asyncio.run_coroutine_threadsafe(close(), self._loop).result(timeout=5)
        except Exception:
            pass


_host = _Host()


class ServerGone(RuntimeError):
    """The MCP server behind a tool has ended or is switched off."""


def _hop(server: McpServer, tool):
    """도구 코루틴을 host 루프로 넘긴다. 세션 스트림이 그 루프에 묶여 있어 턴의 루프에서 직접 기다리면 안 된다. A turn keeps its tools while the server may be opened anew, so the session is looked up at every call."""
    name = tool.name

    async def call(**kw):
        return await _host.run(_call(server, name, kw))

    tool.coroutine = call
    return tool


async def _finish(coro):
    """Goes on to the end when the turn is stopped meanwhile. A server that is half open would be of no use to the next one."""
    task = asyncio.ensure_future(coro)
    _host.sessions.add(task)
    task.add_done_callback(_host.sessions.discard)
    return await asyncio.shield(task)


async def _wake(server: McpServer) -> None:
    """A server that is gone gets another chance with the next call, but not more often than once in a while: a network comes back, and a program that crashes at every start must not be started all the time."""
    async with _host.lock(server):          # also waits for one that is being opened
        if server._task is None and server.enabled and not is_config_error(server.error) and time.monotonic() >= server._again:
            try:
                await _open_unlocked(server, _CONNECT_S)
                server.error = ""
            except Exception as e:
                server.error, server._again = f"다시 연결하지 못함: {_describe(e)}", time.monotonic() + _AGAIN_S


async def _call(server: McpServer, name: str, args: dict):
    """A call in the session that is open now. When the server turns out to have ended, this one call fails and says so, and the server is opened again for the next: what it held is lost and how far the call came is unknown, so only the agent can decide what to repeat."""
    if server._task is None:
        await _finish(_wake(server))
    task, run = server._task, server._calls.get(name)
    if run is None:
        why = server.error or ("꺼져 있다" if task is None else "다시 뜬 뒤로 이 도구가 없다")
        later = "" if not server.enabled or is_config_error(server.error) or task is not None else f" 이 서버는 {_AGAIN_S}초쯤 뒤에 도구를 부르면 다시 연결해 본다."
        raise ServerGone(f"MCP 서버 '{server.name}' 의 도구를 지금은 쓸 수 없다({why}). 이 서버 없이 이어서 하라.{later}")
    try:
        result = await _answer(task, run(**args))
    except Exception as e:
        if not _has_ended(e):
            raise
        raise ServerGone(await _finish(_open_again(server, task))) from e
    server._reopened = False
    return result


async def _answer(task: asyncio.Task, request):
    """What the server answers. An HTTP session that breaks off never tells those who wait for an answer, so its end is watched too."""
    asked = asyncio.ensure_future(request)
    try:
        await asyncio.wait({asked, task}, return_when=asyncio.FIRST_COMPLETED)
        if not asked.done():
            raise ConnectionError("Connection closed")
        return asked.result()
    finally:
        asked.cancel()


def _has_ended(e: BaseException) -> bool:
    """Whether an error of a call means that the whole session is over: a process that is gone, a connection that broke, or an HTTP server that was started anew and does not know the session."""
    return type(e).__name__ in ("ClosedResourceError", "BrokenResourceError", "EndOfStream") or str(e) in ("Connection closed", "Session terminated")


async def _open_again(server: McpServer, task: asyncio.Task) -> str:
    """After a server has ended by itself: what the agent is told. The first of several calls that find out opens it again. One that ends again before any call has gone well stays closed, or a broken server would be started for ever."""
    refused = ""
    async with _host.lock(server):
        if server._task is task:
            await _close_unlocked(server)           # only then has it said why
            refused = _http_trouble(server._cause)      # a refusal or a moment without a network. The session is over all the same
            server.ended += not refused
            why = "다시 띄운 뒤에도 스스로 끝남"
            if refused or not server._reopened:
                server._reopened = not refused
                try:
                    await _open_unlocked(server, _CONNECT_S)
                    server.error = ""
                    why = ""
                except Exception as e:
                    why = f"스스로 끝난 뒤 다시 띄우지 못함: {_describe(e)}"
            if why:
                await _close_unlocked(server)
                server.error, server._again = why, time.monotonic() + _AGAIN_S
    if refused and server._task:
        return f"MCP 서버 '{server.name}' 에 보낸 이 호출이 실패했다({refused}). 바로 되풀이하지 말고, 인자를 확인하거나 다른 일을 먼저 한 뒤 다시 하라. 서버에 새로 연결했으니 열어 둔 페이지나 로그인은 없어졌을 수 있다."
    if server._task is None:
        return f"MCP 서버 '{server.name}' 이(가) 끝나 이 호출은 답을 받지 못했다({server.error or '꺼져 있다'}). 지금은 이 서버 없이 이어서 하라."
    return (f"MCP 서버 '{server.name}' 이(가) 끝나 이 호출은 답을 받지 못했다. 서버를 다시 띄웠으니 도구는 계속 쓸 수 있다. "
            "서버가 들고 있던 것(열어 둔 페이지, 로그인, 연결)은 없어졌고 이 호출이 어디까지 됐는지는 모른다. 지금 상태부터 확인하고 필요한 것을 다시 하라.")


def _root(e: BaseException | None) -> BaseException | None:
    """anyio's groups hold the error that began it all."""
    while isinstance(e, BaseExceptionGroup) and e.exceptions:
        e = e.exceptions[0]
    return e


def _http_trouble(e: BaseException | None) -> str:
    """What went wrong with one request to a server that may well be there. "" for anything else."""
    e = _root(e)
    if type(e).__module__.partition(".")[0] not in ("httpx", "httpcore"):
        return ""
    response = getattr(e, "response", None)
    return f"{response.status_code} {response.reason_phrase}".strip() if getattr(response, "status_code", None) else _describe(e)


async def _serve(server: McpServer, ready: asyncio.Future, stop: asyncio.Event, timeout: float) -> None:
    """세션을 열고 stop 까지 붙든다. anyio cancel scope 는 연 태스크에서 닫아야 하므로 열기와 닫기가 한 태스크에 있다."""
    from langchain_mcp_adapters.client import MultiServerMCPClient
    from langchain_mcp_adapters.tools import load_mcp_tools as adapter_tools
    from mcp.shared.message import SessionMessage
    from mcp.types import JSONRPCMessage

    opened = []

    async def unreadable(message) -> None:
        """The library drops an answer in which a text was cut in the middle of an emoji, as slice() in JavaScript does it, and its call would wait until the time is over. Any other line that is no message, such as a log on stdout, stays dropped."""
        try:
            await opened[0]._handle_response(SessionMessage(JSONRPCMessage.model_validate(_sendable(json.loads(message.errors()[0]["input"])))))
        except Exception:
            pass

    limits = {"read_timeout_seconds": _ANSWER_S, "message_handler": unreadable, **(server.conn.get("session_kwargs") or {})}
    if isinstance(seconds := limits["read_timeout_seconds"], (int, float)):     # all that a settings file can say
        limits["read_timeout_seconds"] = timedelta(seconds=seconds)
    server._cause = None
    try:
        async with MultiServerMCPClient({server.name: {**server.conn, "session_kwargs": limits}}).session(server.name) as session:
            opened.append(session)
            ready.set_result((session, await asyncio.wait_for(adapter_tools(session, server_name=server.name), timeout)))
            await stop.wait()
    except BaseException as e:
        server._cause = e
        if not ready.done():
            ready.set_exception(e if isinstance(e, Exception) else RuntimeError(type(e).__name__))
            ready.exception()       # after a timeout nobody asks for it any more, and asyncio would say so on the terminal


async def _open(server: McpServer, timeout: float) -> None:
    """세션을 (다시) 열고 server.tools 를 채운다. 같은 서버의 열기·닫기는 락으로 순서를 지킨다."""
    if is_config_error(server.error):
        return   # 설정이 완성되지 않은 서버는 연결을 시도하지 않는다
    async with _host.lock(server):
        await _open_unlocked(server, timeout)


async def _open_unlocked(server: McpServer, timeout: float) -> None:
    await _close_unlocked(server)
    loop = asyncio.get_running_loop()
    ready, stop = loop.create_future(), asyncio.Event()
    task = loop.create_task(_serve(server, ready, stop, timeout))
    _host.sessions.add(task)
    task.add_done_callback(_host.sessions.discard)
    try:
        server._session, tools = await asyncio.wait_for(asyncio.shield(ready), timeout)
    except BaseException:
        stop.set()
        task.cancel()
        raise
    server._calls = {t.name: t.coroutine for t in tools}
    server.tools = [_hop(server, t) for t in tools]
    server._stop, server._task = stop, task
    if server not in _host.servers:
        _host.servers.append(server)


async def _close(server: McpServer, force: bool = False) -> None:
    """해제. 락을 기다리는 사이 사용자가 다시 켰으면(enabled) 닫지 않는다. 열기·닫기 워커가 겹쳐 들어와도 마지막 의도가 남는다."""
    async with _host.lock(server):
        if server.enabled and not force:
            return
        await _close_unlocked(server)
        server.tools = []


async def _close_unlocked(server: McpServer) -> None:
    stop, task = server._stop, server._task
    server._stop = server._task = server._session = None
    server._calls = {}          # its tools stay in the list: one that has ended by itself is opened again by the next call
    if stop is not None:
        stop.set()
    if task is not None:
        try:
            await asyncio.wait_for(task, 5)
        except Exception:
            pass
    if server in _host.servers:
        _host.servers.remove(server)


def _describe(e: BaseException) -> str:
    """ExceptionGroup(anyio TaskGroup)은 안쪽 원인으로 풀어 보인다. An HTTP error names the URL, and the agent gets to read this too."""
    e = _root(e)
    return _SECRET_PARAM.sub(r"\1***", f"{type(e).__name__}: {e}")[:200]


async def connect_server(server: McpServer, timeout: float = _CONNECT_S) -> McpServer:
    """서버 하나에 붙어 세션을 열어 두고 도구 목록을 받는다. 실패는 error 에 남기고 예외를 내지 않는다."""
    if is_config_error(server.error):
        return server   # 연결로 해소되지 않는다. 시도하면 아래 성공 경로가 error 를 지운다.
    try:
        import langchain_mcp_adapters  # noqa: F401  선택적 의존성 확인
    except ImportError as e:
        raise RuntimeError("MCP 도구를 쓰려면 `uv add langchain-mcp-adapters` 가 필요합니다.") from e
    try:
        await _host.run(_open(server, timeout))
        server.error, server._reopened, server._again = "", False, 0.0
    except Exception as e:  # 서버 하나가 죽어도 나머지는 계속
        server.error, server.tools = _describe(e), []
    return server


async def disconnect_server(server: McpServer) -> McpServer:
    """세션을 닫는다(stdio 면 서버 프로세스도 끝난다). /mcp 에서 끌 때 쓴다."""
    await _host.run(_close(server))
    return server


async def check_server(server: McpServer) -> None:
    """Asks a connected server whether it is still there. One that has ended is opened again, as after a failed call; one that is busy or does not know the question is there."""
    if (task := server._task) is None:
        return

    async def ask() -> None:
        try:
            await asyncio.wait_for(_answer(task, server._session.send_ping()), _PING_S)
        except Exception as e:
            if _has_ended(e):
                await _finish(_open_again(server, task))

    await _host.run(ask())


def close_mcp() -> None:
    """열어 둔 MCP 세션을 모두 닫는다. 프로세스가 끝나기 전(실행기 스레드가 살아 있을 때) 부른다."""
    _host.close_all()


async def connect_mcp(dirs, timeout: float = _CONNECT_S, cwd: str | Path | None = None, before=(), in_use: bool = False) -> list[McpServer]:
    """Connects every server of the settings, each with its own time limit; one that fails does not touch the others. /mcp and the status line show this list. before: the servers of the last call. Those with the same settings go on as they are, and the others are closed. in_use: not yet, because a turn is at work and may hold their tools; whoever calls closes them later."""
    async def connect() -> list[McpServer]:
        have, servers = {s.name: s for s in before}, []
        for new in mcp_servers(dirs, cwd):
            old = have.get(new.name)
            servers.append(old if old and not new.error and (old.conn, old.saved) == (new.conn, new.saved) else new)
        await asyncio.gather(*(_close(s, force=True) for s in before if not in_use and (s not in servers or not s.enabled)),
                             *(connect_server(s, timeout) for s in servers if s.enabled and s._task is None))        # one that is switched off stays out of the prompt too
        return servers

    return await _host.run(connect())       # reading the settings imports the adapter, and that second must not stop the loop of a screen


async def load_mcp_tools(dirs, timeout: float = _CONNECT_S, on_log=None, cwd: str | Path | None = None) -> list:
    """MCP 설정 폴더(들)로 외부 도구를 로드한다. 서버별 격리 + 타임아웃 + graceful skip."""
    tools: list = []
    for s in await connect_mcp(dirs, timeout, cwd):
        tools += s.tools
        if on_log:
            why = s.error if is_config_error(s.error) else s.error.split(":")[0]        # the text of an HTTP error can hold a key
            on_log(f"MCP '{s.name}': 도구 {len(s.tools)}개" if not s.error else f"MCP '{s.name}' 로드 실패(건너뜀): {why}")
    return tools
