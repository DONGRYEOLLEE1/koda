"""Pictures in the conversation and beside it, as the cells and the messages the terminal gets."""
from __future__ import annotations

import asyncio
import base64
import re
import struct
import zlib
from pathlib import Path
from types import SimpleNamespace

import pytest

pytest.importorskip("textual")

from textual.app import App
from textual.containers import VerticalScroll
from textual.events import Paste
from textual.widgets import Static

from koda.tui import pictures, viewer
from koda.tui.pictures import _MARKS, Picture, Pictures, cells_for, drawn_by, is_new
from koda.tui.viewer import Viewer


def png(path: Path, width: int, height: int) -> Path:
    part = lambda kind, data: struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))
    rows = b"".join(b"\0" + bytes(3 * width) for _ in range(height))
    path.write_bytes(b"\x89PNG\r\n\x1a\n" + part(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)) + part(b"IDAT", zlib.compress(rows)) + part(b"IEND", b""))
    return path


class Screen(App):
    CSS = ".pictures { height: auto; } VerticalScroll { scrollbar-size-vertical: 0; }"

    def __init__(self, *paths: Path, apart: bool = False) -> None:
        """apart: each stands below a text that fills the window."""
        super().__init__()
        self.paths, self.apart, self.chosen = paths, apart, []

    def compose(self):
        with VerticalScroll():
            for path in self.paths if self.apart else ():
                yield Static("\n" * 19)
                yield Pictures([path])
            if not self.apart:
                yield Pictures(self.paths)

    def on_mount(self) -> None:
        self.shown = self.query(Pictures).first()

    def on_pictures_chosen(self, message: Pictures.Chosen) -> None:
        self.chosen.append(message.path.name)


def cells(widget) -> dict[int, list]:
    """{number of a picture: [(line, column, row of the picture, column of the picture)]}"""
    out: dict[int, list] = {}
    for y in range(widget.size.height):
        x = 0
        for segment in widget.render_line(y):
            if segment.text.startswith("\U0010eeee"):
                r, g, b = segment.style.color.triplet
                out.setdefault(r << 16 | g << 8 | b, []).append((y, x, _MARKS.index(segment.text[1]), _MARKS.index(segment.text[2])))
            x += segment.cell_length
    return out


def text(widget) -> list[str]:
    return [widget.render_line(y).text.rstrip() for y in range(widget.size.height)]


class Terminal(list):
    """What it is sent, and what of it it still keeps."""

    @property
    def kept(self) -> dict[int, tuple[int, int]]:
        out = {}
        for sequence in self:
            keys = dict(key.split("=") for key in re.match(r"\x1b_G([^;\x1b]*)", sequence)[1].split(","))
            if keys["a"] == "T":
                out[int(keys["i"])] = int(keys["c"]), int(keys["r"])
            else:
                del out[int(keys["i"])]
        return out


@pytest.fixture
def ghostty(monkeypatch):
    """A terminal that can draw them."""
    sent = Terminal()
    monkeypatch.setattr(pictures, "drawn_by", lambda app: True)
    monkeypatch.setattr(pictures, "_cell", lambda: (8.0, 16.0))
    monkeypatch.setattr(pictures, "_tell", lambda app, sequence: sent.append(sequence))
    monkeypatch.setattr(Picture, "_held", {})
    return sent


# --- in the conversation ---

@pytest.mark.parametrize("size, small, large", [
    ((1280, 800), (32, 10), (100, 31)), ((390, 844), (9, 10), (37, 40)), ((2000, 200), (48, 2), (100, 5)), ((4000, 10), (48, 1), (100, 1)), ((3, 4000), (1, 10), (1, 235)),
    ((1280, 5000), (5, 10), (100, 195)), ((390, 3353), (2, 10), (46, 197)),        # a long page: as wide as there is room, and it scrolls
    ((40, 30), (5, 2), (5, 2)),                 # a small one is as large as on its page
])
def test_a_picture_keeps_its_proportions(ghostty, size, small, large):
    assert cells_for(size, 48, 10) == small and cells_for(size, 100, 40, scrolls=True) == large


