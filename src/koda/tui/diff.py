"""How a change of a file looks on the screen, wherever it stands: in the question about an edit, in the conversation, and below the step of a sub-agent."""
from __future__ import annotations

from collections.abc import Iterator
from itertools import pairwise
from typing import NamedTuple

from rich.cells import cell_len, get_character_cell_size, split_graphemes
from rich.segment import Segment
from rich.style import Style
from textual.color import Color
from textual.content import Content
from textual.selection import Selection
from textual.strip import Strip
from textual.visual import Visual
from textual.widget import Widget
from textual.widgets import Static

from ..diffs import Row, rows
from .colors import QUIET, of_terminal, readable

_TAB = 4            # cells


class _Look(NamedTuple):
    line: Style
    number: Style
    part: Style         # of a line, where it differs from the one it replaces


def _looks(theme: dict[str, str]) -> dict[str, _Look]:
    """The colors of a theme by the sign of a line. Those of the terminal cannot be mixed with anything."""
    def look(name: str) -> _Look:
        if of_terminal(theme):
            line = Style(color=theme[name].removeprefix("ansi_"))
            return _Look(line, line, line + Style(underline=True))
        color, ground, text = (Color.parse(theme[it]) for it in (name, "background", "foreground"))
        line, part = ground.blend(color, .16), ground.blend(color, .42)
        on = lambda its, ground: Style(color=readable(its, [ground]).rich_color, bgcolor=ground.rich_color)
        return _Look(on(text, line), on(Color.parse(theme[f"text-{name}"]), line), on(text, part))
    quiet = Style(color=theme[QUIET].removeprefix("ansi_"))
    return {"+": look("success"), "-": look("error"), " ": _Look(Style(), quiet, quiet), "…": _Look(quiet, quiet, quiet)}


class _Line(NamedTuple):
    """One of the window."""
    row: Row
    start: int                  # what it has of the text of the row
    end: int
    cells: int
    tabs: dict[int, int]        # the cells that each tab fills


def _folded(row: Row, width: int) -> Iterator[_Line]:
    """A line in as many lines of the window as it needs. A word goes into the next one as a whole, because it can be the very thing that was changed, but not
    where that would leave half of the line empty."""
    text = row.text
    if "\t" not in text and (cells := cell_len(text)) <= width:
        yield _Line(row, 0, len(text), cells, {})
        return
    start, used, tabs, before = 0, 0, {}, ""
    word, in_front = 0, 0           # where the newest one begins, and the cells in front of it
    for at, _, cells in split_graphemes(text.replace("\t", " "))[0]:           # an emoji can be several letters, and wider than the first of them
        letter = text[at]
        if letter == "\t":
            cells = _TAB - used % _TAB
        if not (_of_a_word(letter) and _of_a_word(before)):
            word, in_front = at, used
        if used + cells > width and at > start:
            cut, left = (word, in_front) if 2 * in_front > width else (at, used)
            yield _Line(row, start, cut, left, tabs)
            start, used, tabs = cut, used - left, {}
            word, in_front = cut, 0
            cells = _TAB if letter == "\t" else cells
        if letter == "\t":
            tabs[at] = cells
        used += cells
        before = letter
    yield _Line(row, start, len(text), used, tabs)


def _of_a_word(letter: str) -> bool:
    """Chinese and Japanese have no spaces, and Korean can be cut between any two syllables."""
    return bool(letter) and (letter.isalnum() or letter == "_") and get_character_cell_size(letter) < 2


def chosen_ground(on: Widget) -> Style:
    """What the mouse has chosen, as Textual draws it in its own texts. Its style has a color for the letters too, in which they could not be seen."""
    return Style(bgcolor=on.screen.get_component_rich_style("screen--selection").bgcolor)


def _place(x: int, y: int) -> Style:
    """Tells Textual what the mouse points at."""
    return Style.from_meta({"offset": (x, y)})


