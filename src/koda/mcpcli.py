"""`koda mcp`: the servers of the settings, from the command line."""
from __future__ import annotations

import argparse
import asyncio
import json
import shlex
import sys

from .mcp import (
    McpServer,
    close_mcp,
    config_path,
    connect_server,
    filled,
    find_config,
    mcp_dirs,
    mcp_servers,
    remove_config,
    server_of,
    set_enabled,
    write_config,
)

SCOPES = {"user": "전역", "project": "프로젝트"}


def _err(msg: str) -> None:
    sys.stderr.write(msg + "\n")


def _from_snippet(text: str, name: str) -> tuple[str, dict]:
    data = json.loads(text)
    servers = data.get("mcpServers", data) if isinstance(data, dict) else None
    if not servers or not isinstance(servers, dict) or not all(isinstance(spec, dict) for spec in servers.values()):
        raise ValueError("mcpServers 항목이 없다")
    if len(servers) == 1:
        [(own, spec)] = servers.items()
        return name or own, spec
    if name not in servers:
        raise ValueError(f"서버가 여럿이다. 이름으로 하나를 골라야 한다: {', '.join(servers)}")
    return name, servers[name]


def spec_from_text(text: str, name: str = "") -> tuple[str, dict]:
    """(name, definition) of what the documentation of a server gives: a JSON snippet, an address or a command. ValueError with what is wrong."""
    if text.startswith("{"):
        return _from_snippet(text, name)
    if not name:
        raise ValueError("서버의 이름이 필요하다")
    if text.startswith(("http://", "https://")):
        return name, {"url": text}
    shlex.split(text)           # a quote that is not closed
    return name, {"command": text}


def _spec_from_args(args) -> tuple[str, dict]:
    """The same for the words of a command line. What follows `--` is a command."""
    if args.json:
        name, spec = _from_snippet(args.json, args.name or "")
    elif not args.name:
        raise ValueError("서버의 이름이 필요하다: koda mcp add <이름> …")
    elif args.url:
        name, spec = args.name, {"url": args.url}
    elif args.command:
        name, spec = args.name, {"command": args.command[0], "args": args.command[1:]}
    else:
        raise ValueError("추가할 대상이 없다. --url, --json 또는 `-- <명령>` 중 하나를 준다")
    for h in args.header or []:
        key, _, value = h.partition(":")
        if not value:
            raise ValueError(f"헤더는 '이름: 값' 꼴이다: {h}")
        spec.setdefault("headers", {})[key.strip()] = value.strip()
    for e in args.env or []:
        key, _, value = e.partition("=")
        if not key:
            raise ValueError(f"환경변수는 KEY=VALUE 꼴이다: {e}")
        spec.setdefault("env", {})[key.strip()] = value
    if args.timeout:
        spec["startup_timeout"] = args.timeout
    return name, spec


def _probe(name: str, spec: dict, workspace: str) -> McpServer:
    """Connects a server once, before it is saved."""
    try:
        return asyncio.run(connect_server(server_of(name, filled(spec), workspace)))
    finally:
        close_mcp()


def cmd_add(args) -> int:
    try:
        name, spec = _spec_from_args(args)
        server = None if args.no_probe else _probe(name, spec, args.workspace)
    except ValueError as e:
        _err(f"추가하지 않았습니다: {e}")
        return 2
    if server:
        print(f"연결 확인: 실패 · {server.error}" if server.error else f"연결 확인: 성공 · 도구 {len(server.tools)}개")
        if server.error and not args.force:
            _err("저장하지 않았습니다. 그래도 저장하려면 --force 를 주세요.")
            return 1
    path = config_path(name, args.scope, args.workspace, args.mcps_dir)
    try:
        write_config(path, name, spec)
    except ValueError as e:
        _err(f"{path} 를 읽지 못해 저장하지 않았습니다: {e}")
        return 1
    print(f"저장됨: {name} → {path}")
    return 0


