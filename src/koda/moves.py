"""Where things have gone that no snapshot holds: a .env, uploads, data, installed packages, very large files. Their content is nowhere else, so an undo can only move them back.

The disk gives everything a number, and a thing keeps its number under every name. A snapshot notes the numbers of what it leaves out, and after the turn they say what has become of it. A folder goes back as a whole, with whatever has been put into it since. A file that has left it, that has got another name in it or that has come into it from elsewhere goes its own way.
"""
from __future__ import annotations

import os
import shutil
from collections.abc import Callable, Iterable
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path
from typing import NamedTuple
from uuid import uuid4

from .files import above, behind_link, fold, stat_of


class Move(NamedTuple):
    """Something that lies elsewhere since a turn. A folder ends with "/"."""

    now: str
    old: str
    home: str = ""          # the folder it has come to together with its code, "." for the workspace: it goes where most of that goes. "" when it was moved by itself
    written: int = 0        # of a file that is in sight now, when it was written: what somebody has worked on since stays where it is
    number: int = 0         # that the disk has given it


@dataclass
class Found:
    moved: dict[str, str] = field(default_factory=dict)         # place now -> place before. Of a moved folder's files only those that are not where it has taken them
    came: dict[str, str] = field(default_factory=dict)          # files among all this that are in sight now -> their place before
    changed: set[str] = field(default_factory=set)              # those of them that hold something else than before
    along: set[str] = field(default_factory=set)                # what has come with a folder and holds what it held
    altered: set[str] = field(default_factory=set)              # what has come, with one or alone, and holds something else
    over: set[str] = field(default_factory=set)                 # those of moved that lie where something was that is gone for good
    missing: dict[str, list[str]] = field(default_factory=dict)         # the old name of a moved folder -> files of it that are nowhere now
    touched: dict[str, list[str]] = field(default_factory=dict)         # folder that is left out -> files in it that are new, gone or hold something else, and have not been moved


def find(root: Path, was: dict, now: dict, new: list[str], ours: Callable, begun: float, made: Callable, named: Callable, taken_back: set[str]) -> Found:
    """was, now: what the snapshots before and after a turn say of what they left out. "numbers": {path: [number, when it was written]}, "inside": the same for the files of each folder among them, unless there are too many. new: files in sight that are new or hold something else.

    ours: whether the turn has put something to a place. made: whether an edit tool has made a file. named: whether a command of the turn speaks of a folder. taken_back: from where the undo tool has moved something in this turn, which is as certain as a command."""
    inner = lambda about: {folder + name: number for folder, files in about["inside"].items() for name, number in files.items()}
    units = {path: tuple(number) for path, number in (inner(was) | was["numbers"]).items()}
    known = {number: path for path, (number, _) in units.items()}
    if not known:
        return Found()
    there = {path: tuple(number) for path, number in (inner(now) | now["numbers"]).items()}
    for place in dict.fromkeys(place for path in new for place in (*above(path), path)):
        if place not in there and (st := stat_of(root, place)):
            there[place] = st.st_ino, st.st_mtime_ns

    def holds_older(folder: str) -> bool:
        """Whether something in it is from before the turn. What is moved into a folder gets a new time, so that has come with it."""
        with suppress(OSError), os.scandir(root / folder) as entries:
            return any(e.stat(follow_symlinks=False).st_ctime < begun for e in entries)
        return False

    def is_older(place: str) -> bool:
        """Whether what is at a place is what had its number before the turn. Some disks give the number of what is gone to the next one."""
        number, written = there[place]
        if place == known[number] or written == units[known[number]][1]:
            return True
        return getattr(stat_of(root, place), "st_birthtime", begun) < begun or place.endswith("/") and holds_older(place)

    def is_it(place: str) -> bool:
        """Whether something has come to a place from where its number was before, by the turn."""
        number, _ = there[place]
        old = known[number]
        if old.endswith("/") != place.endswith("/") or fold(old) == fold(place) or not stat_of(root, place) or not is_older(place):
            return False
        if (left := stat_of(root, old)) and left.st_ino == number:         # a second name of the same file
            return False
        return old in taken_back or ours(place)

    folders = {place: known[number] for place, (number, _) in there.items() if place.endswith("/") and number in known and is_it(place)}
    names = {}

    def by_itself(place: str) -> bool:
        """Whether something has another name in the same ignored folder although no command of the turn speaks of that. A build does so with its cache, an app with its log, and a server moves on what it has done."""
        if not place.startswith(tuple(now["inside"])):
            return False
        home = next((folder for folder in was["inside"] if known[there[place][0]].startswith(folder) and before(place).startswith(folder)), "")
        if home and home not in names:
            names[home] = named(home) or any(named(folder) for folder, old in folders.items() if old == home)
        return bool(home) and not names[home]

    around = lambda place: next((folder for folder in reversed(above(place)) if folder in folders and folder != place), "")

    def before(place: str) -> str:
        """Where it would lie without the moves of folders."""
        folder = around(place)
        return folders[folder] + place[len(folder):] if folder else place

    out = Found(dict(folders))
    for place, number in there.items():
        old = before(place)
        if place.endswith("/"):
            continue
        if number[0] in known and known[number[0]] != old and is_it(place) and not by_itself(place):
            out.moved[place] = known[number[0]]
            if number[1] != units[known[number[0]]][1]:
                out.altered.add(place)
        elif old != place and old in units:
            (out.along if number == units[old] else out.altered).add(place)

    def is_listed(folder: str) -> bool:
        """Whether it is known after the turn what is in a folder: it can have got too full since."""
        at = next((place for place, old in folders.items() if old == folder), folder)
        return at not in now["numbers"] or at in now["inside"]
    seen = {number for place, (number, _) in there.items() if number in known and is_older(place)} | {number for folder, files in was["inside"].items() if not is_listed(folder) for number, _ in files.values()}

    def is_gone(path: str) -> bool:
        """Whether something of value was at a place before that is nowhere now."""
        if path not in units or units[path][0] in seen:
            return False
        return path not in was["inside"] or any(number not in seen for number, _ in was["inside"][path].values())

    out.over = {place for place in out.moved if is_gone(place) or not place.endswith("/") and is_gone(before(place))}
    for path in new:
        old, folder = out.moved.get(path) or before(path), around(path)
        listed = folder and folders[folder] in was["inside"]
        if path not in out.moved:
            if not folder or not listed and made(path):
                continue
            if listed and (old not in units or path in there and there[path][0] != units[old][0] and units[old][0] in seen):         # a new file, also when it has the name of one that lies elsewhere now
                continue
        out.came[path] = old
        if path not in there:
            continue            # an app has taken it away since the snapshot
        if old in units:
            changed = there[path] != units[old]
        else:
            changed = not (st := stat_of(root, path)) or max(st.st_ctime, st.st_mtime) >= begun
        if changed:
            out.changed.add(path)
    for folder, old in folders.items():
        if missing := [old + name for name, (number, _) in sorted(was["inside"].get(old, {}).items()) if number not in seen and not stat_of(root, folder + name)]:
            out.missing[old] = missing
    numbers = {there[place][0] for place in out.moved}
    for folder, later in now["inside"].items():
        anew = folder not in folders and folder in folders.values()         # the old one has gone elsewhere with its files
        files = {} if anew else was["inside"].get(folders.get(folder, folder))
        if files is None:
            continue        # new, or it was too full to be listed
        for name in sorted(files.keys() | later.keys()):
            first, last = files.get(name), later.get(name)
            if first != last and folder + name not in out.moved and (last or first[0] not in numbers):
                out.touched.setdefault(folder, []).append(folder + name)
    return out