def _chosen(line: _Line, span: tuple[int, int] | None) -> tuple[int, int]:
    """The part of a line the mouse was drawn over, as places in the text of its row. In front of the text stands one place more, for the number and the sign."""
    if span is None:
        return line.start, line.start
    first, last = span
    return min(line.end, line.start + max(0, first - 1)), line.end if last < 0 else min(line.end, line.start + max(0, last - 1))


class Diff(Visual):
    """Each line with its number, whole, however long it is, and the colors over the whole width. The mouse chooses text in it as anywhere else."""

    def __init__(self, diff: str, on: Widget) -> None:
        """on: the widget it stands in, whose app has a theme."""
        self.rows, self._on = rows(diff), on
        self.title: Content | None = None           # a line above it
        self._digits = max((len(str(row.number)) for row in self.rows if row.number), default=1)
        self._made: dict[int, list[_Line]] = {}         # for the last two widths, because a card is measured with its frame and without
        self._lines: list[_Line] = []           # those that stand on the screen

    def _made_for(self, width: int) -> list[_Line]:
        if width not in self._made:
            self._made = {**dict([*self._made.items()][-1:]), width: [line for row in self.rows for line in _folded(row, self._room(width))]}
        return self._made[width]

    def _room(self, width: int) -> int:
        return max(8, width - self._digits - 4)

    def get_optimal_width(self, rules, container_width: int) -> int:
        return container_width

    def get_height(self, rules, width: int) -> int:
        return len(self._made_for(width)) + bool(self.title)

    def render_strips(self, width: int, height: int | None, style, options) -> list[Strip]:
        base, room = style.rich_style, self._room(width)
        looks = {sign: _Look(*(base + its for its in look)) for sign, look in _looks(self._on.app.theme_variables).items()}
        chosen = chosen_ground(self._on) if options.selection else Style()
        strips = self.title.render_strips(width, 1, style, options) if self.title else []
        self._lines = self._made_for(width)
        for y, line in enumerate(self._lines, len(strips)):
            row, look = line.row, looks[line.row.sign]
            front = " " * (self._digits + 4) if line.start else f" {row.number or '':>{self._digits}} {row.sign if row.sign != '…' else '⋯'} "
            first, last = _chosen(line, options.selection.get_span(y) if options.selection else None)
            ends = {line.start, line.end, *(min(max(at, line.start), line.end) for at in (*row.part, first, last)), *(at + n for at in line.tabs for n in (0, 1))}
            number = look.number + _place(0, y)
            segments = [Segment(letter, number) for letter in front]
            for a, b in pairwise(sorted(ends)):
                its = (look.part if row.part[0] <= a < row.part[1] else look.line) + (chosen if first <= a < last else Style())
                segments.append(Segment(" " * line.tabs[a] if a in line.tabs else row.text[a:b], its + _place(1 + a - line.start, y)))
            segments.append(Segment(" " * (room - line.cells), look.line))
            strips.append(Strip(segments, len(front) + room).adjust_cell_length(width))
        return strips[:height]

    def taken(self, selection: Selection) -> str:
        """The text the mouse was drawn over, as it stands in the file. Where lines go as well as come, the signs say which is which."""
        title, found = [], []
        if self.title and (span := selection.get_span(0)):
            title = [self.title.plain[span[0]:None if span[1] < 0 else span[1]]]
        for y, line in enumerate(self._lines, bool(self.title)):
            if span := selection.get_span(y):
                first, last = _chosen(line, span)
                if line.start and found:
                    found[-1] = line.row, found[-1][1] + line.row.text[first:last]
                else:
                    found.append((line.row, line.row.text[first:last]))
        signs = {row.sign for row, _ in found} >= {"+", "-"}
        return "\n".join([*title, *(f"{row.sign} {text}" if signs or row.sign == "…" else text for row, text in found)])


class DiffView(Static):
    """Can show a Diff. What the mouse was drawn over Textual finds in its own texts alone."""

    def get_selection(self, selection: Selection) -> tuple[str, str] | None:
        shown = self.render()
        return (shown.taken(selection), "\n") if isinstance(shown, Diff) else super().get_selection(selection)
