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
from .words import phrase, said

SCOPES = {"user": phrase("mcp.scope.user"), "project": phrase("mcp.scope.project")}


def _err(msg: str) -> None:
    sys.stderr.write(msg + "\n")


def _from_snippet(text: str, name: str) -> tuple[str, dict]:
    data = json.loads(text)
    servers = data.get("mcpServers", data) if isinstance(data, dict) else None
    if not servers or not isinstance(servers, dict) or not all(isinstance(spec, dict) for spec in servers.values()):
        raise ValueError(phrase("mcp.wrong.no_servers"))
    if len(servers) == 1:
        [(own, spec)] = servers.items()
        return name or own, spec
    if name not in servers:
        raise ValueError(phrase("mcp.wrong.several", servers=", ".join(servers)))
    return name, servers[name]


def spec_from_text(text: str, name: str = "") -> tuple[str, dict]:
    """(name, definition) of what the documentation of a server gives: a JSON snippet, an address or a command. ValueError with what is wrong."""
    if text.startswith("{"):
        return _from_snippet(text, name)
    if not name:
        raise ValueError(phrase("mcp.wrong.no_name"))
    if text.startswith(("http://", "https://")):
        return name, {"url": text}
    shlex.split(text)           # a quote that is not closed
    return name, {"command": text}


def _spec_from_args(args) -> tuple[str, dict]:
    """The same for the words of a command line. What follows `--` is a command."""
    if args.json:
        name, spec = _from_snippet(args.json, args.name or "")
    elif not args.name:
        raise ValueError(phrase("mcp.wrong.no_name_typed"))
    elif args.url:
        name, spec = args.name, {"url": args.url}
    elif args.command:
        name, spec = args.name, {"command": args.command[0], "args": args.command[1:]}
    else:
        raise ValueError(phrase("mcp.wrong.nothing_to_add"))
    for h in args.header or []:
        key, _, value = h.partition(":")
        if not value:
            raise ValueError(phrase("mcp.wrong.not_a_header", header=h))
        spec.setdefault("headers", {})[key.strip()] = value.strip()
    for e in args.env or []:
        key, _, value = e.partition("=")
        if not key:
            raise ValueError(phrase("mcp.wrong.not_a_variable", variable=e))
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
        _err(phrase("mcp.terminal.not_added", why=e))
        return 2
    if server:
        print(phrase("mcp.terminal.not_reached", error=server.error) if server.error else phrase("mcp.terminal.reached", n=len(server.tools)))
        if server.error and not args.force:
            _err(phrase("mcp.terminal.not_saved"))
            return 1
    path = config_path(name, args.scope, args.workspace, args.mcps_dir)
    try:
        write_config(path, name, spec)
    except ValueError as e:
        _err(phrase("mcp.terminal.not_saved_unreadable", path=path, error=e))
        return 1
    print(phrase("mcp.terminal.saved", server=name, path=path))
    return 0


def cmd_list(args) -> int:
    servers = mcp_servers(mcp_dirs(args.workspace, args.mcps_dir), cwd=args.workspace)
    if not servers:
        print(phrase("mcp.terminal.none"))
        return 0
    states = {name: phrase(f"mcp.state.{name}") for name in ("on", "off", "broken")}
    wide, scope = max(8, *map(len, states.values())), max(5, *map(len, SCOPES.values()))
    for s in servers:
        state = states["off" if not s.enabled else "broken" if s.error else "on"]
        print(f"{s.name:<18} {state:<{wide}} {SCOPES[s.scope]:<{scope}} {s.transport:<6} {s.target}" + (f"\n    {said(s.error)}" if s.error else ""))
    return 0


def cmd_remove(args) -> int:
    path = remove_config(args.name, args.workspace, args.mcps_dir)
    if path is None:
        _err(phrase("mcp.terminal.unknown", server=args.name))
        return 1
    print(phrase("mcp.terminal.removed", server=args.name, path=path))
    return 0


def _set_enabled(args, enabled: bool) -> int:
    path = find_config(args.name, args.workspace, args.mcps_dir)
    if path is None:
        _err(phrase("mcp.terminal.unknown", server=args.name))
        return 1
    try:
        if args.here:       # one line on top of the definition, which stays where it is
            path = write_config(config_path(args.name, "project", args.workspace, args.mcps_dir), args.name, {"enabled": enabled})
        else:
            set_enabled(path, args.name, enabled)
    except ValueError as e:
        _err(phrase("mcp.terminal.not_changed", error=e))
        return 1
    print(phrase("mcp.terminal.turned_on" if enabled else "mcp.terminal.turned_off", server=args.name, path=path))
    return 0


def cmd_enable(args) -> int:
    return _set_enabled(args, True)


def cmd_disable(args) -> int:
    return _set_enabled(args, False)


def register(sub) -> None:
    """`koda mcp ...` 서브커맨드 등록. 문법은 claude·codex 와 맞춰 문서의 명령을 그대로 옮길 수 있게 한다."""
    p = sub.add_parser("mcp", help=phrase("help.command.mcp"))
    ops = p.add_subparsers(dest="mcp_cmd", required=True)

    def common(sp):
        sp.add_argument("--workspace", default=argparse.SUPPRESS)        # as given in front of `mcp`, see cli.main
        sp.add_argument("--mcps-dir", default=argparse.SUPPRESS)
        return sp

    a = common(ops.add_parser("add", help=phrase("help.mcp.add")))
    a.add_argument("name", nargs="?", help=phrase("help.mcp.option.name"))
    a.add_argument("--url", help=phrase("help.mcp.option.url"))
    a.add_argument("--json", help=phrase("help.mcp.option.json"))
    a.add_argument("--header", action="append", metavar=phrase("help.mcp.option.header_form"), help=phrase("help.mcp.option.header"))
    a.add_argument("--env", action="append", metavar="KEY=VALUE", help=phrase("help.mcp.option.env"))
    a.add_argument("--scope", choices=("user", "project"), default="user", help=phrase("help.mcp.option.scope"))
    a.add_argument("--no-probe", action="store_true", help=phrase("help.mcp.option.no_probe"))
    a.add_argument("--force", action="store_true", help=phrase("help.mcp.option.force"))
    a.add_argument("--timeout", type=float, metavar=phrase("help.mcp.option.timeout_form"), help=phrase("help.mcp.option.timeout"))
    # stdio 명령은 `--` 뒤 전부다. 위치인자로 두면 name 과 서로 먹으므로 main() 이 argv 에서 잘라 넣는다.
    a.set_defaults(func=cmd_add, command=[])

    common(ops.add_parser("list", help=phrase("help.mcp.list"))).set_defaults(func=cmd_list)

    r = common(ops.add_parser("remove", help=phrase("help.mcp.remove")))
    r.add_argument("name")
    r.set_defaults(func=cmd_remove)

    for op, fn, help_text in (("enable", cmd_enable, phrase("help.mcp.enable")), ("disable", cmd_disable, phrase("help.mcp.disable"))):
        sp = common(ops.add_parser(op, help=help_text))
        sp.add_argument("name")
        sp.add_argument("--here", action="store_true", help=phrase("help.mcp.option.here"))
        sp.set_defaults(func=fn)