def possible(root: Path, moves: Iterable[Move], held_up: Callable, going: set[str]) -> dict[str, Move]:
    """{now: move} of those that can be taken back. held_up: whether something of the turn stays that needs it where it is, by its home. going: files and links of the turn that an undo takes away before."""
    moves = list(moves)
    belongs = {m.old: m.number for m in moves}         # two that have changed places and are back would change them again
    here = {m.now: m for m in moves if (st := stat_of(root, m.now)) and m.written in (0, st.st_mtime_ns) and st.st_ino != belongs.get(m.now)}
    moving = {now: m for now, m in here.items() if not held_up(m.home)}

    def free(place: str) -> bool:
        """Whether nothing will be at a place."""
        parent = next((m for m in moving.values() if m.old != place and m.old.endswith("/") and place.startswith(m.old)), None)
        at = parent.now + place[len(parent.old):] if parent else place          # the folder it belongs to comes back, with all that is in it
        if link := next((folder.rstrip("/") for folder in above(at) if (root / folder.rstrip("/")).is_symlink()), ""):
            return link in going
        leaves = {now for now in moving if now.endswith("/")} - {parent.now if parent else ""}
        return not os.path.lexists(root / at) or at in moving or at.rstrip("/") in going or any(folder in leaves for folder in above(at)) or at.endswith("/") and _is_empty(root / at)

    while True:
        elsewhere = {m.old for now, m in here.items() if now not in moving and m.old.endswith("/")}
        blocked = [now for now, m in moving.items() if not free(m.old) or any(folder in elsewhere and folder != m.old for folder in above(m.old))]       # nor does a file go back alone to a folder that stays away
        if not blocked:
            return moving
        for now in blocked:
            del moving[now]


def take_back(root: Path, moves: Iterable[Move]) -> tuple[list[Move], dict[Move, str]]:
    """(what has gone back, what has not and where it is). One can stand in the way of another, and two can have changed places."""
    at, done, stays = {m: m.now for m in moves}, [], {}

    def go(m: Move, to: str) -> bool:
        try:
            if behind_link(root, to):
                return False
            if os.path.lexists(root / to):
                (root / to).rmdir()         # an app may have made its upload folder anew. This fails when anything is in it, and for a file
            (root / to).parent.mkdir(parents=True, exist_ok=True)
            shutil.move(root / at[m], root / to)
        except OSError:
            return False
        for other, place in at.items():
            if other is not m and at[m].endswith("/") and place.startswith(at[m]):         # it was in there
                at[other] = to + place[len(at[m]):]
        at[m] = to
        return True

    def ready(m: Move) -> bool:
        waits = any(o is not m and o.old.endswith("/") and m.old.startswith(o.old) for o in at)
        return not waits and (not os.path.lexists(root / m.old) or m.old.endswith("/") and _is_empty(root / m.old))

    while m := next((m for m in sorted(at, key=lambda m: -at[m].count("/")) if ready(m)), None):         # the innermost first
        if go(m, m.old):
            done.append(m)
        else:
            stays[m] = at[m]
        del at[m]
    circle = {m: at[m] for m in at}
    for m, was_at in circle.items():
        go(m, f"{m.old.rstrip('/')}.koda-{uuid4().hex[:6]}" + "/" * m.old.endswith("/"))
    for m, was_at in circle.items():
        if go(m, m.old):
            done.append(m)
        else:
            if at[m] != was_at:
                go(m, was_at)
            stays[m] = at[m]
    return done, stays


def _is_empty(folder: Path) -> bool:
    try:
        return folder.is_dir() and not folder.is_symlink() and not any(folder.iterdir())
    except OSError:
        return False
