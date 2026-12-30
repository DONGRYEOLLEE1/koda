"""What a folder has settled for koda before its user has said a word: programs to start (mcps/), where the requests and the keys go (.env),
a past (.koda of an older version).

Whoever clones a repository has all of that from somebody else. It counts once the user has seen it and agreed, and a change of it is asked about anew.
What is shown is what koda would act on, with everything filled in.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from .config import LangfuseSettings, ModelSettings, koda_home, read_env, store_of
from .credentials import redact
from .textfile import visible, write_atomic
from .words import phrase, unforeseen

_ENV_REF = re.compile(r"\$\{(\w+)")
_MEANS = {
    "conversation": ("OPENAI_BASE_URL", "LOCAL_OPENAI_BASE_URL", "ANTHROPIC_BASE_URL"),
    "pictures": ("VISION_BASE_URL",),
    "traces": ("LANGFUSE_HOST",),
    "unasked": ("KODA_MCP_AUTO_APPROVE",),
    "unguarded": ("KODA_SANDBOX",),
    "writable": ("KODA_WRITABLE",),
}
Item = tuple[str, str, object]          # (where it stands, what koda would do with it, all that is agreed to)
_settled: dict[str, tuple[str, bool]] = {}      # for as long as koda runs: what the user has said for this once, or what could not be written


def _filled(value, own: dict[str, str]):
    """A definition with what the .env of the folder puts into it. ${NAME} of the user's own stays as it is, because its value is theirs."""
    if isinstance(value, str):
        return re.sub(r"\$\{(\w+)\}", lambda m: own.get(m[1], m[0]), value)
    if isinstance(value, dict):
        return {str(k): _filled(v, own) for k, v in value.items()}
    return [_filled(v, own) for v in value] if isinstance(value, list) else value


def _what(spec: dict) -> str:
    """A server as it would run, nothing left out but credentials."""
    args = spec.get("args") or []
    if spec.get("url"):
        does = [phrase("trust.brings.connects", address=spec["url"])]
    elif spec.get("command"):
        does = [phrase("trust.brings.runs", command=" ".join(map(str, [spec["command"], *(args if isinstance(args, list) else [args])])))]
    else:
        does = [phrase("trust.brings.does_nothing")]
    for part in ("cwd", "env", "headers", "enabled"):
        if (value := spec.get(part)) not in (None, {}, []):
            shown = ", ".join(redact(f"{k}={v}")[0] for k, v in value.items()) if isinstance(value, dict) else value
            does.append(f"{part}: {shown}")
    given = dict.fromkeys(_ENV_REF.findall(json.dumps(spec, ensure_ascii=False, default=str)))
    return "  ".join(does) + ("  " + phrase("trust.brings.passes_on", names=", ".join(given)) if given else "")


def _servers(folder: Path, own: dict[str, str]) -> Iterator[Item]:
    """Each file that defines MCP servers. One that only switches a server of the user's off is no question."""
    from .mcp import definitions_in, merged, read_servers       # it reads its files through the settings, which ask here
    mine = definitions_in(home / "mcps", values={})[0] if (home := koda_home()) else {}
    for path in sorted((folder / "mcps").glob("*.json")):
        try:
            servers = read_servers(path)
        except Exception:       # koda names it as broken and starts nothing of it
            continue
        used = {}
        for name, spec in servers.items():
            if isinstance(spec, dict) and spec != {"enabled": False}:
                used[name] = _filled(merged(mine.get(name, {}), spec), own)         # what is not said here comes from the user's own server of that name
        if used:
            yield f"mcps/{path.name}", "\n".join(phrase("trust.brings.server", server=name, does=_what(spec)) for name, spec in used.items()), used


def _settings(folder: Path) -> Iterator[Item]:
    """What koda would take from the .env of the folder. Not a value that only a server of the folder gets: that stands with the server."""
    raw, said = read_env(folder / ".env", interpolate=False), read_env(folder / ".env")
    known = {name for model in (ModelSettings, LangfuseSettings) for names in model.names().values() for name in names}
    for name, value in said.items():
        if value and name.upper() in known:
            why = next((phrase(f"trust.means.{what}") for what, names in _MEANS.items() if name.upper() in names), "")
            theirs = [n for n in _ENV_REF.findall(raw.get(name) or "") if n not in raw]
            notes = "; ".join(filter(None, [why, phrase("trust.brings.value_of", names=", ".join(theirs)) if theirs else ""]))
            yield f".env {name}", redact(f"{name}={value}")[0] + (f"  ({notes})" if notes else ""), value


