"""`koda mcp`: the servers of the settings, from the command line."""
from __future__ import annotations

import argparse
import asyncio
import json
import shlex
from contextlib import suppress

from .cli import _err, _say
from .mcp import (
    McpServer,
    child_log_path,
    close_mcp,
    config_path,
    connect_server,
    definitions_in,
    filled,
    find_config,
    last_words,
    mcp_dirs,
    mcp_servers,
    remove_config,
    server_of,
    set_enabled,
    write_config,
)
from .words import phrase, said

SCOPES = {"user": phrase("mcp.scope.user"), "project": phrase("mcp.scope.project")}


def _from_snippet(text: str, name: str) -> tuple[str, dict]:
    try:
        data = json.loads(text)
    except ValueError as e:
        raise ValueError(phrase("setting.no_json", error=e)) from None
    servers = data.get("mcpServers", data) if isinstance(data, dict) else None
    if not servers or not isinstance(servers, dict) or not all(isinstance(spec, dict) for spec in servers.values()):
        raise ValueError(phrase("mcp.wrong.no_servers"))
    if len(servers) > 1 and name not in servers:
        raise ValueError(phrase("mcp.wrong.several", servers=", ".join(servers)))
    own = name if len(servers) > 1 else next(iter(servers))
    filled(servers[own], {})        # a value of another kind than it has to be
    return name or own, servers[own]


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
    elif any(args.command):
        name, spec = args.name, {"command": args.command[0], "args": args.command[1:]}
    else:
        raise ValueError(phrase("mcp.wrong.nothing_to_add"))
    for h in args.header or []:
        key, _, value = h.partition(":")
        if not value:
            raise ValueError(phrase("mcp.wrong.not_a_header", header=h))
        spec["headers"] = {**(spec.get("headers") or {}), key.strip(): value.strip()}
    for e in args.env or []:
        key, given, value = e.partition("=")
        if not (key and given):
            raise ValueError(phrase("mcp.wrong.not_a_variable", variable=e))
        spec["env"] = {**(spec.get("env") or {}), key.strip(): value}
    if args.timeout is not None:
        spec["startup_timeout"] = args.timeout
    filled(spec, {})          # --no-probe still has to produce a usable definition
    return name, spec


def _probe(name: str, spec: dict, workspace: str) -> tuple[McpServer, str]:
    """(the server, connected once before it is saved, what its program has said when it could not be)."""
    server = server_of(name, filled(spec), workspace)
    server.log = child_log_path(workspace).with_name("mcp-add.log")          # not the one into which the servers of another koda write
    with suppress(OSError):
        server.log.unlink()
    try:
        asyncio.run(connect_server(server))
    finally:
        close_mcp()
    heard = last_words(spec, server.log) if server.error else []
    return server, "\n".join([phrase("mcp.terminal.last_words", path=server.log), *(f"  {line}" for line in heard)]) if heard else ""


def cmd_add(args) -> int:
    try:
        name, spec = _spec_from_args(args)
        server, heard = (None, "") if args.no_probe else _probe(name, spec, args.workspace)
    except ValueError as e:
        _err(phrase("mcp.terminal.not_added", why=e))
        return 2
    if server:
        _say((phrase("mcp.terminal.not_reached", error=server.error) if server.error else phrase("mcp.terminal.reached", n=len(server.tools))) + "\n")
        if heard:
            _err(heard)
        if server.left_out:
            _err(phrase("mcp.left_out", server=name, tools=", ".join(server.left_out)))
        if server.error and not args.force:
            _err(phrase("mcp.terminal.not_saved"))
            return 1
    path = config_path(name, args.scope, args.workspace, args.mcps_dir)
    try:
        write_config(path, name, spec)
    except ValueError as e:
        _err(phrase("mcp.terminal.not_saved_unreadable", path=path, error=e))
        return 1
    except OSError as e:
        _err(phrase("mcp.not_added", error=e))
        return 1
    _say(phrase("mcp.terminal.saved", server=name, path=path) + "\n")
    return 0


def cmd_list(args) -> int:
    servers = mcp_servers(mcp_dirs(args.workspace, args.mcps_dir), cwd=args.workspace)
    if not servers:
        _say(phrase("mcp.terminal.none") + "\n")
        return 0
    states = {name: phrase(f"mcp.state.{name}") for name in ("on", "off", "broken")}
    wide, scope = max(8, *map(len, states.values())), max(5, *map(len, SCOPES.values()))
    for s in servers:
        state = states["off" if not s.enabled else "broken" if s.error else "on"]
        _say(f"{s.name:<18} {state:<{wide}} {SCOPES[s.scope]:<{scope}} {s.transport:<6} {s.target}\n" + (f"    {said(s.error)}\n" if s.error else ""))
    return 0


def _unknown(args) -> int:
    """No file that can be read has this server. One that cannot be read may have it."""
    _err(phrase("mcp.terminal.unknown", server=args.name))
    for name, why in {name: why for folder in mcp_dirs(args.workspace, args.mcps_dir) for name, why in definitions_in(folder, {})[1].items()}.items():
        _err(f"  {name}: {said(why)}")
    return 1


def cmd_remove(args) -> int:
    try:
        path = remove_config(args.name, args.workspace, args.mcps_dir)
    except OSError as e:
        _err(phrase("mcp.not_deleted", error=e))
        return 1
    if path is None:
        return _unknown(args)
    _say(phrase("mcp.terminal.removed", server=args.name, path=path) + "\n")
    return 0


def _set_enabled(args, enabled: bool) -> int:
    path = find_config(args.name, args.workspace, args.mcps_dir)
    if path is None:
        return _unknown(args)
    try:
        if args.here:
            path = config_path(args.name, "project", args.workspace, args.mcps_dir)
        set_enabled(path, args.name, enabled)
    except ValueError as e:
        _err(phrase("mcp.terminal.not_changed", error=e, path=path))
        return 1
    except OSError as e:
        _err(phrase("mcp.not_saved", error=e))
        return 1
    _say(phrase("mcp.terminal.turned_on" if enabled else "mcp.terminal.turned_off", server=args.name, path=path) + "\n")
    return 0


def cmd_enable(args) -> int:
    return _set_enabled(args, True)


def cmd_disable(args) -> int:
    return _set_enabled(args, False)


def register(sub) -> None:
    """`koda mcp ...`. It is written like the commands of claude and codex, so that one from the documentation of a server can be taken over as it stands."""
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