def cmd_list(args) -> int:
    servers = mcp_servers(mcp_dirs(args.workspace, args.mcps_dir), cwd=args.workspace)
    if not servers:
        print("등록된 MCP 서버가 없습니다. `koda mcp add --help` 를 보세요.")
        return 0
    for s in servers:
        state = "꺼짐" if not s.enabled else ("설정 오류" if s.error else "켜짐")
        print(f"{s.name:<18} {state:<8} {SCOPES[s.scope]:<5} {s.transport:<6} {s.target}" + (f"\n    {s.error}" if s.error else ""))
    return 0


def cmd_remove(args) -> int:
    path = remove_config(args.name, args.workspace, args.mcps_dir)
    if path is None:
        _err(f"등록되지 않은 서버입니다: {args.name}")
        return 1
    print(f"삭제됨: {args.name} ({path})")
    return 0


def _set_enabled(args, enabled: bool) -> int:
    path = find_config(args.name, args.workspace, args.mcps_dir)
    if path is None:
        _err(f"등록되지 않은 서버입니다: {args.name}")
        return 1
    try:
        if args.here:       # one line on top of the definition, which stays where it is
            path = write_config(config_path(args.name, "project", args.workspace, args.mcps_dir), args.name, {"enabled": enabled})
        else:
            set_enabled(path, args.name, enabled)
    except ValueError as e:
        _err(f"설정 파일을 읽지 못해 바꾸지 않았습니다: {e}")
        return 1
    print(f"{'켬' if enabled else '끔'}: {args.name} ({path})")
    return 0


def cmd_enable(args) -> int:
    return _set_enabled(args, True)


def cmd_disable(args) -> int:
    return _set_enabled(args, False)


def register(sub) -> None:
    """`koda mcp ...` 서브커맨드 등록. 문법은 claude·codex 와 맞춰 문서의 명령을 그대로 옮길 수 있게 한다."""
    p = sub.add_parser("mcp", help="MCP 서버 등록·삭제·확인")
    ops = p.add_subparsers(dest="mcp_cmd", required=True)

    def common(sp):
        sp.add_argument("--workspace", default=argparse.SUPPRESS)        # as given in front of `mcp`, see cli.main
        sp.add_argument("--mcps-dir", default=argparse.SUPPRESS)
        return sp

    a = common(ops.add_parser("add", help="서버 추가 (이름과 --url / --json / `-- <명령>`)"))
    a.add_argument("name", nargs="?", help="서버 이름 (--json 에는 이미 들어 있다)")
    a.add_argument("--url", help="원격 MCP URL")
    a.add_argument("--json", help='설정 스니펫 통째로: \'{"mcpServers":{...}}\'')
    a.add_argument("--header", action="append", metavar="'이름: 값'", help="원격 서버 헤더 (반복 가능)")
    a.add_argument("--env", action="append", metavar="KEY=VALUE", help="stdio 서버 환경변수 (반복 가능)")
    a.add_argument("--scope", choices=("user", "project"), default="user", help="user=~/.koda/mcps (기본), project=<workspace>/mcps")
    a.add_argument("--no-probe", action="store_true", help="저장 전 연결 확인 생략")
    a.add_argument("--force", action="store_true", help="연결 확인에 실패해도 저장")
    a.add_argument("--timeout", type=float, metavar="초", help="서버가 준비될 때까지 기다릴 시간. 설정에 startup_timeout 으로 남는다")
    # stdio 명령은 `--` 뒤 전부다. 위치인자로 두면 name 과 서로 먹으므로 main() 이 argv 에서 잘라 넣는다.
    a.set_defaults(func=cmd_add, command=[])

    common(ops.add_parser("list", help="등록된 서버 보기")).set_defaults(func=cmd_list)

    r = common(ops.add_parser("remove", help="서버 삭제"))
    r.add_argument("name")
    r.set_defaults(func=cmd_remove)

    for op, fn, help_text in (("enable", cmd_enable, "서버 켜기"), ("disable", cmd_disable, "서버 끄기")):
        sp = common(ops.add_parser(op, help=help_text))
        sp.add_argument("name")
        sp.add_argument("--here", action="store_true", help="이 워크스페이스에서만 적용")
        sp.set_defaults(func=fn)