def test_letters_are_as_large_on_every_screen(ghostty, monkeypatch):
    # With twice the pixels a cell takes twice as many of them, and the picture as many cells as before.
    before = [cells_for(size, 82, 47, scrolls=True) for size in ((390, 844), (390, 3353), (1280, 5000))]
    monkeypatch.setattr(pictures, "_cell", lambda: (16.0, 32.0))
    assert [cells_for(size, 82, 47, scrolls=True) for size in ((390, 844), (390, 3353), (1280, 5000))] == before == [(43, 47), (46, 197), (82, 160)]


def test_the_marks_are_those_of_the_protocol():
    assert len(_MARKS) == len(set(_MARKS)) == 297 and _MARKS[:3] == ["\u0305", "\u030d", "\u030e"] and _MARKS[-1] == "\U0001d244"


def test_every_piece_stands_in_its_place(tmp_path, ghostty):
    async def go():
        app = Screen(png(tmp_path / "desktop.png", 1280, 800), png(tmp_path / "mobile.png", 390, 844), png(tmp_path / "chart.png", 900, 300))
        async with app.run_test(size=(80, 40)) as pilot:
            await pilot.pause()
            for (columns, rows), pieces in zip([(32, 10), (9, 10), (48, 8)], cells(app.shown).values()):
                y, x = pieces[0][:2]
                assert [(a - y, b - x) for a, b, *_ in pieces] == [(r, c) for *_, r, c in pieces] == [(r, c) for r in range(rows) for c in range(columns)]
            assert ghostty.kept == dict(zip(cells(app.shown), [(32, 10), (9, 10), (48, 8)])) and len(ghostty) == 3
            lines = text(app.shown)         # two side by side, and the one there is no room for below them
            assert lines[10].split() == ["desktop", "mobile"] and lines[19] == "chart" and len(lines) == 20
    asyncio.run(go())


def test_a_narrow_window_gets_smaller_pictures_and_no_cut_ones(tmp_path, ghostty):
    async def go():
        app = Screen(png(tmp_path / "chart.png", 900, 300), png(tmp_path / "home.png", 1280, 800))
        async with app.run_test(size=(80, 40)) as pilot:
            await pilot.pause()
            await pilot.resize_terminal(30, 40)
            await pilot.pause()
            assert [max(x for _, x, *_ in pieces) < 30 for pieces in cells(app.shown).values()] == [True, True]
            assert list(ghostty.kept.values()) == [(30, 5), (30, 9)] and [line for line in text(app.shown) if line and "\U0010eeee" not in line] == ["chart", "home"]
    asyncio.run(go())


def test_names_can_be_told_apart(tmp_path, ghostty):
    names = ["checkout-mobile-before", "checkout-mobile-after", "하루치 지출을 달마다 견주어 보는 아주 긴 이름의 막대그래프"]

    async def go():
        app = Screen(*(png(tmp_path / f"{name}.png", 390, 844) for name in names))
        async with app.run_test(size=(60, 40)) as pilot:
            await pilot.pause()
            first, second = [line for line in text(app.shown) if line and "\U0010eeee" not in line]
            assert first.split() == names[:2] and second.endswith("…") and names[2].startswith(second[:-1].rstrip()) and len(second) > 20
    asyncio.run(go())


def test_the_terminal_gets_a_picture_whole_and_may_let_go_of_it(tmp_path, ghostty):
    noise = png(tmp_path / "a.png", 1280, 800)
    noise.write_bytes(noise.read_bytes() + bytes(i * 7 % 251 for i in range(9000)))

    async def go():
        app = Screen(noise)
        async with app.run_test() as pilot:
            await pilot.pause()
            parts = re.findall(r"\x1b_G(.*?);(.*?)\x1b\\", ghostty[0])
            assert base64.b64decode("".join(data for _, data in parts)) == noise.read_bytes() and all(len(data) <= 4096 for _, data in parts)
            number, = cells(app.shown)
            assert parts[0][0] == f"a=T,U=1,f=100,i={number},c=32,r=10,q=2,m=1"
            assert [keys for keys, _ in parts[1:]] == ["q=2,m=1"] * (len(parts) - 2) + ["q=2,m=0"]        # and never an answer, which would be typed into the prompt
            await app.shown.remove()
            assert ghostty[-1] == f"\x1b_Ga=d,d=I,i={number},q=2\x1b\\" and not Picture._held
    asyncio.run(go())


