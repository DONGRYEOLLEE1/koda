from __future__ import annotations

import asyncio

import pytest
from langchain_core.messages import AIMessage
from langchain_core.tools import ToolException

from koda.screen import store
from koda.tools.vision import make_vision_tools
from koda.workspace import Workspace


class _Model:
    """Answers with what it was given, or fails with it."""

    def __init__(self, answer="사진이다"):
        self.answer, self.seen = answer, []

    async def ainvoke(self, messages):
        self.seen.append(messages[0].content)
        if isinstance(self.answer, Exception):
            raise self.answer
        return AIMessage(self.answer)


@pytest.fixture
def look(tmp_path_factory, monkeypatch):
    """Asks the tool about a picture."""
    temp = tmp_path_factory.mktemp("temp").resolve()
    monkeypatch.setattr("koda.tools.sandbox._temp_folders", lambda: [temp])
    ws = Workspace(tmp_path_factory.mktemp("ws"))

    def ask(path, model=None, question=""):
        ask.model = model or _Model()
        return asyncio.run(make_vision_tools(ws, ask.model)[0].ainvoke({"path": path, "question": question}))

    def fails(*args):
        with pytest.raises(ToolException) as e:
            ask(*args)
        return str(e.value)

    ask.ws, ask.temp, ask.fails = ws, temp, fails
    return ask


def test_a_picture_is_described_in_words(look):
    (look.ws.root / "shot.jpg").write_bytes(b"jpg")
    assert look("shot.jpg", _Model("1. 제목이 있다\n2. 버튼이 파랗다"), "버튼 색은?") == "1. 제목이 있다\n2. 버튼이 파랗다"
    (words, image), = look.model.seen
    assert "Question: 버튼 색은?" in words["text"] and image["image_url"]["url"].startswith("data:image/jpeg;base64,")
    assert look("shot.jpg", _Model("Temporary failure in name resolution")) == "Temporary failure in name resolution"          # a screenshot of that very error


def test_a_screen_koda_has_rendered_can_be_looked_at(look):
    (store.renders_dir(look.ws) / "before.png").write_bytes(b"png")
    assert look(".koda/renders/before.png") == look(str(look.ws.root / ".koda/renders/before.png")) == "사진이다"
    (look.ws.root / ".koda" / "x.png").write_bytes(b"png")
    assert "can be read" in look.fails(".koda/x.png") and look.model.seen == []


def test_a_picture_from_elsewhere_goes_through_the_temp_folder_and_not_into_the_project(look):
    assert "Copy it to `/tmp`" in look.fails("~/Desktop/bug.png")
    (look.temp / "bug.png").write_bytes(b"png")
    assert look(f"{look.temp}/bug.png") == "사진이다"


@pytest.mark.parametrize("path", ["note.txt", "big.png", "none.png", "../x.png", "{temp}/note.txt", "{temp}/big.png"])
def test_what_is_no_picture_never_reaches_the_model(look, monkeypatch, path):
    monkeypatch.setattr(store, "MAX_IMAGE_BYTES", 4)
    for folder in (look.ws.root, look.temp):
        (folder / "note.txt").write_text("a")
        (folder / "big.png").write_bytes(b"12345")
    assert look.fails(path.format(temp=look.temp)) and look.model.seen == []


@pytest.mark.parametrize("answer, said", [
    (RuntimeError("Error code: 500 -\n you may need to provide the mmproj"), "Analyzing the image has failed (RuntimeError: Error code: 500 - you may need to provide the mmproj)"),
    (TimeoutError(), "Analyzing the image has failed (TimeoutError"), ("", "The answer about the image is empty"),
])
def test_a_failure_is_told_in_the_words_of_the_server(look, answer, said):
    (look.ws.root / "shot.png").write_bytes(b"png")
    assert look.fails("shot.png", _Model(answer)).startswith(said)
