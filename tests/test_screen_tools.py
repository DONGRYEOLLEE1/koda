from __future__ import annotations

import asyncio
import json
import struct
import zlib

import pytest
from harness import fails
from langchain_core.messages import HumanMessage

from koda.screen import store
from koda.screen.diff import VLM_ERROR_NOTE
from koda.screen.dom import DomBox
from koda.screen.render import RenderResult
from koda.screen.schema import ElementOut, ScreenParseOut
from koda.tools import screen as screen_tools
from koda.tools.screen import (
    CACHED_NOTE,
    DOM_ONLY_BETWEEN_RENDERS,
    EXTERNALLY_MODIFIED,
    NO_STRUCTURED_OUTPUT,
    STALE_NOTE,
    make_screen_tools,
)
from koda.tools.vision import OUTSIDE_WORKSPACE
from koda.workspace import Workspace



def png_bytes(w: int, h: int, salt: bytes = b"") -> bytes:
    ihdr = struct.pack(">IIBBBBB", w, h, 8, 6, 0, 0, 0)
    chunk = struct.pack(">I", len(ihdr)) + b"IHDR" + ihdr + struct.pack(">I", zlib.crc32(b"IHDR" + ihdr))
    return b"\x89PNG\r\n\x1a\n" + chunk + salt


def _out(*elements: dict, summary: str = "상단 내비게이션과 제목이 있는 페이지") -> ScreenParseOut:
    return ScreenParseOut(summary=summary, kind="page", elements=[ElementOut(**e) for e in elements])


_TWO = (
    {"type": "HEADING", "text": "오늘의 추천", "bbox": [40, 120, 420, 180]},
    {"type": "TEXT", "text": "본문", "bbox": [200, 120, 600, 180]},       # overlaps the heading
)


class _FakeVision:
    """with_structured_output stand-in: returns a fixed ScreenParseOut, None, or raises."""

    def __init__(self, result=None, exc: Exception | None = None, model_name: str = "fake-vl"):
        self.model_name = model_name
        self.result = result
        self.exc = exc
        self.calls = 0
        self.messages: list = []

    def with_structured_output(self, schema):
        outer = self

        class _Runnable:
            async def ainvoke(self, messages, config=None):
                outer.calls += 1
                outer.messages.append(messages)
                if outer.exc is not None:
                    raise outer.exc
                return outer.result

        return _Runnable()


@pytest.fixture(autouse=True)
def _isolate():
    store.clear_registry()
    yield
    store.clear_registry()


@pytest.fixture
def ws(tmp_path) -> Workspace:
    (tmp_path / "shots").mkdir()
    (tmp_path / "shots" / "bug.png").write_bytes(png_bytes(1280, 800))
    (tmp_path / "design.png").write_bytes(png_bytes(1280, 800, b"design"))
    return Workspace(tmp_path)


def _tools(ws, model=None):
    return {t.name: _Called(t) for t in make_screen_tools(ws, model or _FakeVision(_out(*_TWO)))}


class _Called:
    """A tool as the agent calls it, without a loop in every test."""

    def __init__(self, tool):
        self._tool = tool

    def ainvoke(self, args):
        return self._tool.ainvoke(args)

    def invoke(self, args):
        return asyncio.run(self.ainvoke(args))


def _render(ws, name: str, boxes: list[DomBox], source_digest: str = "src", salt: bytes = b"") -> None:
    meta = store.RenderMeta(target="site/index.html", source_digest=source_digest, viewport="1280x800")
    store.save_capture(ws, name, png_bytes(1280, 800, salt or name.encode()), boxes, (1280, 800), meta)


def _box(i: int, t: str, text: str, px: list[int]) -> DomBox:
    return DomBox(id=f"d{i}", tag=t.lower(), type=t, text=text, bbox_px=px, bbox=px)


def test_make_screen_tools_returns_the_three_tools_in_order(ws):
    assert [t.name for t in make_screen_tools(ws, _FakeVision())] == ["parse_screen", "render_page", "screen_diff"]


