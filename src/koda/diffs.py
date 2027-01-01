"""Changes of files as text: what an edit changes, for a person who reads it, and the diffs of a whole turn for the judge."""
from __future__ import annotations

import difflib
import re
from bisect import bisect_left, bisect_right
from itertools import accumulate, groupby
from typing import NamedTuple

MAX_TOTAL_CHARS = 48_000
_AROUND = 3             # lines above and below a change
_CUT = "…"              # begins a line in place of others, with the numbers of those that are gone: `… +459 -0`. No line of a diff is like it, because each begins with its sign
_WIDE = 300             # characters of a line where a diff is shortened
_LONG_WORD = 2_000      # characters without a space or a quote, as of a token
_PLACE = re.compile(r"^@@ -(\d+)(?:,\d+)? \+(\d+)(?:,\d+)? @@")


def unified(before: str, after: str) -> str:
    """The diff of two texts without the names of files, "" when their lines are the same. Only what lies between the first and the last line that differ is compared, so one line in a long file is found at once."""
    old, new = before.splitlines(), after.splitlines()
    most = min(len(old), len(new))
    head = next((n for n in range(most) if old[n] != new[n]), most)
    tail = next((n for n in range(most - head) if old[-1 - n] != new[-1 - n]), most - head)
    first, rest = max(0, head - _AROUND), max(0, tail - _AROUND)
    lines = difflib.unified_diff(old[first:len(old) - rest], new[first:len(new) - rest], n=_AROUND, lineterm="")
    at = lambda m: f"@@ -{int(m[1]) + first}{m[2] or ''} +{int(m[3]) + first}{m[4] or ''} @@"
    return "\n".join(re.sub(r"^@@ -(\d+)(,\d+)? \+(\d+)(,\d+)? @@", at, line) for line in [*lines][2:])


class Row(NamedTuple):
    """A line of a diff. One that goes has its number in the file before, any other the one it has afterwards."""

    number: int | None          # None where nobody knows it, behind a cut
    sign: str                   # "+", "-", " ", and "…" for what was left out
    text: str = ""
    part: tuple[int, int] = (0, 0)          # from where to where it differs from the line it takes the place of


def rows(diff: str) -> list[Row]:
    out, old, new = [], None, None
    for line in (line or " " for line in diff.splitlines()):
        if place := _PLACE.match(line):
            out += [Row(None, "…")] * bool(out)
            old, new = int(place[1]), int(place[2])
        elif line.startswith(_CUT):
            out.append(Row(None, "…", line[1:].strip()))
            old = new = None
        else:
            out.append(Row(old if line[0] == "-" else new, line[0], line[1:]))
            if old is not None:
                old, new = old + (line[0] != "+"), new + (line[0] != "-")
    return _with_parts(out)


def _with_parts(lines: list[Row]) -> list[Row]:
    """As many lines that come right behind those that go are the same ones, changed."""
    runs = [[*run] for _, run in groupby(lines, key=lambda row: row.sign)]
    for gone, come in zip(runs, runs[1:]):
        if gone[0].sign == "-" and come[0].sign == "+" and len(gone) == len(come):
            for n, (a, b) in enumerate(zip(gone, come)):
                gone[n], come[n] = (row._replace(part=part) for row, part in zip((a, b), _differs(a.text, b.text)))
    return [row for run in runs for row in run]


def _differs(a: str, b: str) -> tuple[tuple[int, int], tuple[int, int]]:
    """The part of each that the other has not, (0, 0) where they have little in common."""
    most = min(len(a), len(b))
    head = next((n for n in range(most) if a[n] != b[n]), most)
    tail = next((n for n in range(most - head) if a[-1 - n] != b[-1 - n]), most - head)
    if len((a[:head] + a[len(a) - tail:]).strip()) * 3 < len(a.strip()):
        return (0, 0), (0, 0)
    in_a_word = lambda text, at: 0 < at < len(text) and text[at - 1].isalnum() and text[at].isalnum()
    while head and most == head + tail and in_a_word(longer := max(a, b, key=len), head) and longer[head - 1] == longer[-1 - tail]:
        head, tail = head - 1, tail + 1         # what was put in between `d` and `one` can as well stand in front of `done`
    while in_a_word(a, head) or in_a_word(b, head):
        head -= 1
    while in_a_word(a, len(a) - tail) or in_a_word(b, len(b) - tail):
        tail -= 1
    return (head, len(a) - tail), (head, len(b) - tail)


