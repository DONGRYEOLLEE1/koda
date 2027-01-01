"""Pictures in the conversation: what the agent has rendered or looked at.

A terminal with the graphics protocol of kitty takes a picture once and draws a piece of it in every cell with a certain character, whose color is the
number of the picture and whose two marks are the row and the column of the piece. To Textual that is text, so it scrolls, is covered and goes like any other.
https://sw.kovidgoyal.net/kitty/graphics-protocol/#unicode-placeholders
"""
from __future__ import annotations

import base64
import fcntl
import math
import os
import random
import struct
import subprocess
import sys
import termios
from collections.abc import Iterable
from contextlib import suppress
from dataclasses import dataclass
from itertools import count
from pathlib import Path
from typing import NamedTuple

from rich.cells import cell_len, set_cell_size
from rich.color import Color
from rich.segment import Segment
from rich.style import Style
from textual.events import Click
from textual.geometry import Region, Size
from textual.message import Message
from textual.strip import Strip
from textual.widget import Widget

from ..screen.store import image_size, png_size
from ..words import phrase

_PIECE = "\U0010eeee"
_MARKS = [chr(n) for part in """305 30D-30E 310 312 33D-33F 346 34A-34C 350-352 357 35B 363-36F 483-487 592-595 597-599 59C-5A1 5A8-5A9 5AB-5AC 5AF 5C4 610-617 657-65B 65D-65E
    6D6-6DC 6DF-6E2 6E4 6E7-6E8 6EB-6EC 730 732-733 735-736 73A 73D 73F-741 743 745 747 749-74A 7EB-7F1 7F3 816-819 81B-823 825-827 829-82D 951 953-954
    F82-F83 F86-F87 135D-135F 17DD 193A 1A17 1A75-1A7C 1B6B 1B6D-1B73 1CD0-1CD2 1CDA-1CDB 1CE0 1DC0-1DC1 1DC3-1DC9 1DCB-1DCC 1DD1-1DE6 1DFE 20D0-20D1
    20D4-20D7 20DB-20DC 20E1 20E7 20E9 20F0 2CEF-2CF1 2DE0-2DFF A66F A67C-A67D A6F0-A6F1 A8E0-A8F1 AAB0 AAB2-AAB3 AAB7-AAB8 AABE-AABF AAC1 FE20-FE26 10A0F
    10A38 1D185-1D189 1D1AA-1D1AD 1D242-1D244""".split()
          for ends in [[int(end, 16) for end in part.split("-")]] for n in range(ends[0], ends[-1] + 1)]        # in the protocol's order, one for each row and column
_COLUMNS, _ROWS = 48, 10        # cells of a small picture at most. See viewer.py for a large one
_LONGEST, _LARGEST = 10_000, 16_000_000         # pixels of a side, which is the limit of the protocol's terminals, and of the whole
_HELD = 300_000_000             # bytes of pixels. Above 320 MB these terminals let go of the oldest pictures without a word
_LINE = 17                      # pixels a line of text takes on a web page
_GAP = 2
_numbers = count(random.randrange(1, 1 << 23))        # they are colors, so they have 24 bits


def drawn_by(app) -> bool:
    """Whether the terminal can draw them. It says so by TERM: asked about the protocol, some that know only its older parts say yes too, and show signs in
    place of the picture, and a terminal that was started from another has its TERM_PROGRAM. Programs with a terminal of their own can pass TERM on, and not
    the picture. And a color that is changed is another number."""
    known = os.environ.get("TERM") in ("xterm-ghostty", "xterm-kitty")
    between = any(name in os.environ for name in ("TMUX", "STY", "ZELLIJ", "NVIM", "VIM_TERMINAL"))
    return known and not between and not app.is_headless and not app.no_color and app.console.color_system == "truecolor"


def _can_be_sent(data: bytes) -> bool:
    """The protocol takes no other kind, and nobody would say that a picture was refused: there would be a hole in the conversation."""
    size = png_size(data)
    return size is not None and b"IEND\xaeB`\x82" in data and max(size) <= _LONGEST and math.prod(size) <= _LARGEST


def _cell() -> tuple[float, float]:
    """(width, height) of a cell in pixels of the screen."""
    with suppress(OSError, ValueError, AttributeError):
        rows, columns, x, y = struct.unpack("HHHH", fcntl.ioctl(sys.__stdin__.fileno(), termios.TIOCGWINSZ, bytes(8)))
        if rows and columns and x and y:
            return x / columns, y / rows
    return 8.0, 16.0


def cells_for(size: tuple[int, int], columns: int, rows: int, scrolls: bool = False) -> tuple[int, int]:
    """(columns, rows) for a picture of so many pixels in a place of so many cells. It gets no larger than where the letters of a page are those of the terminal.
    scrolls: the place does. There a long page is as wide as it can be, for as a whole it would lose its letters."""
    (width, height), (x, y) = size, _cell()
    wide = min(columns * x / width, y / _LINE)
    scale = min(wide, rows * y / height)
    if scrolls and scale < 0.6 * wide:
        scale = wide
    scale = min(scale, len(_MARKS) * x / width, len(_MARKS) * y / height)
    return max(1, round(width * scale / x)), max(1, round(height * scale / y))