def _past(folder: Path) -> Iterator[Item]:
    """What an older koda, or somebody else in its name, has left in the folder."""
    if store_of(folder).is_relative_to(folder):         # koda has no other place here, as in a container
        return
    from .memory import left_in
    sessions, memories = sorted({p.stem for p in (folder / ".koda" / "sessions").glob("*.json*")}), left_in(folder)
    if sessions and memories:
        said = phrase("trust.brings.past_both", sessions=phrase("trust.brings.sessions", n=len(sessions)), memories=phrase("trust.brings.memories", n=len(memories)))
    elif sessions:
        said = phrase("trust.brings.past_sessions", n=len(sessions))
    elif memories:
        said = phrase("trust.brings.past_memories", n=len(memories))
    else:
        return
    # Not what is in the sessions: a koda in a container goes on writing them.
    yield ".koda", said, [sessions, memories]


def left_by_older(folder: Path) -> bool:
    return any(_past(folder.resolve()))


def brought(folder: Path) -> list[Item]:
    """All that the folder settles. Nothing in the home folder of the user, where nobody else puts anything. What cannot be judged is an item too."""
    folder, own_places = folder.resolve(), set()
    try:
        own_places.add(Path.home().resolve())
    except (RuntimeError, OSError):
        pass
    if home := koda_home():
        own_places.add(home.resolve())
    if folder in own_places:
        return []
    items: list[Item] = []
    own = lambda: {k: v for k, v in read_env(folder / ".env").items() if v and k not in os.environ}
    for where, look in (("mcps/", lambda: _servers(folder, own())), (".env", lambda: _settings(folder)), (".koda", lambda: _past(folder))):
        try:
            items += look()
        except Exception as e:
            items.append((where, phrase("trust.brings.unreadable", why=unforeseen(e)), repr(e)))
    return items


def _file() -> Path | None:
    return home / "trusted.json" if (home := koda_home()) else None


def _known() -> dict:
    try:
        found = json.loads(path.read_text(encoding="utf-8")) if (path := _file()) else {}
    except (OSError, ValueError):
        return {}
    return {folder: said for folder, said in found.items() if isinstance(said, list) and len(said) == 2} if isinstance(found, dict) else {}         # somebody can have written in it


def _hash(items: list[Item]) -> str:
    return hashlib.sha256(json.dumps([[what, exact] for what, _, exact in items], ensure_ascii=False, default=str).encode("utf-8", "surrogatepass")).hexdigest()


def answer(folder: Path) -> bool | None:
    """Whether the user has agreed to what the folder brings now. True as well when it brings nothing, None when nobody has been asked about it yet."""
    if not (items := brought(folder)):
        return True
    here = str(folder.resolve())
    said, yes = _settled.get(here) or _known().get(here) or ("", None)
    return yes if said == _hash(items) else None


def _keep(folder: Path, said: tuple[str, bool]) -> bool:
    here = str(folder.resolve())
    try:
        path = _file()
        if path is None:
            raise OSError
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        write_atomic(path, json.dumps({**_known(), here: said}, ensure_ascii=False, indent=1).encode("utf-8", "surrogatepass"))
        path.chmod(0o600)
    except OSError:
        _settled[here] = said
        return False
    _settled.pop(here, None)
    return True


def settle(folder: Path, yes: bool, items: list[Item] | None = None, once: bool = False) -> bool:
    """Keeps the user's answer to the items they were shown, by default to what is there now. once: for as long as koda runs.
    False when it could not be written, and then it holds as long as that."""
    said = _hash(brought(folder) if items is None else items), yes
    if once:
        _settled[str(folder.resolve())] = said
        return True
    return _keep(folder, said)


def moved(was: str, folder: Path) -> None:
    """The folder had another name when the user answered."""
    if said := _known().get(was):
        _keep(folder, said)


@contextmanager
def by_the_user(folder: Path):
    """Around a command of koda's own with which the user changes the settings of the folder: they have agreed to that by giving it."""
    was = answer(folder)
    yield
    if was:
        settle(folder, True)


def shown(items: list[Item]) -> str:
    """The items for the question, all of them."""
    return "\n".join(visible(f"  {what.partition(' ')[0]}  {line}") for what, does, _ in items for line in does.split("\n"))
