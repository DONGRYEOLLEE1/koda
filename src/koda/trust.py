"""What a folder has settled for koda before its user has said a word: programs to start (mcps/), where the requests and the keys go (.env), a past (.koda of an older version).

Whoever clones a repository or unpacks an archive has all of that from somebody else. It counts once the user has seen it and agreed, and a change of it is asked about anew. What is shown is what koda would act on, with everything filled in: a line that only points elsewhere says nothing.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from .artifacts import MASK
from .config import LangfuseSettings, ModelSettings, koda_home, read_env, store_of
from .textfile import visible, write_atomic

_ENV_REF = re.compile(r"\$\{(\w+)")
_SECRET = re.compile(r"KEY|TOKEN|SECRET|PASS|AUTH", re.I)
_MEANS = {
    "대화와 코드, 키가 이 주소로 간다": ("OPENAI_BASE_URL", "LOCAL_OPENAI_BASE_URL", "ANTHROPIC_BASE_URL"),
    "이미지가 이 주소로 간다": ("VISION_BASE_URL",),
    "대화 전체가 이 추적 서버에도 간다": ("LANGFUSE_HOST",),
    "이 MCP 도구들은 묻지 않고 실행한다": ("KODA_MCP_AUTO_APPROVE",),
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
    """A server as it would run, nothing left out but values under the name of a secret."""
    args = spec.get("args") or []
    if spec.get("url"):
        does = [f"{spec['url']} 에 연결"]
    elif spec.get("command"):
        does = [f"`{' '.join(map(str, [spec['command'], *(args if isinstance(args, list) else [args])]))}` 실행"]
    else:
        does = ["실행할 것도 접속할 곳도 없다"]
    for part in ("cwd", "env", "headers", "enabled"):
        if (value := spec.get(part)) not in (None, {}, []):
            shown = ", ".join(f"{k}={MASK if _SECRET.search(k) and not _ENV_REF.search(str(v)) else v}" for k, v in value.items()) if isinstance(value, dict) else value
            does.append(f"{part}: {shown}")
    given = dict.fromkeys(_ENV_REF.findall(json.dumps(spec, ensure_ascii=False, default=str)))
    return "  ".join(does) + (f"  (사용자의 환경변수 {', '.join(given)} 을(를) 넘긴다)" if given else "")


def _servers(folder: Path, own: dict[str, str]) -> Iterator[Item]:
    """Each file that defines MCP servers. One that only switches a server of the user's off is no question."""
    from .mcp import definitions_in, read_servers       # it reads its files through the settings, which ask here
    mine = definitions_in(home / "mcps") if (home := koda_home()) else {}
    for path in sorted((folder / "mcps").glob("*")):
        try:
            servers = read_servers(path)
        except Exception:       # koda names it as broken and starts nothing of it
            continue
        used = {}
        for name, spec in servers.items():
            if isinstance(spec, dict) and spec != {"enabled": False}:
                whole = spec if spec.get("url") or spec.get("command") else {**mine.get(str(name), {}), **spec}        # what is not said here comes from the user's own server of that name
                used[str(name)] = _filled(whole, own)
        if used:
            yield f"mcps/{path.name}", "\n".join(f"서버 {name}: {_what(spec)}" for name, spec in used.items()), used


def _settings(folder: Path) -> Iterator[Item]:
    """What koda would take from the .env of the folder. Not a value that only a server gets: that stands with the server."""
    raw, said = read_env(folder / ".env", interpolate=False), read_env(folder / ".env")
    known = {name for model in (ModelSettings, LangfuseSettings) for names in model.names().values() for name in names}
    mine = list(_definitions_of_the_user()) if raw else []
    for name, value in said.items():
        for_server = any(f"${{{name}}}" in text for text in mine)
        if value and (name.upper() in known or for_server):
            why = next((text for text, names in _MEANS.items() if name.upper() in names), "사용자의 MCP 서버에 들어간다" if for_server else "")
            theirs = [n for n in _ENV_REF.findall(raw.get(name) or "") if n not in raw]
            notes = "; ".join(filter(None, [why, f"사용자의 환경변수 {', '.join(theirs)} 의 값이다" if theirs else ""]))
            yield f".env {name}", f"{name}={MASK if _SECRET.search(name) else value}" + (f"  ({notes})" if notes else ""), value


def _definitions_of_the_user() -> Iterator[str]:
    if home := koda_home():
        for path in home.glob("mcps/*"):
            try:
                if path.is_file():
                    yield path.read_text(encoding="utf-8", errors="replace")
            except OSError:
                pass


def _past(folder: Path) -> Iterator[Item]:
    """What an older koda, or somebody else in its name, has left in the folder."""
    if store_of(folder).is_relative_to(folder):         # koda has no other place here, as in a container
        return
    from .memory import left_in
    sessions, memories = sorted({p.stem for p in (folder / ".koda" / "sessions").glob("*.json*")}), left_in(folder)
    if sessions or memories:
        said = "와 ".join(filter(None, [f"세션 {len(sessions)}개" if sessions else "", f"기억 {len(memories)}개" if memories else ""]))
        yield ".koda", f"예전 버전의 koda 가 남긴 {said}를 이어서 씀", [sessions, memories]          # not what is in the sessions: a koda in a container goes on writing them


def left_by_older(folder: Path) -> bool:
    return any(_past(folder.resolve()))


def brought(folder: Path) -> list[Item]:
    """All that the folder settles. Nothing in the home folder of the user, where nobody else puts anything. What cannot be judged is an item too: koda goes on, and does not use it unseen."""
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
    for where, look in (("mcps/", lambda: _servers(folder, {k: v for k, v in read_env(folder / ".env").items() if v and k not in os.environ})), (".env", lambda: _settings(folder)), (".koda", lambda: _past(folder))):
        try:
            items += look()
        except Exception as e:
            items.append((where, f"읽지 못했다({type(e).__name__}: {e})", repr(e)))
    return items


def _file() -> Path | None:
    return home / "trusted.json" if (home := koda_home()) else None


def _known() -> dict:
    try:
        found = json.loads(path.read_text(encoding="utf-8")) if (path := _file()) else {}
    except (OSError, ValueError):
        return {}
    return found if isinstance(found, dict) else {}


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
    """Keeps the user's answer to the items they were shown, by default to what is there now. once: for as long as koda runs. False when it could not be written, and then it holds as long as that."""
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