def test_a_picture_goes_to_the_terminal_when_it_is_seen(tmp_path, ghostty, monkeypatch):
    # A session with a hundred of them opened over a slow line would stand still, Ctrl+Q included, until all had gone through.
    async def go():
        app = Screen(*(png(tmp_path / f"{n}.png", 1200, 300) for n in range(9)), apart=True)
        async with app.run_test(size=(60, 20)) as pilot:
            await pilot.pause()
            assert not ghostty
            monkeypatch.setattr(pictures, "_HELD", 4 * 1200 * 300 * 4)      # and more than so many the terminal does not keep
            for n, pictured in enumerate(app.query(Pictures)):
                pictured.scroll_visible(animate=False)
                await pilot.pause()
                assert len(ghostty) == n + 1 + max(0, n - 3) and len(ghostty.kept) == min(n + 1, 4) and pictured.shown[0]._number in ghostty.kept
            app.shown.scroll_visible(animate=False)         # it was let go of, and is there again
            await pilot.pause()
            assert app.shown.shown[0]._number == list(ghostty.kept)[-1] and len(ghostty.kept) == 4
    asyncio.run(go())


def test_pictures_the_terminal_has_no_room_for_are_named_and_leave_no_hole(tmp_path, ghostty, monkeypatch):
    async def go():
        app = Screen(*(png(tmp_path / f"{n}.png", 1200, 300) for n in range(12)))
        named = lambda: [y for y in app.shown._lines_in_sight() if "▣" in app.shown.render_line(y).text]
        async with app.run_test(size=(60, 30)) as pilot:
            await pilot.pause()
            assert len(ghostty.kept) == 5 and not named()
            scroll = app.query_one(VerticalScroll)
            monkeypatch.setattr(pictures, "_HELD", 6 * 1200 * 300 * 4)
            for y in (30, 54, 20, 0):            # those of the same group that are not in sight make room
                scroll.scroll_to(y=y, animate=False)
                await pilot.pause()
                assert len(ghostty.kept) <= 6 and not named()
            monkeypatch.setattr(pictures, "_HELD", 2 * 1200 * 300 * 4)
            scroll.scroll_to(y=54, animate=False)
            await pilot.pause()
            await pilot.pause()
            assert len(ghostty.kept) <= 6 and named()
    asyncio.run(go())


def test_a_click_asks_for_the_picture_under_the_mouse_once(tmp_path, ghostty):
    async def go():
        app = Screen(png(tmp_path / "desktop.png", 1280, 800), png(tmp_path / "mobile.png", 390, 844))
        async with app.run_test(size=(100, 40)) as pilot:
            await pilot.pause()
            for offset in ((5, 3), (36, 3), (80, 3)):       # beside them there is none
                await pilot.click(app.shown, offset=offset)
            await pilot.double_click(app.shown, offset=(36, 10))
            assert app.chosen == ["desktop.png", "mobile.png", "mobile.png"] and app.focused is not app.shown         # what is typed next is for the prompt
            app.shown.focus()
            await pilot.press("enter")
            assert app.chosen[3:] == ["mobile.png"]         # the newest
    asyncio.run(go())