def test_no_new_vision_call_is_needed_for_identical_bytes_dom_or_saved_parses(ws):
    tools = {t.name: t for t in make_screen_tools(ws, None)}
    assert set(tools) == {"render_page", "screen_diff"}
    assert all("parse_screen" not in t.description for t in tools.values())
    assert "VISION_MODEL" in tools["screen_diff"].description
    diff = _Called(tools["screen_diff"])
    (ws.root / "copy.png").write_bytes((ws.root / "design.png").read_bytes())
    assert diff.invoke({"before": "copy.png", "after": "design.png"}) == "Equal · pixels identical"
    for name in ("before", "after"):
        _render(ws, name, [_box(1, "HEADING", "Title", [40, 120, 420, 180])])
    assert "DOM comparison" in diff.invoke({"before": ".koda/renders/before.png", "after": ".koda/renders/after.png"})
    images = {"before": "shots/bug.png", "after": "design.png"}
    assert "VISION_MODEL" in fails(diff, **images)
    model = _FakeVision(_out(*_TWO))
    parser = _tools(ws, model)["parse_screen"]
    for path in images.values():
        parser.invoke({"path": path})
    assert "VLM comparison" in diff.invoke(images)
    assert "VLM comparison" in diff.invoke({"before": ".koda/renders/src__shots_bug.parse.json", "after": ".koda/renders/src__design.parse.json"})
    (ws.root / "design.png").write_bytes(png_bytes(1280, 800, b"edited"))
    assert "VISION_MODEL" in fails(diff, **images)


def test_a_model_that_takes_no_images_hears_that_it_has_not_seen_the_page(ws, monkeypatch):
    def render(ws, target, viewport, name, *more):
        _render(ws, "page", [])
        png = ws.root / store.RENDERS_DIR / "page.png"
        return RenderResult("page", png, png.with_suffix(".dom.json"), png.with_suffix(".meta.json"), 1280, 800, (1280, 800))

    monkeypatch.setattr(screen_tools, "render", render)
    for model, said in ((None, True), (_FakeVision(), False)):
        tool = next(t for t in make_screen_tools(ws, model) if t.name == "render_page")
        assert ("You have not seen this picture" in asyncio.run(tool.ainvoke({"target": "index.html"}))) == said


# --- parse_screen ---

def test_parse_screen_saves_parse_and_formats_output(ws):
    model = _FakeVision(_out(*_TWO))
    out = _tools(ws, model)["parse_screen"].invoke({"path": "shots/bug.png"})
    lines = out.splitlines()

    assert lines[0] == "Elements: 2 · issues: 1 · size 1280x800 · saved in .koda/renders/src__shots_bug.parse.json"
    assert lines[1] == "Scene: 상단 내비게이션과 제목이 있는 페이지"
    assert lines[2] == 'e1 HEADING "오늘의 추천" [40,120,420,180]'
    assert lines[3] == 'e2 TEXT "본문" [200,120,600,180]'
    assert lines[4].startswith("Issue: overlap e1·e2 (") and lines[4].endswith("%)")
    assert len(lines) == 5

    saved = ws.root / ".koda" / "renders" / "src__shots_bug.parse.json"
    data = json.loads(saved.read_text(encoding="utf-8"))
    assert data["image"] == "shots/bug.png" and data["source"] == "image"
    assert data["image_sha256"] == store.file_sha256(ws.root / "shots" / "bug.png")
    assert store.registry_status(saved) == "fresh"

    # The vision call carries the prompt and the image as a data URL.
    assert model.calls == 1
    msg = model.messages[0][0]
    assert isinstance(msg, HumanMessage)
    assert "0 to 1000" in msg.content[0]["text"] and "no more than 80" in msg.content[0]["text"]
    assert msg.content[1]["image_url"]["url"].startswith("data:image/png;base64,")


def test_parse_screen_focus_is_appended_and_skips_the_cache(ws):
    model = _FakeVision(_out(*_TWO))
    tool = _tools(ws, model)["parse_screen"]
    tool.invoke({"path": "shots/bug.png"})
    tool.invoke({"path": "shots/bug.png", "focus": "가격 영역"})
    assert model.calls == 2
    assert model.messages[1][0].content[0]["text"] == model.messages[0][0].content[0]["text"] + "\nThis area or topic first, and with nothing of it left out: 가격 영역"