def open_outside(paths: Iterable[Path]) -> bool:
    """In the viewer of the system. False when that is on another computer than the person."""
    if os.environ.get("SSH_CONNECTION") or sys.platform != "darwin" and not (os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")):
        return False
    try:
        for command in [["open", *map(str, paths)]] if sys.platform == "darwin" else [["xdg-open", str(p)] for p in paths]:
            subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
    except OSError:
        return False
    return True


def is_new(path: str, shown: dict[str, str]) -> bool:
    """Whether a picture shows anything else than the last one of its name. A page that has not changed is rendered again and again, and one that is put back as
    it was has to be seen once more. shown: name -> path."""
    folder, _, name = path.rpartition("/")
    before, shown[name] = shown.get(name), path
    return before != path


def show_outside(app, paths: list[Path]) -> None:
    if not open_outside(paths):
        app.notify("\n".join(map(str, paths)), title=phrase("picture.files"))


def _tell(app, sequence: str) -> None:
    if app._driver is not None:
        app._driver.write(sequence)


class Picture:
    """A picture in a widget. The terminal gets it when it is first seen there, and keeps it until somebody says that it may go."""

    _held: dict[int, Picture] = {}      # by the terminal, the oldest first. All widgets share the room it has for them

    def __init__(self, path: Path, widget: Widget) -> None:
        self.path, self.size, self._widget = path, image_size(path), widget
        self._number, self._cells = 0, (0, 0)
        self.drawn = False              # else only its name can be shown
        with suppress(OSError):
            self.drawn = drawn_by(widget.app) and _can_be_sent(path.read_bytes())

    def pieces(self, row: int, columns: int, rows: int) -> list[Segment]:
        """Of one row of a picture that takes so many cells, one for each of them, so that nothing cuts between a sign and its marks."""
        if self._cells != (columns, rows):
            self.take_back()
            if not self._make_room():
                self.drawn = False          # there would be a hole in the conversation. Its name is shown
                self._widget.call_later(self._widget.lay_out)
                return [Segment(" " * columns, Style())]          # Textual's monochrome filter needs a style even on a blank row
            self._send(columns, rows)
        color = Style(color=Color.from_rgb(self._number >> 16, self._number >> 8 & 255, self._number & 255))
        return [Segment(_PIECE + _MARKS[row] + _MARKS[column], color) for column in range(columns)]

    def _send(self, columns: int, rows: int) -> None:
        """Without an answer (q=2), which would come in as keys."""
        app = self._widget.app
        if app._exit:           # the terminal would keep it
            return
        with suppress(OSError):
            text = base64.b64encode(self.path.read_bytes()).decode()
            self._number, self._cells = next(_numbers), (columns, rows)
            parts = [text[at:at + 4096] for at in range(0, len(text), 4096)]
            head = f"a=T,U=1,f=100,i={self._number},c={columns},r={rows},"
            _tell(app, "".join(f"\x1b_G{head * (i == 0)}q=2,m={int(i + 1 < len(parts))};{part}\x1b\\" for i, part in enumerate(parts)))
            self._held[self._number] = self

    def _make_room(self) -> bool:
        """For this one. What goes comes again when it is seen again. False when all that is held is seen now."""
        room = _HELD - sum(math.prod(p.size) * 4 for p in (self, *self._held.values()))
        for old in [p for p in self._held.values() if room < 0 and not p._widget.sees(p)]:
            if room < 0:
                room += math.prod(old.size) * 4
                old.take_back()
                old._widget.refresh()
        return room >= 0 or not self._held

    def take_back(self) -> None:
        if self._held.pop(self._number, None):
            _tell(self._widget.app, f"\x1b_Ga=d,d=I,i={self._number},q=2\x1b\\")
        self._number, self._cells = 0, (0, 0)

    @classmethod
    def take_all_back(cls) -> None:
        for picture in list(cls._held.values()):
            picture.take_back()


class _Place(NamedTuple):
    picture: Picture
    columns: int            # 0: only its name
    rows: int
    width: int              # with its name


class Drawing(Widget):
    """A widget with pictures."""

    ALLOW_SELECT = False

    def sees(self, picture: Picture) -> bool:
        """Whether any part of a picture stands in the window now."""
        return bool(self._lines_in_sight())

    def _lines_in_sight(self) -> range:
        """Of the widget, by the last drawing of the window."""
        region, clip = self.screen._compositor.visible_widgets.get(self, (Region(), Region())) if self.is_attached else (Region(), Region())
        seen = region.intersection(clip)
        return range(seen.y - region.y, seen.bottom - region.y)

    def lay_out(self) -> None:
        self.refresh(layout=True)


class Pictures(Drawing):
    """The pictures of one group of steps, small and side by side, with their names below them. In a terminal that cannot draw them a line for each."""

    @dataclass
    class Chosen(Message):
        """Somebody wants to see this one larger."""

        pictures: Pictures
        path: Path

    BINDINGS = [("enter", "open", phrase("picture.enlarge"))]
    FOCUS_ON_CLICK = False      # who has looked at one goes on writing
    can_focus = True
    _rows = _ROWS       # of cells, at most

    def __init__(self, paths: Iterable[Path] = ()) -> None:
        super().__init__(classes="pictures")
        self.tooltip = phrase("picture.click_enlarges")
        self._first = paths
        self._places: dict[int, list[list[_Place]]] = {}        # by the width there is
        self.shown: list[Picture] = []

    def on_mount(self) -> None:
        self.add(self._first)

    def add(self, paths: Iterable[Path]) -> None:
        self.shown += [Picture(path, self) for path in paths]
        self.lay_out()

    def on_unmount(self) -> None:
        for picture in self.shown:
            picture.take_back()

    def lay_out(self) -> None:
        self._places.clear()
        super().lay_out()

    def sees(self, picture: Picture) -> bool:
        seen, y = self._lines_in_sight(), 0
        for line in self._lines(self.content_size.width):
            if any(place.picture is picture for place in line):
                return y < seen.stop and seen.start < y + self._height(line)
            y += self._height(line)
        return False

    # --- where they stand ---

    def _place(self, picture: Picture, width: int) -> _Place:
        if not picture.drawn:
            return _Place(picture, 0, 0, width)
        columns, rows = cells_for(picture.size, min(_COLUMNS, width), self._rows)
        return _Place(picture, columns, rows, max(columns, min(cell_len(self.name_of(picture)), _COLUMNS, width)))

    def _lines(self, width: int) -> list[list[_Place]]:
        """The pictures next to each other as far as there is room. One without a picture has a line of its own."""
        if width not in self._places:
            out: list[list[_Place]] = []
            for place in (self._place(picture, width) for picture in self.shown):
                line = out[-1] if out else []
                if line and place.columns and line[-1].columns and sum(p.width + _GAP for p in line) + place.width <= width:
                    line.append(place)
                else:
                    out.append([place])
            self._places[width] = out
        return self._places[width]

    @staticmethod
    def _height(line: list[_Place]) -> int:
        return max(place.rows for place in line) + 1

    def get_content_height(self, container: Size, viewport: Size, width: int) -> int:
        return sum(map(self._height, self._lines(width)))

    def _at(self, x: int, y: int) -> Picture | None:
        for line in self._lines(self.content_size.width):
            if y < self._height(line):
                for place in line:
                    if x < place.width:
                        return place.picture
                    x -= place.width + _GAP
                return None
            y -= self._height(line)
        return None

    # --- drawing ---

    def render_line(self, y: int) -> Strip:
        width, quiet = self.content_size.width, self.rich_style
        for line in self._lines(width):
            if y < self._height(line):
                out = [segment for place in line for segment in (*self._part(place, y, self._height(line) - 1, quiet), Segment(" " * _GAP, quiet))]
                return Strip(out).adjust_cell_length(width, quiet)
            y -= self._height(line)
        return Strip.blank(width, quiet)

    def name_of(self, picture: Picture) -> str:
        return picture.path.stem

    def line_of(self, picture: Picture) -> str:
        """Where only a line can stand for it."""
        return picture.path.name

    def _part(self, place: _Place, row: int, rows: int, quiet: Style) -> list[Segment]:
        picture, columns, height, width = place
        if row == rows:
            size = " · {}×{}".format(*picture.size) if picture.size else ""
            name = self.name_of(picture) if columns else phrase("picture.click_opens", name=self.line_of(picture), size=size)
            return [Segment(set_cell_size(name, width) if cell_len(name) <= width else set_cell_size(name, width - 1) + "…", quiet)]
        if row >= height:
            return [Segment(" " * width, quiet)]
        return [*picture.pieces(row, columns, height), Segment(" " * (width - columns), quiet)]

    # --- opening ---

    def _open(self, picture: Picture) -> None:
        if picture.drawn:
            self.post_message(self.Chosen(self, picture.path))
        else:
            show_outside(self.app, [picture.path])

    def on_click(self, event: Click) -> None:
        inside = event.get_content_offset(self)
        if event.chain == 1 and inside is not None and (picture := self._at(*inside)):
            self._open(picture)

    def action_open(self) -> None:
        if self.shown:
            self._open(self.shown[-1])


class Previews(Pictures):
    """What the answers of a question look like, each with its number."""

    can_focus = False

    def __init__(self, pictures: list[tuple[str, Path]]) -> None:
        self._names = [name for name, _ in pictures]
        super().__init__([path for _, path in pictures])

    def name_of(self, picture: Picture) -> str:
        return self._names[self.shown.index(picture)]

    line_of = name_of

    def fit(self, rows: int) -> None:
        """Into a window of so many. The question and its answers have to be seen too."""
        self._rows = max(3, min(_ROWS, rows // 3 - 2))
        self.lay_out()

    def _place(self, picture: Picture, width: int) -> _Place:
        """All of them side by side, to be compared. What cannot be drawn has a line of its own, which says how it opens."""
        many = max(1, len(self.shown))
        return super()._place(picture, max(12, (width - _GAP * (many - 1)) // many) if picture.drawn else width)
