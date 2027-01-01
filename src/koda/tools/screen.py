from __future__ import annotations

import asyncio
import re
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlparse

from langchain_core.tools import ToolException, tool
from langchain_core.messages import HumanMessage

from ..artifacts import Drawn
from ..prompts import load_prompt, section
from ..screen import store
from ..screen.diff import (
    DEFAULT_TOLERANCE,
    STALE_INPUTS_NOTE,
    DiffResult,
    diff_dom,
    diff_parses,
    pixel_identical_result,
    render_diff,
)
from ..screen.dom import MAX_DOM_BOXES
from ..screen.render import DEFAULT_VIEWPORT, LOCAL_HOSTS, render
from ..screen.geometry import find_issues
from ..screen.schema import Issue, ScreenParse, ScreenParseOut, normalize_parse, normalize_text
from ..threads import in_thread
from ..workspace import SandboxError, Workspace
from .vision import no_picture, picture, why_not

MAX_LISTED_ELEMENTS = 80
MAX_CONSOLE_LINES = 10
MAX_PLAY_CHARS = 3000        # of what a script in the page has returned

NO_STRUCTURED_OUTPUT = "This endpoint does not support structured output"
EXTERNALLY_MODIFIED = "The file in .koda/renders is not as koda has made it (changed from outside)"
DOM_ONLY_BETWEEN_RENDERS = "A dom.json is compared only between renders. Pass the path of the render PNG"
CACHED_NOTE = "Note: reuses the existing parse of the same image"
STALE_NOTE = f"Note: {STALE_INPUTS_NOTE}"

_PERCENT = re.compile(r"(\d+)%")
def _first_line(text: object) -> str:
    return (str(text).strip().splitlines() or [""])[0][:300]


def _issue_line(issue: Issue) -> str:
    ids = "·".join(issue.elements)
    if issue.kind == "overlap":
        m = _PERCENT.search(issue.detail)
        return f"Issue: overlap {ids} ({m.group(0) if m else issue.detail})"
    return f"Issue: {issue.kind} {ids} ({issue.detail})"


@dataclass
class _Input:
    """One screen_diff argument after resolution."""

    kind: str  # parse, dom, render_png, image
    path: Path
    rel: str
    sha: str
    name: str
    stale: bool = False
    dom_doc: store.DomDoc | None = None
    meta: store.RenderMeta | None = None
    parse: ScreenParse | None = None

    @property
    def is_image(self) -> bool:
        return self.kind in ("render_png", "image")

    @property
    def is_render(self) -> bool:
        return self.kind in ("render_png", "dom")


def _play_lines(r) -> list[str]:
    """What a script in the page came to and where the page is now, before anything else: the verifier reads the first lines."""
    lines, played = [], r.played or {}
    pushed_out = r.saved and played.get("gone") and not r.at
    if r.saved:
        lines.append(f"It is a file to download: {r.saved}. A browser saves it, and the page stays as it is" + (". Here this file has pushed the page out, so do not look at the screen and the DOM" if pushed_out else ""))
    if played.get("gone") and not pushed_out:
        lines.append("Script result: (the page was opened anew, so the rest of script and the value to return are gone. The screen and the DOM are those of the newly opened page. If you need the value, read it in the next render_page)")
    elif played and not pushed_out:
        said = f"Script error: {played['error']}" if played.get("error") else f"Script result: {played.get('value') if played.get('value') is not None else '(no value returned)'}"
        lines.append(said[:MAX_PLAY_CHARS] + ("…" if len(said) > MAX_PLAY_CHARS else ""))
    if dialogs := played.get("dialogs"):
        lines.append(f"Dialogs that came up: {' / '.join(dialogs[:5])}"[:400])
    if r.at:
        lines.append(f"The address has changed: {r.at}. The screen and the DOM are those of this address"[:400])
    if r.apps:
        lines.append(f"Not opened, because another app opens such addresses: {', '.join(r.apps[:5])}"[:400])
    return lines