def test_parse_screen_reuses_the_cache_and_reparses_on_hash_mismatch(ws):
    model = _FakeVision(_out(*_TWO))
    tool = _tools(ws, model)["parse_screen"]

    first = tool.invoke({"path": "shots/bug.png"})
    second = tool.invoke({"path": "shots/bug.png"})
    assert model.calls == 1
    assert second.splitlines()[2] == CACHED_NOTE
    assert second.replace(CACHED_NOTE + "\n", "") == first

    (ws.root / "shots" / "bug.png").write_bytes(png_bytes(1280, 800, b"edited"))
    third = tool.invoke({"path": "shots/bug.png"})
    assert model.calls == 2 and CACHED_NOTE not in third


def test_cached_parse_recomputes_issues_with_the_current_rule(ws):
    # A parse stored by an older overlap rule may carry an empty issue list; the elements are the truth.
    model = _FakeVision(_out(*_TWO))
    tool = _tools(ws, model)["parse_screen"]
    first = tool.invoke({"path": "shots/bug.png"})
    assert first.splitlines()[0].startswith("Elements: 2 · issues: 1 · ")
    saved = ws.root / ".koda" / "renders" / "src__shots_bug.parse.json"
    data = json.loads(saved.read_text(encoding="utf-8"))
    data["issues"] = []
    saved.write_text(json.dumps(data), encoding="utf-8")
    store.clear_registry()                                # as if an earlier koda process wrote it

    out = tool.invoke({"path": "shots/bug.png"})

    assert model.calls == 1 and CACHED_NOTE in out
    assert out.splitlines()[0].startswith("Elements: 2 · issues: 1 · ")
    assert "Issue: overlap e1·e2" in out


def test_parse_screen_refuses_a_tampered_cached_parse_and_notes_an_old_one(ws):
    # Spec 7.3 V4 applies to the parse cache too: a parse.json edited behind koda's back (elements and issues
    # emptied, image_sha256 kept) must not be reused by parse_screen or screen_diff.
    model = _FakeVision(_out(*_TWO))
    tools = _tools(ws, model)
    tools["parse_screen"].invoke({"path": "shots/bug.png"})
    saved = ws.root / ".koda" / "renders" / "src__shots_bug.parse.json"
    data = json.loads(saved.read_text(encoding="utf-8"))
    data["elements"], data["issues"] = [], []
    saved.write_text(json.dumps(data), encoding="utf-8")
    assert store.registry_status(saved) == "modified"

    assert fails(tools["parse_screen"], path="shots/bug.png") == EXTERNALLY_MODIFIED
    assert fails(tools["screen_diff"], before="shots/bug.png", after="design.png") == EXTERNALLY_MODIFIED
    assert model.calls == 1

    store.clear_registry()                                # a parse left by an earlier koda process
    out = tools["parse_screen"].invoke({"path": "shots/bug.png"})
    assert out.splitlines()[2:4] == [CACHED_NOTE, STALE_NOTE] and out.splitlines()[0].startswith("Elements: 0 · ")
    model.result = _out(*_TWO)
    out = tools["screen_diff"].invoke({"before": "shots/bug.png", "after": "design.png"})
    assert out.splitlines()[1] == f"Note: type changed 0 · container differences 0 · {VLM_ERROR_NOTE} · from an earlier run"


def test_parse_screen_render_input_keeps_the_stem_and_marks_the_source(ws):
    store.save_png(ws, "after", png_bytes(640, 480))
    out = _tools(ws)["parse_screen"].invoke({"path": ".koda/renders/after.png"})
    assert out.splitlines()[0] == "Elements: 2 · issues: 1 · size 640x480 · saved in .koda/renders/after.parse.json"
    assert store.load_parse(ws.root / ".koda" / "renders" / "after.parse.json").source == "render"


def test_parse_screen_structured_none_and_image_rejection(ws):
    assert fails(_tools(ws, _FakeVision(result=None))["parse_screen"], path="shots/bug.png") == NO_STRUCTURED_OUTPUT

    rejected = Exception("Error code: 400 - {'error': 'image input is not supported by this model'}")
    rejected.status_code = 400
    out = fails(_tools(ws, _FakeVision(exc=rejected))["parse_screen"], path="shots/bug.png")
    assert out.startswith("Parsing the screen has failed (Exception: Error code: 400") and "image input is not supported by this model" in out and "VISION_MODEL" in out
    assert not (ws.root / ".koda" / "renders" / "src__shots_bug.parse.json").exists()




