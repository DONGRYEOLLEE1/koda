"""The parts of a long text that a shorter one is about."""
from __future__ import annotations

import re
from collections import Counter

_WORD = re.compile(r"[0-9][0-9.,]*[A-Za-z가-힣%]+|[0-9][0-9.,]+|[A-Za-z_][A-Za-z0-9_-]+|[가-힣]{2,}")          # `status는` holds the word status, and 5만원 is another word than 3만원
_PARTICLE = re.compile(r"(?<=[가-힣]{2})(?:에서는|에서|으로|에게|까지|부터|이나|이라|처럼|마다|은|는|이|가|을|를|의|에|로|와|과|도|만|요)$")
_CUTS = re.compile(r"\s/\s"), re.compile(r"[.?!]\s+")          # where a long line is taken apart: minutes and chats that were pasted in one line have strokes in it. In a short one a stroke can belong to a form the user wants
_ITEM, _TITLE = re.compile(r"(\s*)([-*•·+]|\d+[.)]|\(\d+\))\s"), re.compile(r"\s*(?:\*\*.+\*\*[:：]?|__.+__|\[.+\]|<.+>|.{1,80}[:：])\s*")
_LONGEST = 500
_READ = 200_000         # characters of the text


def _words(text: str) -> set[str]:
    return {_PARTICLE.sub("", w).lower() for w in _WORD.findall(text)}


def _apart(text: str, start: int, end: int, cuts=_CUTS) -> list[tuple[int, int]]:
    if end - start <= _LONGEST or not cuts:
        return [(start, min(end, start + _LONGEST))] if text[start:end].strip() else []
    at = [start, *(m.end() for m in cuts[0].finditer(text, start, end)), end]
    return [piece for a, b in zip(at, at[1:]) for piece in _apart(text, a, b, cuts[1:])]


def _depth(line: str, table: bool) -> tuple[int, int]:
    """How deep a line stands in the order of a text: headings, titles in bold or with a colon, plain lines, items by their indent. table: it goes on with one."""
    if m := re.match(r"(#+)\s", line):
        return 0, len(m[1])
    if m := _ITEM.match(line):
        return 3, 2 * len(m[1].expandtabs(4)) + (not m[2][0].isdigit())         # points below a numbered line belong to it
    if line.lstrip().startswith("|"):
        return (4, 0) if table else (3, 0)
    return (1, 0) if _TITLE.fullmatch(line) else (2, 0)


def _above(text: str, lines: list[tuple[int, int]]) -> list[list[int]]:
    """For each line those it stands under. Without `not this time:` above it an item reads like a wish."""
    open_, out, table = [], [], False
    for i, (a, b) in enumerate(lines):
        line = text[a:min(b, a + _LONGEST)]
        depth = _depth(line, table)
        table = line.lstrip().startswith("|")
        while open_ and open_[-1][0] >= depth:
            open_.pop()
        out.append([j for _, j in open_])
        open_.append((depth, i))
    return out


def passages_about(text: str, about: str, room: int) -> str:
    """Those lines of `text` that share the rarest words with `about`, word for word and in their order, each with the lines it stands under, as far as there is room. "" when nothing in it stands out."""
    text = text[:_READ]
    lines = [m.span() for m in re.finditer(r"[^\r\n]+", text) if not m[0].isspace()]
    parts, first, line_of = [], [], []
    for n, (a, b) in enumerate(lines):
        first.append(len(parts))
        parts += _apart(text, a, b)
        line_of += [n] * (len(parts) - len(line_of))
    under = _above(text, lines)
    held, wanted = [_words(text[a:b]) for a, b in parts], _words(about)
    known = Counter(w for words in held for w in words & wanted)
    score = lambda i: sum(1 / known[w] for w in held[i] & wanted)
    taken: set[int] = set()
    for i in sorted(range(len(parts)), key=score, reverse=True):
        new = {i, *(first[n] for n in (*under[line_of[i]], line_of[i]))} - taken        # the beginning of a line that was taken apart says what the rest of it is
        size = sum(parts[j][1] - parts[j][0] + 3 for j in new)
        if score(i) < 0.5 or size > room:         # words that stand in every other line say nothing
            break
        taken |= new
        room -= size
    out, end = "", 0
    for a, b in (parts[i] for i in sorted(taken)):
        between = text[end:a]
        out += (between if out and not between.strip() else "\n…\n" if out else "") + text[a:b]
        end = b
    return out.strip()