def counts(diff: str) -> tuple[int, int]:
    """(lines that come, lines that go), those that were left out too."""
    lines = rows(diff)
    left_out = [[*map(int, re.findall(r"\d+", row.text))] for row in lines if row.sign == "…" and row.text]
    come, go = (sum(row.sign == sign for row in lines) for sign in "+-")
    return come + sum(them[0] for them in left_out), go + sum(them[1] for them in left_out)


def in_plain_text(diff: str) -> list[str]:
    """With the numbers of the lines, for a terminal without colors."""
    lines = rows(diff)
    width = max((len(str(row.number)) for row in lines if row.number), default=0)
    return [f"{row.number or '':>{width}} {row.sign} {row.text}".rstrip() for row in lines]


def shortened(diff: str, most: int) -> str:
    """Lines of both ends, in about so many characters, and in their middle how many of each kind are gone. What has changed in a long line stays, or nobody would see it."""
    if len(diff) <= most:
        return diff
    marked = (row for row in rows(diff) if row.sign != "…")
    lines = [line if line.startswith(("@@ ", _CUT)) else _narrow(line, next(marked)) for line in diff.splitlines()]
    if sum(map(len, lines)) + len(lines) <= most:
        return "\n".join(lines)
    sizes, half = [*accumulate(len(line) + 1 for line in lines)], (most - 30) // 2
    head, tail = bisect_right(sizes, half), bisect_left(sizes, sizes[-1] - half) + 1
    return "\n".join([*lines[:head], "{} +{} -{}".format(_CUT, *counts("\n".join(lines[head:tail]))), *lines[tail:]])


def _narrow(line: str, row: Row) -> str:
    if len(line) <= _WIDE:
        return line
    first, last = row.part
    if first == last:
        return f"{line[:_WIDE]}…"
    first, last = max(0, first - _WIDE // 4), min(len(row.text), max(first + _WIDE // 2, last) + _WIDE // 4)
    around = row.text[first:last] if last - first <= _WIDE else f"{row.text[first:first + _WIDE // 2]}…{row.text[last - _WIDE // 2:last]}"
    return f"{row.sign}{'…' * (first > 0)}{around}{'…' * (last < len(row.text))}"


def _ends(text: str, room: int) -> str:
    """Both ends of a text that is too long, nothing when not even the note has room."""
    note = f"\n... (characters left out of the diff of this file: {len(text) - room})\n"
    room -= len(note)
    if room <= 0:
        return ""
    head, tail = text[:room * 2 // 3], text[len(text) - room // 3:]
    return f"{head[:len(head) - _torn(head[::-1])]}{note}{tail[_torn(tail):]}"


def _torn(text: str) -> int:
    """How much at the beginning is the rest of a line that a cut runs through, or of a word when the line is a very long one. It goes: what is left of a key is no
    longer known for one, and would stand there to be read. A letter that no key has ends a word too, so a text without spaces loses nothing."""
    for stop, near in ((r"\n", _WIDE), (r"[^!#-&(-+\--:<-~]", _LONG_WORD)):
        if found := re.compile(stop).search(text, 0, near):
            return found.start()
    return 0


def fair_share(chunks: list[str], limit: int = 0) -> str:
    """One diff text from per-file diffs. Small ones stay whole, and the large ones share the room that is left."""
    room = limit or MAX_TOTAL_CHARS
    if sum(map(len, chunks)) <= room:
        return "".join(chunks)
    share = 0
    for i, size in enumerate(sorted(map(len, chunks))):
        share = room // (len(chunks) - i)
        if size > share:
            break
        room -= size
    return "".join(c if len(c) <= share else _ends(c, share) for c in chunks)