def test_parse_screen_path_errors(ws):
    tool = _tools(ws, _FakeVision(exc=AssertionError("must not be called")))["parse_screen"]
    assert fails(tool, path="../x.png") == OUTSIDE_WORKSPACE
    assert fails(tool, path="/etc/x.png") == OUTSIDE_WORKSPACE
    (ws.root / ".koda" / "sessions").mkdir(parents=True)
    (ws.root / ".koda" / "sessions" / "x.png").write_bytes(png_bytes(1, 1))
    assert fails(tool, path=".koda/sessions/x.png") != OUTSIDE_WORKSPACE
    (ws.root / "note.txt").write_text("x")
    assert "Image extension" in fails(tool, path="note.txt")
    assert "No such image file" in fails(tool, path="missing.png")


def test_parse_screen_refuses_an_externally_modified_render(ws):
    png = store.save_png(ws, "after", png_bytes(10, 10))
    png.write_bytes(png_bytes(10, 10, b"tampered"))
    assert fails(_tools(ws)["parse_screen"], path=".koda/renders/after.png") == EXTERNALLY_MODIFIED


def test_parse_screen_lists_at_most_eighty_elements(ws):
    many = [{"type": "TEXT", "text": f"t{i}", "bbox": [0, i * 10, 5, i * 10 + 5]} for i in range(85)]
    out = _tools(ws, _FakeVision(_out(*many)))["parse_screen"].invoke({"path": "shots/bug.png"})
    lines = out.splitlines()
    assert lines[0].startswith("Elements: 85 · issues: 0 · ")
    assert lines[2 + 80] == "... and 5 more" and len(lines) == 2 + 80 + 1


# --- screen_diff ---

def test_screen_diff_pixel_identical_needs_no_model(ws):
    (ws.root / "a.png").write_bytes(png_bytes(100, 100))
    (ws.root / "b.png").write_bytes(png_bytes(100, 100))
    model = _FakeVision(exc=AssertionError("must not be called"))

    out = _tools(ws, model)["screen_diff"].invoke({"before": "a.png", "after": "b.png"})

    assert out == "Equal · pixels identical"
    saved = ws.root / ".koda" / "renders" / "src__a__src__b.diff.json"
    data = json.loads(saved.read_text(encoding="utf-8"))
    assert data["method"] == "pixel" and data["pixel_identical"] is True and data["equal"] is True


def test_screen_diff_refuses_a_render_that_has_replaced_the_one_before(ws):
    _render(ws, "index", [_box(1, "HEADING", "제목", [40, 120, 420, 180])], "s1")
    out = fails(_tools(ws, _FakeVision())["screen_diff"], before=".koda/renders/index.png", after=".koda/renders/index.png")
    assert out.startswith("before and after are the same file") and "under different names" in out


def test_screen_diff_dom_path_for_two_renders(ws):
    _render(ws, "before", [_box(1, "HEADING", "제목", [40, 120, 420, 180]), _box(2, "BUTTON", "받기", [700, 600, 820, 660])], "s1")
    _render(ws, "after", [_box(1, "HEADING", "제목", [40, 120, 420, 180]), _box(2, "BUTTON", "받기", [700, 605, 820, 665])], "s2")
    model = _FakeVision(exc=AssertionError("must not be called"))
    tool = _tools(ws, model)["screen_diff"]

    out = tool.invoke({"before": ".koda/renders/before.png", "after": ".koda/renders/after.png"})

    assert out.splitlines() == [
        "Differences: 1 · DOM comparison · missing 0 · added 0 · text changed 0 · moved 1 (tolerance 2px)",
        "Moved: d2→d2 5",
    ]
    data = json.loads((ws.root / ".koda" / "renders" / "before__after.diff.json").read_text(encoding="utf-8"))
    assert data["method"] == "dom" and data["tolerance_px"] == 2 and data["source_identical"] is False

    # tolerance is px here, and the dom.json path is accepted as an input too
    out = tool.invoke({"before": ".koda/renders/before.dom.json", "after": ".koda/renders/after.png", "tolerance": 5})
    assert out == "Equal · DOM comparison · elements matched 2/2 · moved 0 · text changed 0 (tolerance 5px)"


