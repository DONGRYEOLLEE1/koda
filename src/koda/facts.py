"""What the model and the person both hear of, each in words of their own: a section of prompts/facts.md for the model, the entry [fact] of the same name for the person."""
from __future__ import annotations

from collections.abc import Iterable

from .prompts import section
from .words import phrase, said


class Fact(str):
    """As a text it is what the model reads."""

    said: str               # what the person reads
    known_as: list | None   # its name and fields, or what stands between its parts and the parts, for a file: whoever reads that later may want another language


def _with(text: str, said: str, known_as: list | None = None) -> Fact:
    made = Fact(text)
    made.said, made.known_as = said, known_as
    return made


def fact(name: str, /, **fields) -> Fact:
    """name: "end_stopped", or "gate.rm_outside" for one that stands in a file and a section of its own."""
    file, _, key = name.rpartition(".")
    return _with(section(file or "facts", key, **fields), phrase(name if file else f"fact.{name}", **fields), [name, {field: stored(value) for field, value in fields.items()}])


def in_words(e: Exception, words: str = "") -> Fact:
    """The model gets an error as Python tells it, the person in these words, or in those for what the system has against a file or a program."""
    return _with(f"{type(e).__name__}: {e}", words or said(e))


def joined(by: str, parts: Iterable[str]) -> Fact:
    parts = list(parts)
    return _with(by.join(parts), by.join(map(said, parts)), [by, [stored(part) for part in parts]])


def stored(what: object) -> object:
    """For a file: what again() makes a fact of."""
    carried = what.args[0] if isinstance(what, Exception) and what.args else what
    return getattr(carried, "known_as", None) or (what if isinstance(what, (int, float)) else said(what))


def names(kept: object) -> set[str]:
    """Of the facts in what stored() has made."""
    if not isinstance(kept, list):
        return set()
    name, more = kept
    return set().union(*map(names, more)) if isinstance(more, list) else {name}


def again(kept: object) -> object:
    if not isinstance(kept, list):
        return kept
    name, more = kept
    if isinstance(more, list):
        return joined(name, map(again, more))
    try:
        return fact(name, **{field: again(value) for field, value in more.items()})
    except KeyError:            # of a newer koda, which can have been at work in the same session
        return ""
