"""What koda itself says to the person in front of it: one file per language, with a key and a text for each. The code holds the keys. What the model reads stands in prompts/."""
from __future__ import annotations

import errno
import os
import re
import tomllib
from functools import cache
from pathlib import Path

_DIR = Path(__file__).parent
LANGUAGES = tuple(sorted(path.stem for path in _DIR.glob("*.toml")))
FALLBACK = "en"         # for whoever has set another language, and for a text that a language lacks
SETTING = "KODA_LANG"
_OF_THE_SYSTEM = ("LC_ALL", "LC_MESSAGES", "LANG")
# Why a file cannot be read or written, as the system tells it by a number: the entry of [os] for it.
_NUMBERS = {
    errno.EACCES: "denied", errno.EPERM: "denied", errno.EROFS: "read_only", errno.ENOSPC: "full", errno.EDQUOT: "full", errno.ENOENT: "not_there",
    errno.ENOTDIR: "no_folder", errno.EISDIR: "a_folder", errno.EEXIST: "in_the_way", errno.ENAMETOOLONG: "long_name",
}


def asked_for() -> tuple[str, str]:
    """(what somebody has set, where), ("", "") when nobody has. Nothing else of koda is needed for it: the help and the errors of the settings are said in this
    language too. The .env of a project is not asked, because a repository should not choose the language of its reader."""
    if value := os.environ.get(SETTING, "").strip():
        return value, SETTING
    if value := saved():
        return value, "~/.koda/.env"
    return next(((value, name) for name in _OF_THE_SYSTEM if (value := os.environ.get(name, "").strip())), ("", ""))


def saved() -> str:
    """What the user's own .env says."""
    from ..envfile import read_env

    try:
        home = Path.home()
    except RuntimeError:        # nobody has one
        return ""
    return next((value.strip() for name, value in read_env(home / ".koda" / ".env").items() if name.upper() == SETTING), "")


def one_of_ours(value: str) -> str:
    """The language that is meant by ko, KO, ko_KR.UTF-8 or ko-KR. C and POSIX are none, like every one that koda does not have."""
    name = re.split(r"[_.@-]", value.lower())[0]
    return name if name in LANGUAGES else FALLBACK


@cache
def language() -> str:
    """Of this koda, from its start to its end: names of keys are fixed when their module is loaded."""
    return one_of_ours(asked_for()[0])


def screen() -> str:
    """The name of that language, for a model that writes something the person will read. Told of it, a model does not slip into the language of its prompts."""
    return phrase(f"lang.{language()}")


def _entries(table: dict, above: str = "") -> dict[str, str | list[str]]:
    """{"question.approve": text} of the nested tables of a file."""
    out: dict[str, str | list[str]] = {}
    for name, value in table.items():
        out |= _entries(value, f"{above}{name}.") if isinstance(value, dict) else {f"{above}{name}": value}
    return out


@cache
def texts(language: str) -> dict[str, str | list[str]]:
    """Two texts in place of one are the singular and the plural."""
    return _entries(tomllib.loads((_DIR / f"{language}.toml").read_text(encoding="utf-8")))


def known(key: str) -> bool:
    return key in texts(FALLBACK)


def _on_the_disk(e: OSError) -> str:
    """What is wrong with a file, a folder or the disk, and with which. Python puts a number in front and leaves the rest in English."""
    what, path = phrase(f"os.{_NUMBERS[e.errno]}") if e.errno in _NUMBERS else e.strerror, e.filename2 or e.filename          # of a file that is moved, where to
    return f"{what} ({os.fsdecode(path)})" if path and isinstance(path, (str, bytes, os.PathLike)) else what


def said(what: object) -> str:
    """The words for the person of what the model reads in words of its own (facts.Fact), also of an error that carries it, and of an error of the disk. Anything else as it is."""
    if own := getattr(what.args[0] if isinstance(what, Exception) and what.args else what, "said", None):
        return own
    # The errors of a certificate or of the name of a server are of this kind too, and count with numbers of their own.
    return _on_the_disk(what) if isinstance(what, OSError) and what.strerror and type(what).__module__ == "builtins" else str(what)


def foreseen(e: Exception) -> bool:
    """Whether koda has words of its own for an error."""
    return isinstance(e, OSError) and e.errno in _NUMBERS and type(e).__module__ == "builtins" or hasattr(e.args[0] if e.args else None, "said")


def unforeseen(e: Exception) -> str:
    """An error that koda may have no words for. Its kind stands in front then, because the message alone can be 'x'."""
    return said(e) if foreseen(e) else f"{type(e).__name__}: {said(e)}".removesuffix(": ")


def phrase(key: str, /, **fields) -> str:
    """The text of a key with its {fields} filled in. n decides between one and many."""
    text = texts(language()).get(key) or texts(FALLBACK)[key]
    if isinstance(text, list):
        text = text[fields["n"] != 1]
    return text.format(**{name: said(value) if isinstance(value, (str, Exception)) else value for name, value in fields.items()})