def test_screen_diff_marks_identical_sources(ws):
    boxes = [_box(1, "HEADING", "제목", [40, 120, 420, 180])]
    _render(ws, "before", boxes, "same")
    _render(ws, "after", boxes, "same", salt=b"other-bytes")
    out = _tools(ws)["screen_diff"].invoke({"before": ".koda/renders/before.png", "after": ".koda/renders/after.png"})
    assert out == "Equal · DOM comparison · elements matched 1/1 · moved 0 · text changed 0 (tolerance 2px) · source identical (not evidence for a refactoring)"

    # pixel-identical renders of one source carry the mark as well
    _render(ws, "b2", boxes, "same", salt=b"same-bytes")
    _render(ws, "a2", boxes, "same", salt=b"same-bytes")
    assert _tools(ws)["screen_diff"].invoke({"before": ".koda/renders/b2.png", "after": ".koda/renders/a2.png"}) == \
        "Equal · pixels identical · source identical (not evidence for a refactoring)"


def test_screen_diff_vlm_path_when_one_side_is_a_workspace_image(ws):
    _render(ws, "after", [_box(1, "HEADING", "제목", [40, 120, 420, 180])])
    model = _FakeVision(_out(*_TWO))
    tool = _tools(ws, model)["screen_diff"]

    out = tool.invoke({"before": "design.png", "after": ".koda/renders/after.png"})
    lines = out.splitlines()

    assert lines[0] == "Equal · VLM comparison · elements matched 2/2 · moved 0 · text changed 0 (tolerance 30)"
    assert lines[1] == f"Note: type changed 0 · container differences 0 · {VLM_ERROR_NOTE}"
    assert model.calls == 2
    renders = ws.root / ".koda" / "renders"
    assert (renders / "src__design.parse.json").is_file() and (renders / "after.parse.json").is_file()
    assert (renders / "src__design__after.diff.json").is_file()

    # both parses are cached now: no new model call, and the tolerance is in the 0..1000 space
    out = tool.invoke({"before": "design.png", "after": ".koda/renders/after.png", "tolerance": 50})
    assert model.calls == 2 and out.splitlines()[0].endswith("(tolerance 50)")


def test_screen_diff_accepts_parse_json_inputs(ws):
    model = _FakeVision(_out(*_TWO))
    tools = _tools(ws, model)
    tools["parse_screen"].invoke({"path": "shots/bug.png"})
    model.result = _out({"type": "HEADING", "text": "오늘의 추천", "bbox": [40, 120, 420, 180]})
    tools["parse_screen"].invoke({"path": "design.png"})

    out = tools["screen_diff"].invoke({"before": ".koda/renders/src__shots_bug.parse.json", "after": ".koda/renders/src__design.parse.json"})

    assert model.calls == 2
    assert out.splitlines()[:3] == [
        "Differences: 1 · VLM comparison · missing 1 · added 0 · text changed 0 · moved 0 (tolerance 30)",
        f"Note: type changed 0 · container differences 0 · {VLM_ERROR_NOTE}",
        'Missing: e2 TEXT "본문" [200,120,600,180]',
    ]
    assert (ws.root / ".koda" / "renders" / "src__shots_bug__src__design.diff.json").is_file()


def test_screen_diff_size_mismatch_is_an_error_on_the_vlm_path(ws):
    (ws.root / "tall.png").write_bytes(png_bytes(1280, 1600))
    out = fails(_tools(ws)["screen_diff"], before="design.png", after="tall.png")
    assert out == "The images differ in size (1280x800 vs 1280x1600). Render them with the same viewport and full_page"

    # DOM comparison is in px, so differing sizes still proceed.
    _render(ws, "wide", [_box(1, "TEXT", "x", [0, 0, 10, 10])])
    store.save_capture(ws, "narrow", png_bytes(640, 480), [_box(1, "TEXT", "x", [0, 0, 10, 10])], (640, 480),
                       store.RenderMeta(target="site/index.html", viewport="640x480"))
    out = _tools(ws)["screen_diff"].invoke({"before": ".koda/renders/wide.png", "after": ".koda/renders/narrow.png"})
    assert out.startswith("Equal · DOM comparison")


