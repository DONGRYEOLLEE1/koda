"""A picture beside the conversation, as large as there is room for it."""
from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path

from rich.segment import Segment
from textual.containers import VerticalScroll
from textual.content import Content
from textual.message import Message
from textual.strip import Strip

from ..words import phrase
from .pictures import Drawing, Picture, cells_for, show_outside

_SETTLED_S = 0.12       # A window that is being dragged has many sizes, and the terminal gets the picture anew for each


class _Large(Drawing):
    picture: Picture | None = None
    cells = (0, 0)

    def lay_out(self) -> None:
        """There is no room for it beside all the small ones that are seen."""
        self.cells, self.styles.width, self.styles.height = (0, 0), "100%", 1
        super().lay_out()

    def render_line(self, y: int) -> Strip:
        columns, rows = self.cells
        if columns:
            out = self.picture.pieces(y, columns, rows) if y < rows else []
        else:
            out = [Segment(phrase("viewer.too_large") if self.picture is not None and not y else "", self.rich_style)]
        return Strip(out).adjust_cell_length(self.size.width, self.rich_style)


class Viewer(VerticalScroll):
    """Shows one of the pictures of a conversation. Its keys work while it has the focus, and what can be clicked stands in its frame."""

    class Closed(Message):
        pass

    BINDINGS = [("left", "older", phrase("viewer.older")), ("right", "newer", phrase("viewer.newer")), ("enter", "outside", phrase("viewer.outside")), ("escape", "close", phrase("viewer.close"))]

    def __init__(self) -> None:
        self._large = _Large()
        super().__init__(self._large, id="viewer")
        self.display = False
        self._paths: list[Path] = []
        self._names: Sequence[str] = ()
        self._at = 0
        self._place = (0, 0)        # in which the picture was drawn
        self._read: Path | None = None          # the one that is being looked at, however far down
        self._settling = None
        self.border_subtitle = Content.from_markup(phrase("viewer.keys"))

    @property
    def path(self) -> Path | None:
        """The picture that is shown."""
        return self._paths[self._at] if self.display and self._paths else None

    def show(self, paths: list[Path], path: Path | None = None, names: Sequence[str] = ()) -> None:
        """This one of them, or the newest. names: of answers to a question, which have a number and no name of a file."""
        self._paths, self._names, self._at = paths, names, paths.index(path) if path in paths else len(paths) - 1
        self.display = True
        self._draw()

    def grows(self, paths: list[Path]) -> None:
        """Whoever looks at the newest goes on doing so, and whoever has gone back stays there."""
        newest = self._at == len(self._paths) - 1
        self.show(paths, None if newest else self.path)

    def hide(self) -> None:
        self.display, self._read = False, None
        self.take_back()

    def take_back(self) -> None:
        if self._large.picture is not None:
            self._large.picture.take_back()
        self._large.picture, self._large.cells = None, (0, 0)

    def _draw(self) -> None:
        if (path := self.path) is None or not self.size:        # it has just come up. on_resize goes on
            return
        large, place = self._large, self.scrollable_content_region.size
        if large.picture is None or large.picture.path != path or self._place != place:
            self.take_back()
            large.picture, self._place = Picture(path, large), place
            if large.picture.drawn:
                large.cells = cells_for(large.picture.size, place.width, place.height, scrolls=True)
            large.styles.width, large.styles.height = large.cells if large.picture.drawn else ("100%", 1)
            large.refresh(layout=True)
            if path != self._read:
                self.scroll_home(animate=False)
            self._read = path
        self._tell()

    def _tell(self) -> None:
        picture = self._large.picture
        size = " · {}×{}".format(*picture.size) if picture is not None and picture.path == self.path and picture.size else ""
        self.border_title = Content(phrase("viewer.title", at=self._at + 1, all=len(self._paths), name=self._names[self._at] if self._names else self.path.stem, size=size))

    def _settle(self) -> None:
        if self._settling is not None:
            self._settling.stop()
        self._settling = self.set_timer(_SETTLED_S, self._draw)

    def on_resize(self) -> None:
        if self._large.picture is None:
            self._draw()
        else:
            self._settle()

    def on_unmount(self) -> None:
        self.take_back()

    def _turn(self, step: int) -> None:
        if self.path is None:           # a key that was on its way when it was closed
            return
        self._at = min(max(self._at + step, 0), len(self._paths) - 1)
        self._tell()
        self._settle()          # who turns quickly past ten pictures wants the last one

    def action_older(self) -> None:
        self._turn(-1)

    def action_newer(self) -> None:
        self._turn(1)

    def action_outside(self) -> None:
        if self.path is not None:
            show_outside(self.app, [self.path])

    def action_close(self) -> None:
        self.post_message(self.Closed())
