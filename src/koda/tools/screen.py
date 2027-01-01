from __future__ import annotations

import asyncio
import hashlib
import re
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlparse

from langchain_core.tools import ToolException, tool
from langchain_core.messages import HumanMessage
from pydantic import ValidationError

from ..artifacts import Drawn
from ..llm import model_key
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
from ..screen.schema import Issue, ParseSource, ScreenParse, ScreenParseOut, normalize_parse, normalize_text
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
    data: bytes
    capture_sha256: str = ""
    stale: bool = False
    dom_doc: store.DomDoc | None = None
    meta: store.RenderMeta | None = None
    parse: ScreenParse | None = None

    @property
    def source(self) -> ParseSource:
        return "render" if self.is_render else "image"

    @property
    def is_image(self) -> bool:
        return self.kind in ("render_png", "image")

    @property
    def is_render(self) -> bool:
        return self.kind in ("render_png", "dom")


def _parser_key() -> str:
    """Bump the version if the meaning of the stored elements changes."""
    return hashlib.sha256(("1:" + load_prompt("screen_parse")).encode()).hexdigest()


def _read(path: Path, *, image: bool = False, tracked: bool = True) -> tuple[bytes, str, bool]:
    """Validate the very bytes used for comparison, including when a writer replaces the file."""
    limit = store.MAX_IMAGE_BYTES if image else store.MAX_PARSE_BYTES
    if path.is_symlink():
        raise ToolException(EXTERNALLY_MODIFIED)
    with path.open("rb") as f:
        data = f.read(limit + 1)
    if len(data) > limit:
        raise ToolException(section("tools/screen_diff", "changed"))
    sha = hashlib.sha256(data).hexdigest()
    status = store.registry_status(path, sha) if tracked else "fresh"
    if status == "modified":
        raise ToolException(EXTERNALLY_MODIFIED)
    return data, sha, status == "unknown"


def _classify(ws: Workspace, rel: str, *, image_only: bool = False) -> _Input:
    rel = (rel or "").strip()
    try:
        if not image_only and rel.endswith(store.PARSE_SUFFIX):
            p, kind = store.resolve_parse(ws, rel), "parse"
        elif not image_only and rel.endswith(store.DOM_SUFFIX):
            p, kind = store.resolve_dom(ws, rel), "dom"
        else:
            p = store.resolve_image(ws, rel)
            kind = "render_png" if store.is_render_path(ws, p) else "image"
        data, sha, stale = _read(p, image=kind in ("image", "render_png"), tracked=kind != "image")
        inp = _Input(kind, p, store.relative_path(ws, p), sha, store.stem(p.name), data, stale=stale)
        if inp.is_render:
            _load_sidecars(ws, inp)
        elif kind == "parse":
            inp.parse = ScreenParse.model_validate_json(data)
        return inp
    except ValidationError as e:
        if kind == "parse":
            raise ToolException(f"The parse file cannot be read ({type(e).__name__}): {rel}") from e
        raise ToolException(section("tools/screen_diff", "incomplete")) from e
    except (SandboxError, ValueError, OSError) as e:
        raise no_picture(ws, rel, e) from e


def _load_sidecars(ws: Workspace, inp: _Input) -> None:
    """Check the PNG, the DOM and the manifest even if comparison would otherwise use pixels alone."""
    png, dom, meta = store.png_path(ws, inp.name), store.dom_path(ws, inp.name), store.meta_path(ws, inp.name)
    incomplete = section("tools/screen_diff", "incomplete")
    png_data, png_sha, dom_sha = inp.data, inp.sha, ""
    if inp.kind == "dom":
        store.resolve_image(ws, store.relative_path(ws, png))
        png_data, png_sha, stale = _read(png, image=True)
        inp.stale |= stale
    if inp.kind == "dom" or dom.exists():
        if inp.kind == "dom":
            data, dom_sha = inp.data, inp.sha
        else:
            store.resolve_dom(ws, store.relative_path(ws, dom))
            data, dom_sha, stale = _read(dom)
            inp.stale |= stale
        doc = inp.dom_doc = store.DomDoc.model_validate_json(data)
        if len(doc.boxes) > MAX_DOM_BOXES:
            raise ToolException(f"Too many DOM boxes ({len(doc.boxes)}). At most {MAX_DOM_BOXES}.")
        if doc.image != png.name or (doc.size.w, doc.size.h) != store.png_size(png_data):
            raise ToolException(incomplete)
        if doc.png_sha256 and (doc.png_sha256 != png_sha or not meta.exists()):
            raise ToolException(incomplete)
    if meta.exists():
        store.resolve_meta(ws, store.relative_path(ws, meta))
        data, inp.capture_sha256, stale = _read(meta)
        inp.stale |= stale
        record = inp.meta = store.RenderMeta.model_validate_json(data)
        if record.png_sha256 and record.png_sha256 != png_sha:
            raise ToolException(incomplete)
        if inp.dom_doc and inp.dom_doc.png_sha256 and not record.dom_sha256:
            raise ToolException(incomplete)
        if record.dom_sha256 and (not record.png_sha256 or record.dom_sha256 != dom_sha):
            raise ToolException(incomplete)