def test_screen_diff_detects_external_modification_and_notes_stale_inputs(ws):
    boxes = [_box(1, "TEXT", "x", [0, 0, 10, 10])]
    _render(ws, "before", boxes, "s1")
    _render(ws, "after", boxes, "s2")
    tool = _tools(ws)["screen_diff"]
    # meta.json is what the "source identical" mark comes from, so a forged one is refused like the dom.json
    meta = store.meta_path(ws, "after")
    meta.write_text(json.dumps({"target": "site/index.html", "source_digest": "forged"}), encoding="utf-8")
    assert store.registry_status(meta) == "modified"
    assert fails(tool, before=".koda/renders/before.png", after=".koda/renders/after.png") == EXTERNALLY_MODIFIED

    _render(ws, "after", boxes, "s2")
    store.dom_path(ws, "after").write_text('{"image":"after.png","size":{"w":1280,"h":800},"boxes":[]}', encoding="utf-8")
    assert fails(tool, before=".koda/renders/before.png", after=".koda/renders/after.png") == EXTERNALLY_MODIFIED

    store.clear_registry()                                 # as if a previous koda process made the files
    assert "one capture" in fails(tool, before=".koda/renders/before.png", after=".koda/renders/after.png")
    _render(ws, "after", [], "s2")
    out = tool.invoke({"before": ".koda/renders/before.png", "after": ".koda/renders/after.png"})
    assert out.splitlines() == [
        "Differences: 1 · DOM comparison · missing 1 · added 0 · text changed 0 · moved 0 (tolerance 2px)",
        "Note: from an earlier run",
        'Missing: d1 TEXT "x" [0,0,10,10]',
    ]


def test_screen_diff_path_errors(ws):
    tool = _tools(ws, _FakeVision(exc=AssertionError("must not be called")))["screen_diff"]
    assert fails(tool, before="../x.png", after="design.png") == OUTSIDE_WORKSPACE
    assert fails(tool, before="design.png", after="/tmp/x.png") == OUTSIDE_WORKSPACE
    assert "missing.png" in fails(tool, before="design.png", after="missing.png")
    _render(ws, "after", [_box(1, "TEXT", "x", [0, 0, 10, 10])])
    assert fails(tool, before=".koda/renders/after.dom.json", after="design.png") == DOM_ONLY_BETWEEN_RENDERS


def test_screen_diff_rejects_parse_files_outside_renders(ws):
    # parse_screen only ever writes under .koda/renders/, so two hand-written parses elsewhere in the
    # workspace are not evidence and must not produce an "Equal" without a model call.
    parse = {"image": "x.png", "size": {"w": 10, "h": 10}, "scene": {"kind": "page", "summary": "s"},
             "elements": [{"id": "e1", "type": "TEXT", "text": "a", "bbox": [0, 0, 10, 10], "state": ""}],
             "issues": [], "image_sha256": "", "source": "image"}
    for name in ("before.parse.json", "after.parse.json"):
        (ws.root / name).write_text(json.dumps(parse), encoding="utf-8")
    tool = _tools(ws, _FakeVision(exc=AssertionError("must not be called")))["screen_diff"]
    assert fails(tool, before="before.parse.json", after="after.parse.json").startswith("A parse file is only found below .koda/renders/")
    assert not list((ws.root / ".koda" / "renders").glob("*.diff.json"))


