from __future__ import annotations

import base64
import re
from pathlib import Path

import httpx
from langchain_core.messages import HumanMessage
from langchain_core.tools import tool

from ..prompts import load_prompt
from ..screen import store
from ..transcript import text_of
from ..workspace import SandboxError, Workspace

_EXTENSIONS = store.IMAGE_EXTENSIONS | {"gif"}
_MOST_TOKENS = 2048         # of an answer. A model that repeats itself would go on up to the limit of a parse
_MIME = {"jpg": "jpeg"}
OUTSIDE_WORKSPACE = "오류: 워크스페이스 안으로 복사한 뒤 그 경로를 넘겨라"
IMAGE_REJECTED = "오류: 이 모델은 이미지 입력을 받지 않는다. VISION_MODEL 을 설정하라"
_MM_PROJ_ERROR = (
    "오류: 추론 서버가 비전(mmproj)을 지원하지 않는다. llama.cpp 서버를 mmproj 와 함께 "
    "재기동해야 한다. 이미지 분석 없이 진행하라."
)
_VISION_SUPPORT_CACHE: dict[str, bool | None] = {}
# An HTTP 400 in the message, not any "400" (a 400ms timeout, a model named qwen-400b).
_HTTP_400 = re.compile(r"\b(?:error code|status(?: code)?|http)[: ]+400\b")


def _vision_supported(props_url: str) -> bool | None:
    """llama.cpp /props 가 답하면 vision 지원 여부(True/False), llama.cpp 가 아니면(404·연결 실패·modalities 없음) None. 프로세스 내 캐시."""
    if props_url not in _VISION_SUPPORT_CACHE:
        try:
            resp = httpx.get(props_url, timeout=3)
            resp.raise_for_status()
            modalities = resp.json().get("modalities")
            _VISION_SUPPORT_CACHE[props_url] = modalities.get("vision") is True if isinstance(modalities, dict) else None
        except Exception:
            _VISION_SUPPORT_CACHE[props_url] = None
    return _VISION_SUPPORT_CACHE[props_url]


# How servers say that a model has no eyes. "image_url" alone also stands in the refusal of a damaged picture.
_NO_EYES = re.compile(r"image input|mmproj|multimodal|(?:image|vision)[^.]*(?:not|n't|only)[^.]*support|(?:not|n't)\s+support[^.]*(?:image|vision)|(?:unknown variant|unexpected)[^.]*image_url|at most 0 image|content must be a string", re.I)


def why_not(exc: Exception, doing: str = "이미지 분석") -> str:
    """What the agent reads of a request with an image that failed. Not every 400 is a model without eyes: a picture can be damaged, of a kind the server does not know, or too large."""
    text = " ".join(str(exc).split())
    if _NO_EYES.search(text):
        return IMAGE_REJECTED
    if getattr(exc, "status_code", None) == 400 or _HTTP_400.search(text.lower()):
        return f"오류: 서버가 이 이미지를 거절했다({text[:200]}). 다른 이미지면 될 수 있다"
    return f"오류: {doing} 실패({type(exc).__name__}). 다시 시도하거나 텍스트 정보로만 진행하라."


def _has_server_error(output: str) -> bool:
    """LLM 출력에 서버 측 오류 문자열이 섞여 들어갔는지 검사한다."""
    _SERVER_ERROR_MARKERS = [
        "Media upload error",
        "Failed to upload media",
        "Temporary failure in name resolution",
        "Queue item marked as done",
    ]
    return any(marker in output for marker in _SERVER_ERROR_MARKERS)


def picture(image: Path) -> dict:
    """The part of a message that shows an image to the model."""
    ext = image.suffix.lower().lstrip(".")
    return {"type": "image_url", "image_url": {"url": f"data:image/{_MIME.get(ext, ext)};base64,{base64.b64encode(image.read_bytes()).decode('ascii')}"}}


def make_vision_tools(ws: Workspace, model, props_url: str) -> list:
    """워크스페이스에 바인딩된 이미지 분석 도구 목록."""

    @tool
    async def analyze_image(path: str, question: str = "") -> str:
        """이미지를 보고 질문에 글로 답한다. 워크스페이스 안의 이미지와 render_page 가 만든 화면(.koda/renders/<이름>.png)을 볼 수 있다.
        색, 모양, 분위기, 사진, 도표처럼 눈으로 봐야 아는 것에 쓴다. 화면 요소의 글자, 위치, 겹침은 parse_screen 이 더 정확하다."""
        try:
            image = store.resolve_image(ws, path, _EXTENSIONS)
        except SandboxError as e:
            return OUTSIDE_WORKSPACE if store.is_outside(ws, path) else f"오류: {e}"
        except (ValueError, OSError) as e:
            return f"오류: {e}"
        if _vision_supported(props_url) is False:   # llama.cpp 가 mmproj 없이 떠 있을 때만. 다른 서버는 요청해 보고 판단한다
            return _MM_PROJ_ERROR
        brief = model.model_copy(update={"max_tokens": min(model.max_tokens, _MOST_TOKENS)}) if getattr(model, "max_tokens", None) else model
        try:
            # Words and no schema: in 4 of 9 recorded answers a list came as a string, and all the model had seen was lost.
            reply = await brief.ainvoke([HumanMessage(content=[{"type": "text", "text": load_prompt("vision_analyze").format(question=question.strip() or "무엇이 보이는가?")}, picture(image)])])
        except Exception as e:
            return why_not(e)
        said = text_of(reply.content).strip()
        if not said or _has_server_error(said):
            return "오류: 이미지에 대한 답을 받지 못했다. 다시 시도하거나 텍스트 정보로만 진행하라."
        return said

    return [analyze_image]
