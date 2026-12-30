from __future__ import annotations

import base64
from pathlib import Path

from langchain_core.messages import HumanMessage
from langchain_core.tools import ToolException, tool

from ..artifacts import Drawn
from ..prompts import load_prompt
from ..screen import store
from ..transcript import text_of
from ..words import screen
from ..workspace import SandboxError, Workspace
from .sandbox import temp_file

_EXTENSIONS = store.IMAGE_EXTENSIONS | {"gif"}
_MIME = {"jpg": "jpeg"}
OUTSIDE_WORKSPACE = "Copy it into the workspace and pass that path"
_TO_TMP = "Copy it to `/tmp` and pass that path"


def why_not(exc: Exception, doing: str = "Analyzing the image") -> str:
    """What the agent reads of a request with an image that failed: the words of the server."""
    return f"{doing} has failed ({type(exc).__name__}: {' '.join(str(exc).split())[:300]}). If the model takes no images, another model can be set with VISION_MODEL"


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
        """Looks at an image and answers a question about it in words. It can see images in the workspace, images in `/tmp/…`, and screens that render_page has made (.koda/renders/<name>.png).
        Use it for what only a look can tell, such as colors, shapes, mood, photos and charts. For the text, the position and the overlap of elements on a screen, parse_screen is more exact."""
        try:
            found = find_picture(ws, path)
            data = found.read_bytes()
        except (SandboxError, ValueError, OSError) as e:
            raise no_picture(ws, path, e, _TO_TMP) from e
        words = {"type": "text", "text": load_prompt("vision_analyze").format(question=question, language=screen())}
        try:
            reply = await model.ainvoke([HumanMessage(content=[words, picture(found, data)])])
        except Exception as e:
            raise ToolException(why_not(e)) from e
        if said := text_of(reply.content).strip():
            return said, Drawn(data, found.stem)
        raise ToolException("The answer about the image is empty")

    return [analyze_image]