def test_screen_diff_applies_size_limits_to_a_renders_sidecars(ws, monkeypatch):
    # A dom.json read through the PNG path gets the same byte and box caps as one passed directly.
    boxes = [_box(i, "TEXT", f"t{i}", [0, i, 1, i + 1]) for i in range(1, 4)]
    _render(ws, "small", boxes, "s1")
    _render(ws, "big", boxes, "s2")
    tool = _tools(ws, _FakeVision(exc=AssertionError("must not be called")))["screen_diff"]

    monkeypatch.setattr(store, "MAX_PARSE_BYTES", 100)
    assert fails(tool, before=".koda/renders/small.png", after=".koda/renders/big.png").startswith("The DOM file is too large")
    monkeypatch.setattr(store, "MAX_PARSE_BYTES", 2 * 1024 * 1024)

    monkeypatch.setattr(screen_tools, "MAX_DOM_BOXES", 2)
    assert fails(tool, before=".koda/renders/small.png", after=".koda/renders/big.png") == "Too many DOM boxes (3). At most 2."


def test_screen_diff_falls_back_to_vlm_when_a_render_has_no_dom(ws):
    store.save_png(ws, "old", png_bytes(1280, 800, b"old"))       # a render without dom.json
    _render(ws, "new", [_box(1, "TEXT", "x", [0, 0, 10, 10])])
    model = _FakeVision(_out(*_TWO))
    out = _tools(ws, model)["screen_diff"].invoke({"before": ".koda/renders/old.png", "after": ".koda/renders/new.png"})
    assert "VLM comparison" in out.splitlines()[0] and model.calls == 2


def test_focused_detail_has_its_own_path_and_cannot_supply_a_general_parse(ws):
    model = _FakeVision(_out(summary="all"))
    tool = _tools(ws, model)["parse_screen"]
    image = {"path": "design.png"}
    first = tool.invoke(image)
    model.result = _out(summary="one button")
    focused = tool.invoke({**image, "focus": "one button"})
    again = tool.invoke(image)
    assert "Scene: all" in first and "Scene: all" in again and CACHED_NOTE in again
    assert "Scene: one button" in focused and "one button" not in again and model.calls == 2
    report = ws.root / focused.splitlines()[0].split("saved in ")[1]
    assert report != store.parse_path(ws, "design.png") and store.load_parse(report).focus_sha256
    assert not store.load_parse(store.parse_path(ws, "design.png")).focus_sha256


def test_equal_image_bytes_do_not_conflate_sources_models_or_interpretations(ws, monkeypatch):
    paths = ["shots/bug.png", "shots_bug.png", "shots/bug.jpg"]
    for rel in paths[1:]:
        (ws.root / rel).write_bytes((ws.root / paths[0]).read_bytes())
    model = _FakeVision(_out(summary="old"))
    tool = _tools(ws, model)["parse_screen"]
    for rel in paths:
        assert CACHED_NOTE not in tool.invoke({"path": rel})
    for rel in paths:
        assert CACHED_NOTE in tool.invoke({"path": rel})
        assert store.load_parse(store.parse_path(ws, rel)).image == rel
    assert model.calls == len(paths)

    other = _FakeVision(_out(summary="new"), model_name="other-model")
    other.base_url = "https://host.test/v1?key=must-not-leak"
    tool = _tools(ws, other)["parse_screen"]
    assert "Scene: new" in tool.invoke({"path": paths[0]})
    assert "must-not-leak" not in store.parse_path(ws, paths[0]).read_text()
    other.base_url = "https://second.test/v1"
    assert CACHED_NOTE not in tool.invoke({"path": paths[0]})
    monkeypatch.setattr(screen_tools, "_parser_key", lambda: "new-interpretation")
    assert CACHED_NOTE not in tool.invoke({"path": paths[0]})
    assert other.calls == 3


@pytest.mark.parametrize("rendered", [False, True])
def test_parse_does_not_publish_a_result_if_its_source_changed(ws, rendered):
    if rendered:
        _render(ws, "page", [])
    path = ".koda/renders/page.png" if rendered else "design.png"

    class UpdatingVision:
        model_name = "test"

        def with_structured_output(self, _):
            return self

        async def ainvoke(self, messages):
            if rendered:
                # Even a byte-identical PNG can come from a new viewport.
                store.save_capture(ws, "page", (ws.root / path).read_bytes(), [], (1280, 800),
                                   store.RenderMeta(target="site/index.html", viewport="1280x500", full_page=True))
            else:
                (ws.root / path).write_bytes(png_bytes(1, 1))
            return _out(summary="too late")

    assert "changed during analysis" in fails(_tools(ws, UpdatingVision())["parse_screen"], path=path)
    assert not store.parse_path(ws, path).exists()


