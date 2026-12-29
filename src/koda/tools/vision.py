from __future__ import annotations

import base64
from pathlib import Path

from langchain_core.messages import HumanMessage
from langchain_core.tools import ToolException, tool

from ..artifacts import Drawn
from ..prompts import load_prompt
from ..screen import store
from ..transcript import text_of
from ..workspace import SandboxError, Workspace
from .sandbox import temp_file

_EXTENSIONS = store.IMAGE_EXTENSIONS | {"gif"}
_MIME = {"jpg": "jpeg"}
OUTSIDE_WORKSPACE = "워크스페이스 안으로 복사한 뒤 그 경로를 넘겨라"
_TO_TMP = "`/tmp` 로 복사한 뒤 그 경로를 넘겨라"


def why_not(exc: Exception, doing: str = "이미지 분석") -> str:
    """What the agent reads of a request with an image that failed: the words of the server."""
    return f"{doing} 실패({type(exc).__name__}: {' '.join(str(exc).split())[:300]}). 모델이 이미지를 받지 않으면 VISION_MODEL 로 다른 모델을 정할 수 있다"


def no_picture(ws: Workspace, path: str, why: Exception, outside: str = OUTSIDE_WORKSPACE) -> ToolException:
    """What the agent reads of a path at which there is nothing to look at."""
    return ToolException(outside if isinstance(why, SandboxError) and store.is_outside(ws, path) else str(why))


def picture(image: Path, data: bytes) -> dict:
    """The part of a message that shows an image to the model."""
    ext = image.suffix.lower().lstrip(".")
    return {"type": "image_url", "image_url": {"url": f"data:image/{_MIME.get(ext, ext)};base64,{base64.b64encode(data).decode('ascii')}"}}


def find_picture(ws: Workspace, path: str) -> Path:
    if found := temp_file(path, ws.root):
        ws, path = Workspace(found.parent), found.name          # with the same limits on kind and size
    return store.resolve_image(ws, path, _EXTENSIONS)


def make_vision_tools(ws: Workspace, model) -> list:
    @tool(response_format="content_and_artifact")
    async def analyze_image(path: str, question: str = "") -> tuple[str, Drawn]:
        """이미지를 보고 질문에 글로 답한다. 워크스페이스 안의 이미지, `/tmp/…` 의 이미지, render_page 가 만든 화면(.koda/renders/<이름>.png)을 볼 수 있다.
        색, 모양, 분위기, 사진, 도표처럼 눈으로 봐야 아는 것에 쓴다. 화면 요소의 글자, 위치, 겹침은 parse_screen 이 더 정확하다."""
        try:
            found = find_picture(ws, path)
            data = found.read_bytes()
        except (SandboxError, ValueError, OSError) as e:
            raise no_picture(ws, path, e, _TO_TMP) from e
        words = {"type": "text", "text": load_prompt("vision_analyze").format(question=question)}
        try:
            reply = await model.ainvoke([HumanMessage(content=[words, picture(found, data)])])
        except Exception as e:
            raise ToolException(why_not(e)) from e
        if said := text_of(reply.content).strip():
            return said, Drawn(data, found.stem)
        raise ToolException("이미지에 대한 답이 비어 있다")

    return [analyze_image]