def _check_current(ws: Workspace, inp: _Input) -> None:
    now = _classify(ws, inp.rel)
    if (now.rel, now.sha, now.capture_sha256) != (inp.rel, inp.sha, inp.capture_sha256):
        raise ToolException(section("tools/screen_diff", "changed"))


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
    async def _parse_image(inp: _Input, focus: str = "") -> ScreenParse:
        """The image sent to the model and the digest recorded with the result come from the same read."""
        if vision_model is None:
            raise ToolException(section("tools/screen_diff", "needs_vision"))
        instruction = load_prompt("screen_parse")
        if focus:
            instruction += "\n" + section("tools/parse_screen", "focus", focus=focus)
        key, parser = model_key(vision_model), _parser_key()
        content = [{"type": "text", "text": instruction}, picture(inp.path, inp.data)]
        try:
            out = await vision_model.with_structured_output(ScreenParseOut).ainvoke([HumanMessage(content=content)])
        except Exception as e:
            raise ToolException(why_not(e, "Parsing the screen")) from e
        if out is None:
            raise ToolException(NO_STRUCTURED_OUTPUT)
        parse = normalize_parse(out, inp.rel, store.dimensions(inp.data), image_sha256=inp.sha, source=inp.source)
        parse.capture_sha256 = inp.capture_sha256
        parse.model_key = key
        parse.parser_key = parser
        parse.focus_sha256 = hashlib.sha256(focus.encode()).hexdigest() if focus else ""
        with store.publishing(ws):
            _check_current(ws, inp)
            store.save_parse(ws, parse)
        return parse

    def _cached_parse(inp: _Input) -> tuple[ScreenParse | None, bool]:
        """A caller without a vision model can use an existing general analysis."""
        path = store.parse_path(ws, inp.rel)
        if not path.is_file():
            return None, False
        try:
            store.resolve_parse(ws, store.relative_path(ws, path))
            data, _, stale = _read(path)
            parse = ScreenParse.model_validate_json(data)
        except (ValueError, OSError):
            return None, False
        size = store.dimensions(inp.data)
        if (parse.image != inp.rel or parse.source != inp.source or parse.image_sha256 != inp.sha
                or size and size != (parse.size.w, parse.size.h)
                or parse.capture_sha256 != inp.capture_sha256 or parse.focus_sha256
                or not parse.model_key or parse.parser_key != _parser_key()
                or vision_model is not None and parse.model_key != model_key(vision_model)):
            return None, False
        # An older rule for overlapping elements must not hide a fault the current rule reports.
        parse.issues = find_issues(parse.elements, [i for i in parse.issues if i.kind != "overlap"])
        return parse, stale

    def _parse_text(parse: ScreenParse, cached: bool, stale: bool = False) -> str:
        rel_parse = f"{store.RENDERS_DIR}/{store.parse_name(parse.image, parse.focus_sha256)}"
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
        """Extract UI types, text and boxes (0 to 1000), overlaps and bounds issues from workspace PNG/JPEG/WebP or a render. Reuses .koda/renders/<name>.parse.json unless focus requests fresh detail. Pass image or JSON to screen_diff. Locate source by affected text and recheck after editing."""
        store.next_ordinal()
        inp = _classify(ws, path, image_only=True)
        focus = focus.strip()
        cached, stale = (None, False) if focus else _cached_parse(inp)
        if cached is not None:
            return _parse_text(cached, cached=True, stale=stale or inp.stale)
        return _parse_text(await _parse_image(inp, focus), cached=False)

    @tool(response_format="content_and_artifact")
    async def render_page(target: str, viewport: str = DEFAULT_VIEWPORT, name: str = "", full_page: bool = False, script: str = "") -> tuple[str, Drawn]:
        """Render workspace HTML or http://localhost or http://127.0.0.1 headlessly. Outside files and networks are blocked. Other ports must be started by you or run in the workspace. Scripted file URLs block all servers, so serve such pages locally.

        Saves .koda/renders/<name>.png and .dom.json, replacing names (default from target). Returns console errors and PNG path for screen_diff. viewport WxH, 200 to 2000 each. full_page caps height at 4000px.

        Use script to test real controls before capture. Never fake the DOM. JavaScript can await up to 10s and return a value. Each render starts with empty localStorage and accepts confirm. Time starts at noon unless scripted, then runs live."""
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
        return "\n".join(lines), Drawn(r.png_bytes or r.png.read_bytes(), r.png.stem)

    async def _parse_for(inp: _Input) -> ScreenParse:
        if inp.parse is not None:
            return inp.parse
        cached, stale = _cached_parse(inp)
        inp.stale = inp.stale or stale
        return cached or await _parse_image(inp)

    @tool(description=section("tools/screen_diff", "without_images") if vision_model is None else None)
    async def screen_diff(before: str, after: str, tolerance: int = 0) -> str:
        """Compare render PNGs, workspace images or saved .parse.json files. Identical pixels match. Render pairs use DOM boxes (tolerance 0 means 2px). Otherwise compare vision centers (0 to 1000, default 30). Prioritize missing elements and text over noisy moves and type changes.

        Capture before edits and save separate names. Match design viewport without full_page. Returns verdict first and saves .koda/renders/<before>__<after>.diff.json."""
        store.next_ordinal()
        b, a = _classify(ws, before), _classify(ws, after)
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
        if result.method == "dom" and result.equal and any(not i.meta or not i.meta.dom_sha256 for i in (b, a)):
            raise ToolException(section("tools/screen_diff", "incomplete"))
        # A concurrent render may have replaced either side, even during a model-free comparison.
        with store.publishing(ws):
            _check_current(ws, b)
            _check_current(ws, a)
            store.save_diff(ws, result)
        return render_diff(result)

    return [render_page, screen_diff] if vision_model is None else [parse_screen, render_page, screen_diff]