def make_screen_tools(ws: Workspace, vision_model, ports=set) -> list:
    """Without a vision model, renders and comparisons of recorded evidence still work. ports: where servers of this project take connections."""
    async def _parse_image(image: Path, focus: str = "") -> ScreenParse:
        """Parse a resolved image with the vision model and save the parse."""
        if vision_model is None:
            raise ToolException(section("tools/screen_diff", "needs_vision"))
        rel = store.relative_path(ws, image)
        sha = store.file_sha256(image)
        source = "render" if store.is_render_path(ws, image) else "image"
        instruction = load_prompt("screen_parse")
        if focus.strip():
            instruction += f"\nThis area or topic first, and with nothing of it left out: {focus.strip()}"
        try:
            content = [{"type": "text", "text": instruction}, picture(image, image.read_bytes())]
        except OSError as e:
            raise ToolException(f"The image file cannot be read ({type(e).__name__}).") from e
        try:
            out = await vision_model.with_structured_output(ScreenParseOut).ainvoke([HumanMessage(content=content)])
        except Exception as e:
            raise ToolException(why_not(e, "Parsing the screen")) from e
        if out is None:
            raise ToolException(NO_STRUCTURED_OUTPUT)
        parse = normalize_parse(out, rel, store.image_size(image), image_sha256=sha, source=source)
        store.save_parse(ws, parse)
        return parse

    def _cached_parse(image: Path, sha: str) -> tuple[ScreenParse | None, bool]:
        """The stored parse of this image, only when it was made from these exact bytes.

        Returns (parse, stale). A parse this process wrote and that changed since is refused
        (spec 7.3 V4); one left by an earlier process is accepted and flagged stale.
        """
        path = store.parse_path(ws, image)
        if not path.is_file():
            return None, False
        status = store.registry_status(path)
        if status == "modified":
            raise ToolException(EXTERNALLY_MODIFIED)
        try:
            parse = store.load_parse(path)
        except (ValueError, OSError):
            return None, False
        if parse.image_sha256 != sha:
            return None, False
        # Issues are a pure function of the elements; recompute them so a parse stored by an older
        # overlap rule does not hide a fault the current rule reports.
        parse.issues = find_issues(parse.elements, [i for i in parse.issues if i.kind != "overlap"])
        return parse, status == "unknown"

    def _parse_text(parse: ScreenParse, cached: bool, stale: bool = False) -> str:
        rel_parse = f"{store.RENDERS_DIR}/{store.parse_name(parse.image)}"
        n, m = len(parse.elements), len(parse.issues)
        lines = [
            f"Elements: {n} · issues: {m} · size {parse.size.w}x{parse.size.h} · saved in {rel_parse}",
            f"Scene: {parse.scene.summary}",
        ]
        if cached:
            lines.append(CACHED_NOTE)
        if stale:
            lines.append(STALE_NOTE)
        for e in parse.elements[:MAX_LISTED_ELEMENTS]:
            lines.append(f'{e.id} {e.type} "{normalize_text(e.text)}" [{",".join(map(str, e.bbox))}]')
        if n > MAX_LISTED_ELEMENTS:
            lines.append(f"... and {n - MAX_LISTED_ELEMENTS} more")
        lines += [_issue_line(i) for i in parse.issues]
        return "\n".join(lines)

    @tool
    async def parse_screen(path: str, focus: str = "") -> str:
        """Parses an image in the workspace (png, jpg, jpeg, webp) or a render PNG in .koda/renders/ with a vision model, and returns
        the list of UI elements (type, visible text, bbox normalized to 0 to 1000) and the issues of overlap and bounds that code has computed.
        The result is saved in .koda/renders/<name>.parse.json, and that path or the path of the image can be passed to screen_diff.
        When the same image is parsed again, the saved result is reused. With focus, that area or topic comes first and nothing of it is left out.
        When it is a capture of a broken screen, find the source by the text of the elements that have an issue, and after the change parse the new render to see whether that issue is gone."""
        store.next_ordinal()
        try:
            image = store.resolve_image(ws, path)
        except (SandboxError, ValueError, FileNotFoundError) as e:
            raise no_picture(ws, path, e) from e
        if store.is_render_path(ws, image) and store.registry_status(image) == "modified":
            raise ToolException(EXTERNALLY_MODIFIED)
        sha = store.file_sha256(image)
        cached, stale = (None, False) if focus.strip() else _cached_parse(image, sha)
        if cached is not None:
            return _parse_text(cached, cached=True, stale=stale)
        return _parse_text(await _parse_image(image, focus), cached=False)

    @tool(response_format="content_and_artifact")
    async def render_page(target: str, viewport: str = DEFAULT_VIEWPORT, name: str = "", full_page: bool = False, script: str = "") -> tuple[str, Drawn]:
        """Renders an HTML file in the workspace (opened as file://) or a URL at http://localhost or http://127.0.0.1 without a window,
        saves .koda/renders/<name>.png and the DOM boxes (<name>.dom.json), and reports the console errors that came up while it ran. The user's browser
        is not used. Outside networks such as a CDN and files outside the workspace are blocked. Of servers at other ports only those get through that you have started or that run in the working folder (when script is given for a page that is opened as a file, they are blocked too. Then serve the page from a server as well). Pass the PNG path in the first line to screen_diff.
        viewport is WxH (200 to 2000 each), full_page is the whole document (up to a height of 4000px). When name is empty, it is made from the path of the target, and the same name overwrites the render before.
        script is JavaScript that runs in the page before the picture is taken. Use it to press buttons and type text and see whether it really works. Do not build a fake DOM, check with this.
        await can be used (up to 10 seconds), and the value that you return comes back. Example: `document.querySelector('#title').value = 'milk'; document.querySelector('#add').click(); return document.querySelector('#list').innerText`
        For every render the storage (localStorage) is empty, and confirm counts as answered with OK. With script the real clock runs. Without it the clock always starts at noon today, so that two renders can be compared."""
        running: list = []
        try:
            r = await in_thread(lambda: render(ws, target, viewport, name, full_page, script, running, ports))
        except asyncio.CancelledError:
            running.append(None)
            for process in filter(None, list(running)):       # a page that hangs would go on for the better part of a minute
                process.kill()
            raise
        except ToolException:
            raise
        except Exception as e:
            raise ToolException(f"Rendering has failed ({type(e).__name__}: {_first_line(e)})") from e
        # The DOM box count sits on the first line because the tool log keeps only that line for the
        # verifier: 25 boxes against 1 is what tells a rendered page from a blank or a text blob.
        head = (f"Rendered · {r.rel_png} · {r.width}x{r.height} · console errors: {len(r.console_errors)}"
                f" · outside requests blocked: {r.blocked} · DOM elements: {len(r.boxes)}")
        if r.height_capped:
            head += " · height limit applied"
        lines = [head, *_play_lines(r), f"File: {r.png.as_uri()}", f"DOM elements: {len(r.boxes)} · {r.rel_dom}"]
        if r.content_type_overridden:
            lines.append(f"Warning: the server sends the document as content-type {r.content_type or '(none)'}, so it was rendered as if it were "
                         "text/html. Check the settings of the server, or pass the path of the HTML file itself")
        elif target.strip().startswith("http") and r.content_type and "html" not in r.content_type.lower():
            lines.append(f"Warning: the server sends the document as content-type {r.content_type}. It does not show as a page in the user's browser either")
        if r.blocked:
            here = {urlparse(u).scheme for u in r.blocked_urls if urlparse(u).hostname in LOCAL_HOSTS}
            lines.append("Blocked addresses: " + ", ".join(dict.fromkeys(u[:120] for u in r.blocked_urls[:MAX_CONSOLE_LINES]))
                         + ("" if not here else ". When script is given for a page that is opened as a file, it can ask no server. Serve this page from a server as well and open it at that address" if script and not target.strip().startswith("http")
                            else ". Over https not even a server on this computer gets through in a render" if here <= {"https", "wss"} else ". Blocked because you have not started it and it does not run in the working folder either"))
        lines += [f"Console: {m}" for m in r.console_errors[:MAX_CONSOLE_LINES]]
        if len(r.console_errors) > MAX_CONSOLE_LINES:
            lines.append(f"... and {len(r.console_errors) - MAX_CONSOLE_LINES} more")
        if vision_model is None:
            lines.append(section("tools/render_page", "not_seen"))
        return "\n".join(lines), Drawn(r.png.read_bytes(), r.png.stem)

    def _classify(rel: str) -> _Input:
        rel = (rel or "").strip()
        try:
            if rel.endswith(store.PARSE_SUFFIX):
                p, kind = store.resolve_parse(ws, rel), "parse"
            elif rel.endswith(store.DOM_SUFFIX):
                p, kind = store.resolve_dom(ws, rel), "dom"
            else:
                p = store.resolve_image(ws, rel)
                kind = "render_png" if store.is_render_path(ws, p) else "image"
        except (SandboxError, ValueError, FileNotFoundError) as e:
            raise no_picture(ws, rel, e) from e
        inp = _Input(kind=kind, path=p, rel=store.relative_path(ws, p), sha=store.file_sha256(p), name=store.stem(p.name))
        if store.is_render_path(ws, p):
            status = store.registry_status(p)
            if status == "modified":
                raise ToolException(EXTERNALLY_MODIFIED)
            inp.stale = status == "unknown"
        if inp.is_render:
            _load_sidecars(inp)
        if kind == "parse":
            try:
                inp.parse = store.load_parse(p)
            except (ValueError, OSError) as e:
                raise ToolException(f"The parse file cannot be read ({type(e).__name__}): {rel}") from e
        return inp

    def _load_sidecars(inp: _Input) -> None:
        """Read a render's dom.json and meta.json with the same registry and size rules as a direct
        input: a sidecar edited behind koda's back is refused, one from an earlier run marks the
        diff stale, and an oversized one is an error rather than a silent read."""
        for suffix, resolve, attr in ((store.DOM_SUFFIX, store.resolve_dom, "dom_doc"),
                                      (store.META_SUFFIX, store.resolve_meta, "meta")):
            path = store.render_path(ws, inp.name, suffix)
            if not path.is_file():
                continue
            status = store.registry_status(path)
            if status == "modified":
                raise ToolException(EXTERNALLY_MODIFIED)
            inp.stale = inp.stale or status == "unknown"
            try:
                resolve(ws, store.relative_path(ws, path))
            except (ValueError, FileNotFoundError) as e:
                raise ToolException(str(e)) from e
            try:
                doc = store.load_dom(path) if attr == "dom_doc" else store.load_meta(path)
            except (ValueError, OSError):
                doc = None
            if attr == "dom_doc" and doc is not None and len(doc.boxes) > MAX_DOM_BOXES:
                raise ToolException(f"Too many DOM boxes ({len(doc.boxes)}). At most {MAX_DOM_BOXES}.")
            setattr(inp, attr, doc)

    async def _parse_for(inp: _Input) -> ScreenParse:
        if inp.parse is not None:
            return inp.parse
        cached, stale = _cached_parse(inp.path, inp.sha)
        inp.stale = inp.stale or stale
        return cached or await _parse_image(inp.path)

    @tool(description=section("tools/screen_diff", "without_images") if vision_model is None else None)
    async def screen_diff(before: str, after: str, tolerance: int = 0) -> str:
        """Compares two screens. The inputs are paths of a render PNG (.koda/renders/<name>.png), of an image in the workspace or of a .parse.json in .koda/renders/.
        When the pixels are the same, they are equal at once. When both are renders, they are compared in px by their DOM boxes (tolerance is in px, 0 means 2px).
        When at least one is an image of the workspace, they are compared by vision parses (tolerance is the distance of the centers in coordinates of 0 to 1000, 0 means 30).
        The first line is the conclusion, and the result is saved in .koda/renders/<before>__<after>.diff.json.
        For a change that must leave the screen as it is, before has to be a render taken before the change. To compare with a design, use a render whose viewport is the size of the design (without full_page).
        In a comparison by vision parses, moves and type changes include errors of the coordinates, so look first at what is missing and at changed text."""
        store.next_ordinal()
        b, a = _classify(before), _classify(after)
        if b.rel == a.rel:
            raise ToolException(f"before and after are the same file ({b.rel}). Render the state before and after the change under different names and pass those. The same name overwrites the render before")
        source_identical = bool(
            b.meta and a.meta and b.meta.source_digest and b.meta.source_digest == a.meta.source_digest
        )
        tol = int(tolerance)
        result: DiffResult
        if b.is_image and a.is_image and b.sha == a.sha:
            result = pixel_identical_result(
                store.parse_name(b.rel), store.parse_name(a.rel), tol or DEFAULT_TOLERANCE,
                source_identical=source_identical, stale_inputs=b.stale or a.stale,
            )
        elif b.is_render and a.is_render and b.dom_doc is not None and a.dom_doc is not None:
            result = diff_dom(
                b.dom_doc.boxes, a.dom_doc.boxes, tol,
                before_name=f"{b.name}{store.DOM_SUFFIX}", after_name=f"{a.name}{store.DOM_SUFFIX}",
                source_identical=source_identical, stale_inputs=b.stale or a.stale,
            )
        else:
            if b.kind == "dom" or a.kind == "dom":
                raise ToolException(DOM_ONLY_BETWEEN_RENDERS)
            pb, pa = await _parse_for(b), await _parse_for(a)
            if (pb.size.w, pb.size.h) != (pa.size.w, pa.size.h):
                raise ToolException(f"The images differ in size ({pb.size.w}x{pb.size.h} vs {pa.size.w}x{pa.size.h}). Render them with the same viewport and full_page")
            result = diff_parses(pb, pa, tol or DEFAULT_TOLERANCE, source_identical=source_identical,
                                 stale_inputs=b.stale or a.stale)
        store.save_diff(ws, result)
        return render_diff(result)

    return [render_page, screen_diff] if vision_model is None else [parse_screen, render_page, screen_diff]