def test_what_cannot_be_drawn_is_a_line_with_its_name(tmp_path, ghostty, monkeypatch):
    said, opened = [], []
    monkeypatch.setattr(pictures, "open_outside", lambda paths: opened.append([p.name for p in paths]) or len(opened) < 2)      # the second time over ssh
    monkeypatch.setattr(Screen, "notify", lambda self, message, **kw: said.append(message))
    whole = png(tmp_path / "whole.png", 1280, 800).read_bytes()
    for name, data in (("photo.jpg", b"\xff\xd8\xff"), ("logo.png", b"\xff\xd8\xff"), ("half.png", whole[:len(whole) // 2])):
        (tmp_path / name).write_bytes(data)
    paths = [*(tmp_path / name for name in ("photo.jpg", "logo.png", "half.png", "gone.png")), png(tmp_path / "long.png", 1, 10_001)]

    async def go():
        app = Screen(*paths)
        async with app.run_test(size=(100, 40)) as pilot:
            await pilot.pause()
            assert text(app.shown) == [f"▣ {name} · 눌러서 열기" for name in ("photo.jpg", "logo.png", "half.png · 1280×800", "gone.png", "long.png · 1×10001")] and not ghostty
            for y in (1, 3):
                await pilot.click(app.shown, offset=(5, y))
            await pilot.pause()
            assert app.chosen == []
    asyncio.run(go())
    assert opened == [["logo.png"], ["gone.png"]] and said == [str(paths[3])]


def test_only_what_looks_different_is_shown_again():
    shown = {}
    # home as it was, changed, and put back: the last one on the screen has to be what the page looks like
    assert [is_new(path, shown) for path in ("a/home.png", "a/home.png", "p/phone.png", "b/home.png", "p/phone.png", "a/home.png")] == [True, False, True, True, False, True]


@pytest.mark.parametrize("env, colors, drawn", [
    ({"TERM": "xterm-ghostty"}, "truecolor", True), ({"TERM": "xterm-kitty"}, "truecolor", True),
    ({"TERM": "xterm-256color", "TERM_PROGRAM": "ghostty"}, "truecolor", False),        # a terminal of an editor that was started from Ghostty says that too
    ({"TERM": "xterm-ghostty"}, "256", False),                              # another color is another number
    ({"TERM": "xterm-ghostty", "NO_COLOR": ""}, "truecolor", False),
    ({"TERM": "xterm-256color", "TERM_PROGRAM": "vscode"}, "truecolor", False), ({"TERM": "xterm-256color", "TERM_PROGRAM": "Apple_Terminal"}, "truecolor", False),
    *[({"TERM": "xterm-ghostty", name: "1"}, "truecolor", False) for name in ("TMUX", "STY", "ZELLIJ", "NVIM", "VIM_TERMINAL")],
])
def test_only_a_terminal_that_can_draw_them_is_sent_pictures(monkeypatch, env, colors, drawn):
    for name in ("TERM", "TERM_PROGRAM", "NO_COLOR", "TMUX", "STY", "ZELLIJ", "NVIM", "VIM_TERMINAL"):
        monkeypatch.delenv(name, raising=False)
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    assert drawn_by(SimpleNamespace(is_headless=False, no_color="NO_COLOR" in env, console=SimpleNamespace(color_system=colors))) is drawn


# --- beside it ---

class Beside(App):
    CSS = "#viewer { width: 1fr; height: 1fr; border: round white; scrollbar-gutter: stable; scrollbar-size-vertical: 1; }"
    closed = False

    def compose(self):
        yield Viewer()

    def on_viewer_closed(self) -> None:
        self.closed = True


def test_the_viewer_turns_and_follows_the_newest(tmp_path, ghostty, monkeypatch):
    opened = []
    monkeypatch.setattr(pictures, "open_outside", lambda paths: opened.append([p.name for p in paths]) or True)
    home, phone, page = png(tmp_path / "home.png", 1280, 800), png(tmp_path / "phone.png", 390, 844), png(tmp_path / "page.png", 1280, 5000)

    async def go():
        app = Beside()
        async with app.run_test(size=(103, 42)) as pilot:
            view = app.query_one(Viewer)
            large = view._large
            view.show([home, phone])
            view.focus()
            await pilot.pause()
            assert view.path == phone and str(view.border_title) == "이미지 2/2 · phone · 390×844" and large.size == (37, 40)
            view.grows([home, phone, page])         # the agent goes on, and somebody watches
            await pilot.pause()
            assert view.path == page and large.size == (100, 195) and view.max_scroll_y == 155 and list(ghostty.kept.values()) == [(100, 195)]
            pieces = cells(large)
            assert [(y, x) for y, x, *_ in next(iter(pieces.values()))] == [(r, c) for *_, r, c in next(iter(pieces.values()))]
            await pilot.press("down", "pagedown")
            assert view.scroll_offset.y > 20
            await pilot.press("left", "left", "left")
            await pilot.pause(viewer._SETTLED_S * 2)
            assert len(ghostty) == 5            # phone, page and home, and nothing of what was only passed by
            assert view.path == home and view.scroll_offset.y == 0 and str(view.border_title).startswith("이미지 1/3 ·")
            view.grows([home, phone, page, tmp_path / "gone.png"])          # who has gone back stays there
            assert view.path == home and str(view.border_title).startswith("이미지 1/4 ·")
            await pilot.press("enter")
            await pilot.press("right", "right", "right")
            await pilot.pause(viewer._SETTLED_S * 2)
            assert opened == [["home.png"]] and "그릴 수 없습니다" in text(large)[0] and not ghostty.kept
            await pilot.press("escape")
            assert app.closed
            view.show([home, page])
            await pilot.pause()
            await pilot.press("end")
            await pilot.pause(0.3)
            assert view.scroll_offset.y > 100
            view.hide()
            view.show([home, page])             # looked at anew, from its beginning
            await pilot.pause()
            assert view.scroll_offset.y == 0
            view.hide()
            await pilot.press("left")           # it was on its way when the viewer was closed
            view.action_newer()
            assert not ghostty.kept and view.path is None
    asyncio.run(go())


def test_the_viewer_draws_anew_once_the_window_has_settled(tmp_path, ghostty):
    async def go():
        app = Beside()
        async with app.run_test(size=(103, 42)) as pilot:
            app.query_one(Viewer).show([png(tmp_path / "home.png", 1280, 800)])
            await pilot.pause()
            for width in range(102, 60, -6):            # somebody drags its edge
                await pilot.resize_terminal(width, 42)
            await pilot.pause(viewer._SETTLED_S * 2)
            assert list(ghostty.kept.values()) == [(63, 20)] and len(ghostty) <= 5
            await pilot.click("#viewer", offset=(66 - 3 - 4, 41))           # what stands in the frame can be clicked
            assert app.closed
    asyncio.run(go())


# --- in koda ---

@pytest.fixture
def drawing(ghostty, monkeypatch, tmp_path):
    """koda in such a terminal, with an agent that shows a page, a phone and, once it may go on, the page as it has become."""
    from test_tui import _make_app, _result
    monkeypatch.setattr("koda.tui.app.drawn_by", lambda app: True)
    go_on, files = [], []
    for name, folder, size in (("home", "a", (1280, 800)), ("phone", "p", (390, 844)), ("home", "b", (1280, 800))):
        (tmp_path / folder).mkdir()
        files.append(png(tmp_path / folder / f"{name}.png", *size))

    async def fake(task, ws, approver, on_token, on_phase, **kw):
        for path in files[:2]:
            on_phase(f"picture:{path}")
        while not go_on:            # it runs in a thread of its own
            await asyncio.sleep(0.02)
        on_phase(f"picture:{files[2]}")
        return _result(final="다 그렸습니다.")
    app = _make_app(tmp_path, fake)
    app.go_on, app.files = go_on, files
    return app


def hidden(app) -> set[str]:
    return {part for part in ("#main", "#session_panel") if not app.query_one(part).display}


def test_a_picture_is_opened_beside_the_conversation(drawing, ghostty):
    from test_tui import _submit, _turn_done, _wait

    async def go():
        async with drawing.run_test(size=(120, 40)) as pilot:
            view, prompt = drawing.query_one(Viewer), drawing.query_one("#prompt")
            assert await _wait(pilot, lambda: drawing.query("FooterKey")) and "이미지" not in [key.description for key in drawing.query("FooterKey")]
            await pilot.press("ctrl+o")
            assert not view.display         # there is none yet
            await _submit(pilot, "그려줘")
            assert await _wait(pilot, lambda: drawing.query(Pictures) and len(drawing.query(Pictures).last().shown) == 2)
            assert await _wait(pilot, lambda: "이미지" in [key.description for key in drawing.query("FooterKey")])
            small = drawing.query(Pictures).last()
            await pilot.click(small, offset=(3, 3))
            assert await _wait(pilot, lambda: view.path == drawing.files[0] and view._large.picture is not None)
            assert view.has_focus and hidden(drawing) == {"#session_panel"} and view.region.width == 60
            await pilot.click(small, offset=(3, 3))         # once more on the same one
            assert await _wait(pilot, lambda: not view.display) and prompt.has_focus and hidden(drawing) == set()
            await pilot.press("ctrl+o")
            assert await _wait(pilot, lambda: view.path == drawing.files[1])
            drawing.go_on.append(True)
            assert await _wait(pilot, lambda: _turn_done(drawing)() and view.path == drawing.files[2])
            await pilot.press(*"ok")            # what is written goes to the prompt from here too
            assert prompt.text == "ok" and prompt.has_focus and view.display
            await pilot.press("escape")
            assert not view.display and len(ghostty.kept) == len(drawing.files)
            await pilot.press("ctrl+o", "ctrl+q")
        assert not ghostty.kept
    asyncio.run(go())


def test_a_picture_gives_way_to_a_question_where_there_is_no_room_for_both(drawing, ghostty):
    from test_tui import _submit, _wait
    from koda.tui.question import confirmation

    async def go():
        async with drawing.run_test(size=(140, 40)) as pilot:
            view = drawing.query_one(Viewer)
            await _submit(pilot, "그려줘")
            assert await _wait(pilot, lambda: drawing._pictures())
            await pilot.press("ctrl+o")
            for width, away in ((90, {"#main", "#session_panel"}), (140, {"#session_panel"}), (200, set())):
                await pilot.resize_terminal(width, 40)
                assert await _wait(pilot, lambda: hidden(drawing) - {"#session_panel"} == away - {"#session_panel"}) and view.display
            ask = lambda: drawing._ask(drawing._active, lambda then: confirmation("지우기", "a", "삭제", then), lambda answer: None)
            ask()
            assert await _wait(pilot, lambda: drawing.query_one("#prompt").has_focus) and view.display
            await pilot.press("escape")             # the picture first, because its frame says so too, and it is the one that loses nothing
            assert not view.display and drawing._active.question is not None
            await pilot.press("escape", "ctrl+o")
            assert await _wait(pilot, lambda: view.display and drawing._active.question is None)
            await pilot.resize_terminal(90, 40)
            assert await _wait(pilot, lambda: "#main" in hidden(drawing))
            ask()
            assert await _wait(pilot, lambda: not view.display and "#main" not in hidden(drawing) and drawing.query_one("#prompt").has_focus)
            await pilot.press("ctrl+o")            # but whoever wants to see it before the answer can
            assert await _wait(pilot, lambda: view.display and view.has_focus and "#main" in hidden(drawing))
            await pilot.press("escape")
            assert await _wait(pilot, lambda: not view.display and drawing._active.question is not None and drawing.query_one("#prompt").has_focus)
            await pilot.resize_terminal(140, 40)
            await pilot.press("ctrl+o")
            assert await _wait(pilot, lambda: view.display)
            await pilot.resize_terminal(90, 40)         # and no edge that is dragged takes a question out of sight
            assert await _wait(pilot, lambda: not view.display and "#main" not in hidden(drawing))
            await pilot.pause()
            drawing.query_one("#prompt").focus()
            await pilot.press("escape", "ctrl+o")
            assert await _wait(pilot, lambda: view.display)
            await pilot.press("x")
            assert not view.display and drawing.query_one("#prompt").text == "x"
            drawing.go_on.append(True)
    asyncio.run(go())


def test_an_enter_for_a_picture_that_a_card_has_pushed_away_is_no_yes(tmp_path, ghostty, monkeypatch):
    from test_tui import _asked, _make_app, _result, _submit, _wait
    from koda.agent.calls import in_thread
    from koda.tui.question import Choice
    monkeypatch.setattr("koda.tui.app.drawn_by", lambda app: True)
    monkeypatch.setattr("koda.tui.app._TYPING_PAUSE_S", 0.05)
    monkeypatch.setattr("koda.tui.question.A_MOMENT_S", 0)
    go_on, record, home = [], [], png(tmp_path / "home.png", 1280, 800)

    async def fake(task, ws, approver, on_token, on_phase, **kw):
        on_phase(f"picture:{home}")
        while not go_on:
            await asyncio.sleep(0.02)
        record.append(await in_thread(approver, "run_command", {"command": "touch x"}))
        return _result(final="끝")

    async def go():
        app = _make_app(tmp_path, fake)
        async with app.run_test(size=(90, 30)) as pilot:
            await _submit(pilot, "그려줘")
            assert await _wait(pilot, lambda: app._pictures())
            await pilot.press("ctrl+o")
            assert await _wait(pilot, lambda: "#main" in hidden(app))
            go_on.append(True)
            await _asked(pilot)
            await pilot.press("enter", "enter")
            await pilot.pause()
            assert record == [] and not app.query_one(Viewer).display and not app.query("Choice.-chosen")
            await pilot.press("1")
            await pilot.pause()
            assert [c.id for c in app.query(Choice) if c.has_class("-chosen")] == ["approve"]
            await pilot.press("enter")
            assert await _wait(pilot, lambda: record == [True])
    asyncio.run(go())


def test_a_picture_keeps_the_keys_when_the_turn_ends(drawing, ghostty):
    # Its frame says that Enter opens the original. With the keys taken away it would send what stands half-written in the prompt.
    from test_tui import _submit, _turn_done, _wait

    async def go():
        async with drawing.run_test(size=(140, 40)) as pilot:
            await _submit(pilot, "그려줘")
            assert await _wait(pilot, lambda: drawing._pictures())
            drawing.query_one("#prompt").text = "half"
            await pilot.press("ctrl+o")
            drawing.go_on.append(True)
            assert await _wait(pilot, _turn_done(drawing))
            await pilot.pause()
            assert drawing.query_one(Viewer).has_focus and drawing.query_one("#prompt").text == "half"
            drawing.post_message(Paste(" pasted"))          # what is pasted goes to the prompt from here too
            await pilot.pause()
            assert drawing.query_one("#prompt").text.replace("half", "") == " pasted" and drawing.query_one("#prompt").has_focus
    asyncio.run(go())


def test_the_conversation_stands_where_it_stood_when_a_picture_opens_and_closes(tmp_path, ghostty, monkeypatch):
    from test_tui import ToolEnd, ToolStart, _make_app, _result, _submit, _turn_done, _wait
    monkeypatch.setattr("koda.tui.app.drawn_by", lambda app: True)
    files = [png(tmp_path / f"p{n}.png", 1280, 800) for n in range(6)]
    words = "여러 줄로 이어지는 긴 말이라 창의 너비가 바뀌면 줄 수도 바뀐다. " * 6

    async def fake(task, ws, approver, on_token, on_phase, **kw):
        post = kw["extra_callbacks"][0]._post
        for path in files:
            on_token(f"{words}\n\n{words}")
            post(ToolStart(path.name, "render_page", "a.html"))
            post(ToolEnd(path.name, "Rendered", name="render_page"))
            on_phase(f"picture:{path}")
        on_token(words)
        return _result(final=words)

    async def go():
        app = _make_app(tmp_path, fake)
        async with app.run_test(size=(170, 40)) as pilot:
            await _submit(pilot, "그려줘")
            assert await _wait(pilot, _turn_done(app))
            conv, small = app._active.conv, app.query(Pictures)[2]
            conv.release_anchor()
            conv.scroll_to(y=small.virtual_region.y - 12, animate=False)
            await pilot.pause()
            row = small.region.y
            await pilot.click(small, offset=(4, 3))
            await pilot.pause(0.3)
            assert app.query_one(Viewer).display and abs(small.region.y - row) <= 1
            await pilot.press("escape")
            await pilot.pause(0.3)
            assert not app.query_one(Viewer).display and abs(small.region.y - row) <= 6
            conv.scroll_end(animate=False)          # and at the end it stays at the end
            conv.anchor()
            await pilot.press("ctrl+o")
            await pilot.pause(0.3)
            assert conv.is_vertical_scroll_end
    asyncio.run(go())


def test_the_key_for_a_picture_is_named_in_a_session_that_is_opened_again(tmp_path, ghostty, monkeypatch):
    from harness import calls, says
    from langchain_core.messages import ToolMessage
    from test_tui import _make_app, _wait
    from koda.artifacts import ArtifactStore
    from koda.session import Session
    monkeypatch.setattr("koda.tui.app.drawn_by", lambda app: True)
    saved = Session(tmp_path)
    kept = ArtifactStore(saved.root, saved.id).picture(png(tmp_path / "a.png", 1280, 800).read_bytes(), "home")
    n = saved.transcript.user("그려줘").n
    saved.transcript.ai(calls(("render_page", {"target": "a.html"}), text="그립니다."))
    saved.transcript.tool(ToolMessage("Rendered", tool_call_id=saved.transcript.entries[-1].data["calls"][0]["id"], name="render_page", additional_kwargs={"pictures": [str(kept)]}))
    saved.transcript.ai(says("끝"))
    saved.transcript.end()
    saved.add_turn("그려줘", "끝")
    saved.turns[-1]["request"] = n
    saved.save()

    async def go():
        app = _make_app(tmp_path, None, session=Session.load(tmp_path, saved.id))
        async with app.run_test(size=(120, 40)) as pilot:
            assert await _wait(pilot, lambda: app.query(Pictures) and "이미지" in [key.description for key in app.query("FooterKey")])
            await pilot.press("ctrl+b", "ctrl+o", "ctrl+b", "escape")
            await pilot.pause()
            assert app.query_one("#session_panel").display          # as the user has left it, and not as it stood when the picture came
    asyncio.run(go())


def test_pictures_belong_to_the_steps_they_stand_below(tmp_path, ghostty):
    # The one a sub-agent has made comes with its report, and the agent's own look at it stands below its own step.
    from test_tui import ToolEnd, ToolStart, _make_app, _result, _submit, _turn_done, _wait
    theirs, own = png(tmp_path / "theirs.png", 100, 100), png(tmp_path / "own.png", 100, 100)

    async def fake(task, ws, approver, on_token, on_phase, **kw):
        post = kw["extra_callbacks"][0]._post
        post(ToolStart("0", "delegate", "화면", starts="0"))
        post(ToolEnd("0", "다 됐다", name="delegate"))
        on_phase(f"picture:{theirs}")
        post(ToolStart("1", "render_page", "a.html"))
        post(ToolEnd("1", "Rendered", name="render_page"))
        on_phase(f"picture:{own}")
        return _result(final="끝")

    async def go():
        app = _make_app(tmp_path, fake)
        async with app.run_test(size=(120, 40)) as pilot:
            await _submit(pilot, "해줘")
            assert await _wait(pilot, _turn_done(app))
            drawn = [w for w in app._active.conv.children if type(w).__name__ in ("CrewGroup", "ProcessGroup", "Pictures")]
            assert [[p.path.stem for p in w.shown] if isinstance(w, Pictures) else type(w).__name__ for w in drawn] == ["CrewGroup", ["theirs"], "ProcessGroup", ["own"]]
    asyncio.run(go())


def test_answers_with_pictures_stand_side_by_side_and_open_large(tmp_path, ghostty, monkeypatch):
    from test_question import Choice, Previews, Q, _asked, card, in_thread
    from test_tui import _make_app, _result, _submit, _turn_done, _wait
    monkeypatch.setattr(Q, "A_MOMENT_S", 0)
    monkeypatch.setattr("koda.tui.app._TYPING_PAUSE_S", 0.05)
    files, record = [png(tmp_path / f"{name}.png", 900, 600) for name in ("left", "right")], []

    async def fake(task, ws, approver, on_token, on_phase, **kw):
        record.append((await in_thread(kw["ask"], "어느 쪽이 좋아요?", [("왼쪽 정렬", "", str(files[0])), ("가운데", "", str(files[1]))]), kw["inbox"]()))
        return _result(final="끝")

    async def go():
        app = _make_app(tmp_path, fake)
        async with app.run_test(size=(170, 40)) as pilot:
            await _submit(pilot, "골라줘")
            await _asked(pilot)
            await pilot.pause(0.1)
            shown = card(app).query_one(Previews)
            [line] = shown._lines(shown.content_size.width)
            assert [place.picture.path for place in line] == files and all(place.columns > 12 for place in line)          # beside each other, to be compared
            names = "".join(s.text for s in shown.render_line(shown.size.height - 1))
            assert "1 왼쪽 정렬" in names and "2 가운데" in names and card(app).max_scroll_y == 0 and card(app).query(Choice).last().region.bottom <= card(app).region.bottom
            await pilot.click(shown, offset=(line[0].width + 5, 2))
            large = app.query_one(Viewer)
            assert await _wait(pilot, lambda: large.display and large.path == files[1]) and "2 가운데" in str(large.border_title)        # the number that answers, and not that of the picture
            await pilot.press("left")
            assert await _wait(pilot, lambda: large.path == files[0])
            await pilot.press("escape")
            assert await _wait(pilot, lambda: not large.display) and not record           # that was for the picture
            await pilot.press("2", "enter")
            assert await _wait(pilot, _turn_done(app)) and record == [(None, ["어느 쪽이 좋아요?\n→ 가운데"])]
    asyncio.run(go())