@pytest.mark.parametrize("side", ["page.png", "page.dom.json"])
def test_mixed_capture_is_not_equal_even_when_the_new_png_matches_the_other_side(ws, side):
    boxes = [_box(1, "TEXT", "same", [0, 0, 10, 10])]
    _render(ws, "before", boxes)
    _render(ws, "page", boxes)
    img = store.png_path(ws, "page")
    png = store.png_path(ws, "before").read_bytes()
    store.save_png(ws, "page", png)
    assert all(store.registry_status(path) == "fresh" for path in [img, store.dom_path(ws, "page"), store.meta_path(ws, "page")])
    model = _FakeVision(exc=AssertionError("must not be called"))
    tools = _tools(ws, model)
    args = {"before": ".koda/renders/before.png", "after": ".koda/renders/" + side}
    assert "one capture" in fails(tools["screen_diff"], **args)
    assert "one capture" in fails(tools["parse_screen"], path=".koda/renders/page.png")
    store.save_dom(ws, "page", boxes, (1280, 800))
    store.clear_registry()
    assert "one capture" in fails(tools["screen_diff"], **args)
    assert not list(img.parent.glob("*.diff.json")) and not model.calls
    _render(ws, "page", [_box(1, "TEXT", "different", [0, 0, 10, 10])])
    assert "text changed 1" in tools["screen_diff"].invoke(args)


@pytest.mark.parametrize("missing", ["dom", "meta"])
def test_missing_member_of_a_capture_cannot_pass_as_a_plain_image(ws, missing):
    for name in ("before", "after"):
        _render(ws, name, [], salt=b"same")
    store.render_path(ws, "after", f".{missing}.json").unlink()
    store.clear_registry()
    assert "one capture" in fails(_tools(ws)["screen_diff"], before=".koda/renders/before.png", after=".koda/renders/after.png")


def test_legacy_captures_can_show_differences_but_unbound_dom_cannot_prove_equality(ws):
    for name in ("before", "after"):
        png = store.save_png(ws, name, png_bytes(1280, 800, name.encode()))
        store.save_dom(ws, name, [], (1280, 800))
        store.save_meta(ws, name, store.RenderMeta(target="index.html", png_sha256=store.file_sha256(png)))
    store.clear_registry()
    diff = _tools(ws)["screen_diff"]
    args = {"before": ".koda/renders/before.png", "after": ".koda/renders/after.png"}
    assert "one capture" in fails(diff, **args)
    store.save_dom(ws, "after", [_box(1, "TEXT", "added", [0, 0, 10, 10])], (1280, 800))
    assert "added 1" in diff.invoke(args)


@pytest.mark.parametrize("comparison", ["pixel_identical_result", "diff_dom"])
def test_diff_rechecks_both_captures_before_publishing(ws, monkeypatch, comparison):
    boxes = [_box(1, "TEXT", "title", [0, 0, 10, 10])]
    for name in ("before", "after"):
        _render(ws, name, boxes, salt=b"same" if comparison == "pixel_identical_result" else b"")
    compare = getattr(screen_tools, comparison)

    def replacing(*args, **kwargs):
        result = compare(*args, **kwargs)
        assert result.equal
        _render(ws, "before", [], salt=b"new")
        return result

    monkeypatch.setattr(screen_tools, comparison, replacing)
    before, after = ".koda/renders/before.png", ".koda/renders/after.png"
    assert "changed during analysis" in fails(_tools(ws)["screen_diff"], before=before, after=after)
    assert not store.diff_path(ws, before, after).exists()


def test_cached_dimensions_must_match_the_actual_image(ws):
    model = _FakeVision(_out(*_TWO))
    tool = _tools(ws, model)["parse_screen"]
    tool.invoke({"path": "design.png"})
    path = store.parse_path(ws, "design.png")
    data = json.loads(path.read_text())
    data["size"] = {"w": 128, "h": 80}
    path.write_text(json.dumps(data))
    store.clear_registry()
    report = tool.invoke({"path": "design.png"})
    assert model.calls == 2 and CACHED_NOTE not in report and "1280x800" in report
