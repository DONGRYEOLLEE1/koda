from __future__ import annotations

import asyncio

import pytest
from langchain_core.messages import AIMessage

from koda.screen import store
from koda.tools import vision
from koda.tools.vision import make_vision_tools
from koda.workspace import Workspace


class _Model:
    """Answers with what it was given, or fails with it."""

    max_tokens = 16384

    def __init__(self, answer="사진이다"):
        self.answer, self.seen = answer, []

    def model_copy(self, update):
        self.limit = update["max_tokens"]
        return self

    async def ainvoke(self, messages):
        self.seen.append(messages[0].content)
        if isinstance(self.answer, Exception):
            raise self.answer
        return AIMessage(self.answer)


@pytest.fixture
def look(tmp_path, monkeypatch):
    """Asks the tool about a picture of the workspace. The server is none of llama.cpp."""
    def no_props(url, timeout):
        raise vision.httpx.HTTPError("404")

    vision._VISION_SUPPORT_CACHE.clear()
    monkeypatch.setattr(vision.httpx, "get", no_props)
    ws = Workspace(tmp_path)

    def ask(path, model=None, question=""):
        look.model = model or _Model()
        return asyncio.run(make_vision_tools(ws, look.model, "http://llama.test/props")[0].ainvoke({"path": path, "question": question}))

    look = ask
    ask.ws = ws
    return ask


def test_a_picture_of_the_workspace_is_described_in_words(look):
    (look.ws.root / "shot.jpg").write_bytes(b"jpg")
    assert look("shot.jpg", _Model("1. 제목이 있다\n2. 버튼이 파랗다"), "버튼 색은?") == "1. 제목이 있다\n2. 버튼이 파랗다"
    (words, image), = look.model.seen
    assert "질문: 버튼 색은?" in words["text"] and image["image_url"]["url"].startswith("data:image/jpeg;base64,") and look.model.limit == 2048


def test_a_screen_koda_has_rendered_can_be_looked_at(look):
    (store.renders_dir(look.ws) / "before.png").write_bytes(b"png")
    assert look(".koda/renders/before.png") == look(str(look.ws.root / ".koda/renders/before.png")) == "사진이다"
    (look.ws.root / ".koda" / "x.png").write_bytes(b"png")
    assert look(".koda/x.png").startswith("오류") and look.model.seen == []


@pytest.mark.parametrize("path", ["note.txt", "big.png", "none.png", "../x.png"])
def test_what_is_no_picture_of_the_workspace_never_reaches_the_model(look, monkeypatch, path):
    monkeypatch.setattr(store, "MAX_IMAGE_BYTES", 4)
    (look.ws.root / "note.txt").write_text("a")
    (look.ws.root / "big.png").write_bytes(b"12345")
    assert look(path).startswith("오류") and look.model.seen == []


@pytest.mark.parametrize("answer, said", [
    (RuntimeError("image input not supported"), vision.IMAGE_REJECTED),
    (TimeoutError(), "오류: 이미지 분석 실패(TimeoutError)"),
    ("", "오류: 이미지에 대한 답을 받지 못했다"),
    ("Media upload error", "오류: 이미지에 대한 답을 받지 못했다"),
])
def test_a_failure_says_what_it_was(look, answer, said):
    (look.ws.root / "shot.png").write_bytes(b"png")
    assert look("shot.png", _Model(answer)).startswith(said) and "llama.cpp" not in look("shot.png", _Model(answer))


class _Refused(Exception):
    def __init__(self, text, status):
        super().__init__(text)
        self.status_code = status


@pytest.mark.parametrize("text, status, said", [
    ("image input is not supported - hint: you may need to provide the mmproj", 500, "이 모델은"),
    ("Invalid content type. image_url is only supported by certain models.", 400, "이 모델은"),
    ("messages[0]: unknown variant `image_url`, expected `text`", 422, "이 모델은"),
    ("No endpoints found that support image input", 404, "이 모델은"),
    ("This model does not support images. Please use a model that does.", 400, "이 모델은"),
    ("llava is not a multimodal model", 400, "이 모델은"),
    ("At most 0 image(s) may be provided in one request.", 400, "이 모델은"),
    ("Invalid base64 image_url.", 400, "서버가 이 이미지를 거절했다"),
    ("Failed to load image or audio file", 400, "서버가 이 이미지를 거절했다"),
    ("You uploaded an unsupported image. Please make sure your image has of one the following formats: [png, jpeg, gif, webp].", 400, "서버가 이 이미지를 거절했다"),
    ("Invalid image: unsupported image format", 400, "서버가 이 이미지를 거절했다"),
    ('model "llama3.2-vision" not found, try pulling it first', 404, "이미지 분석 실패"),
    ("Rate limit reached for gpt-4-vision-preview in organization x", 429, "이미지 분석 실패"),
    ("Request timed out after 400ms", None, "이미지 분석 실패"),
])
def test_a_model_without_eyes_is_not_a_damaged_picture_or_a_missing_model(text, status, said):
    assert vision.why_not(_Refused(text, status)).startswith("오류: " + said)


def test_a_llama_server_without_a_projector_is_named_and_asked_once(look, monkeypatch):
    class _Resp:
        raise_for_status = staticmethod(lambda: None)
        json = staticmethod(lambda: {"modalities": {"vision": False}})

    asked = []
    monkeypatch.setattr(vision.httpx, "get", lambda url, timeout: asked.append((url, timeout)) or _Resp())
    (look.ws.root / "tiny.png").write_bytes(b"png")
    assert "mmproj" in look("tiny.png") and look("tiny.png").startswith("오류") and asked == [("http://llama.test/props", 3)]
