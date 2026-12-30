from __future__ import annotations

import asyncio
import contextlib
import hashlib
import os
import re
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urljoin, urlparse
from urllib.request import url2pathname

from langchain_core.tools import ToolException

from ..files import content_id
from ..workspace import SandboxError, Workspace
from . import store, webkit
from .dom import DOM_BOXES_JS, EVALUATE_TIMEOUT_MS, DomBox, boxes_from_raw, evaluate_isolated, extract_dom_boxes
from .webkit import LOCAL_HOSTS, Shot

DEFAULT_VIEWPORT = "1280x800"
MIN_SIDE = 200
MAX_SIDE = 2000
MAX_AREA = 2_400_000
MAX_FULL_PAGE_HEIGHT = 4000
MAX_PNG_BYTES = store.MAX_IMAGE_BYTES
LAUNCH_TIMEOUT_MS = 30_000
GOTO_TIMEOUT_MS = 15_000
SCREENSHOT_TIMEOUT_MS = 15_000
SETTLE_MS = 300
MOVING_S = 6            # a second and a half of the page's own time, on a slow machine
DOC_HEIGHT_JS = "Math.max(document.documentElement.scrollHeight, document.body ? document.body.scrollHeight : 0)"
MAX_CONSOLE_ERRORS = 50
MAX_CONSOLE_CHARS = 400
HTML_EXTENSIONS = frozenset({".html", ".htm"})

PLAYWRIGHT_MISSING = (
    "This koda has no browser to draw with. Do not install one. Do only the other checks, and then say in the answer that you have not seen the screen. "
    "If the user wants to use the screen tools, docs/visual.md in the repository of koda tells how to install one"
)
NOT_LOCAL = "Only local files and localhost are rendered"

# Pages that roll dice render the same bytes every time ...
_DICE = """(() => {
  let seed = 42;
  Math.random = () => {
    seed = (seed * 1664525 + 1013904223) % 4294967296;
    return seed / 4294967296;
  };
})();"""
# ... and so do those that print the time. The clock begins at noon and goes on with what the page does: a frame, a timer that has come, a loop that waits. One that stood still would leave a chart at the start of its growth.
_OWN_CLOCK = """(() => {
  let now = %d, asked = 0, moved = -1000;
  const wanted = new Set(), until = now + 1500, Real = Date, frame = window.requestAnimationFrame, drop = window.cancelAnimationFrame, later = window.setTimeout, often = window.setInterval;
  const reach = (t) => { if (t > now) { now = t; asked = 0; } };
  Real.now = () => { if (++asked > 1000) now++; return now; };
  window.Date = new Proxy(Real, { construct: (_, a, as) => Reflect.construct(Real, a.length ? a : [Real.now()], as), apply: () => new Real(now).toString() });
  Real.prototype.constructor = window.Date;
  const run = (f, a) => typeof f === 'function' ? f(...a) : (0, eval)(f);
  window.requestAnimationFrame = (f) => { const due = now + 16, id = frame((t) => { wanted.delete(id); reach(due); moved = performance.now(); f(t); }); wanted.add(id); return id; };
  window.cancelAnimationFrame = (id) => { wanted.delete(id); drop(id); };
  window.setTimeout = (f, ms, ...a) => { const due = now + (+ms || 0); return later(() => { reach(due); run(f, a); }, ms); };
  window.setInterval = (f, ms, ...a) => { let due = now + (+ms || 0); return often(() => { reach(due); due = now + (+ms || 0); run(f, a); }, ms); };
  window.__koda_moving = () => (wanted.size > 0 || performance.now() - moved < 100) && (now < until || performance.now() < 1500);        // the picture waits for it, also where frames come slowly or, for a display that sleeps, not at all
})();"""


def noon_ms() -> int:
    """When it is in a page nobody plays with: today, so that a calendar opens where the user expects it."""
    return int(datetime.now().replace(hour=12, minute=0, second=0, microsecond=0).timestamp() * 1000)


def _init(script: str) -> str:
    """What runs before anything of the page. A picture that may be compared with another one has a clock of its own, but where a script plays with the page the real one runs."""
    return _DICE if script else _DICE + _OWN_CLOCK % noon_ms()


PLAY_MS = 10_000


def _played(script: str) -> str:
    """An expression that runs a script in the page and leaves in __koda_played what it came to. Dialogs would wait for somebody: they are answered with yes, and what they said is kept. A second window is only said to be open."""
    return f"""(async () => {{
  const __koda = {{ dialogs: [], own: [window.alert, window.confirm, window.prompt, window.open], tab: (e) => {{ const a = e.target.closest && e.target.closest("a[target=_blank]"); if (a) __koda.dialogs.push("new window: " + a.href); }}, hint: (e) => __koda.dialogs.push("a field is empty or not valid (" + (e.target.id || e.target.name || e.target.type) + "): " + e.target.validationMessage) }};
  window.alert = (m) => {{ __koda.dialogs.push(String(m)); }};
  window.confirm = (m) => {{ __koda.dialogs.push(String(m)); return true; }};
  window.prompt = (m, given) => {{ __koda.dialogs.push(String(m)); return given === undefined ? "" : String(given); }};
  addEventListener("invalid", __koda.hint, true);
  addEventListener("click", __koda.tab, true);
  window.open = (where) => {{
    __koda.dialogs.push("new window: " + (where || "an empty window"));
    const nothing = () => {{}};
    return {{ closed: false, close() {{ this.closed = true; }}, focus: nothing, blur: nothing, print: nothing, postMessage: nothing, addEventListener: nothing,
      location: {{ href: String(where || "") }}, document: {{ write: nothing, writeln: nothing, open: nothing, close: nothing, title: "", head: document.createElement("head"), body: document.createElement("body") }} }};
  }};
  window.__koda_played = null;
  try {{
    __koda.work = (async () => {{
{script}
    }})();
    __koda.value = await Promise.race([__koda.work, new Promise((_, no) => setTimeout(() => no(new Error("did not end within {PLAY_MS // 1000} seconds")), {PLAY_MS}))]);
    __koda.done = {{ value: __koda.value === undefined ? null : typeof __koda.value === "string" ? __koda.value : JSON.stringify(__koda.value) }};
  }} catch (e) {{
    __koda.done = {{ error: (e && e.name ? e.name + ": " : "") + (e && e.message || e) }};
  }}
  [window.alert, window.confirm, window.prompt, window.open] = __koda.own;
  removeEventListener("invalid", __koda.hint, true);
  removeEventListener("click", __koda.tab, true);
  return window.__koda_played = {{ ...__koda.done, dialogs: __koda.dialogs }};
}})()"""


class RenderError(ToolException):
    """A render that could not be made. The message is what the agent reads."""


class _NoBrowser(RenderError):
    """Playwright or its chromium is not installed."""


@dataclass
class RenderTarget:
    kind: str  # "file" or "url"
    target: str
    url: str
    path: Path | None = None
    servers: tuple[str, ...] = ()       # origins it may ask beside its own


@dataclass
class RenderResult:
    name: str
    png: Path
    dom: Path
    meta: Path
    width: int
    height: int
    viewport: tuple[int, int]
    full_page: bool = False
    height_capped: bool = False
    console_errors: list[str] = field(default_factory=list)
    blocked_urls: list[str] = field(default_factory=list)
    boxes: list[DomBox] = field(default_factory=list)
    content_type: str = ""  # Content-Type the server sent for the document, before any override
    content_type_overridden: bool = False  # the document was fulfilled as text/html because of that value
    played: dict | None = None  # see webkit.Shot, as for the next three
    at: str = ""
    apps: list[str] = field(default_factory=list)
    saved: str = ""

    @property
    def blocked(self) -> int:
        return len(self.blocked_urls)

    @property
    def rel_png(self) -> str:
        return f"{store.RENDERS_DIR}/{self.name}{store.PNG_SUFFIX}"

    @property
    def rel_dom(self) -> str:
        return f"{store.RENDERS_DIR}/{self.name}{store.DOM_SUFFIX}"


def parse_viewport(viewport: str) -> tuple[int, int]:
    m = re.fullmatch(r"\s*(\d+)\s*[xX×]\s*(\d+)\s*", viewport or "")
    if not m:
        raise RenderError(f"The viewport has the wrong form (WxH, for example {DEFAULT_VIEWPORT}): {viewport}")
    w, h = int(m.group(1)), int(m.group(2))
    if not (MIN_SIDE <= w <= MAX_SIDE and MIN_SIDE <= h <= MAX_SIDE) or w * h > MAX_AREA:
        raise RenderError(
            f"The viewport has to be {MIN_SIDE} to {MAX_SIDE} in width and in height, with an area of at most {MAX_AREA:,}px: {w}x{h}"
        )
    return w, h


def sanitize_name(name: str) -> str:
    """Keep [A-Za-z0-9._-], drop leading dots so no name hides itself or climbs, fall back to 'page'.

    The src__ prefix is reserved for parses of workspace images (store.SOURCE_PREFIX), so a render
    named src__design would share its parse file with design.png; the prefix is stripped.
    """
    cleaned = re.sub(r"[^A-Za-z0-9._-]", "_", name or "").lstrip("._")
    while cleaned.startswith(store.SOURCE_PREFIX):
        cleaned = cleaned[len(store.SOURCE_PREFIX):].lstrip("._")
    return cleaned or "page"


def check_target(ws: Workspace, target: str) -> RenderTarget:
    """A workspace HTML file (opened as file://) or an http URL on 127.0.0.1 or localhost."""
    target = (target or "").strip()
    if not target:
        raise RenderError("The target to render is empty")
    if "://" in target:
        u = urlparse(target)
        if u.scheme != "http" or (u.hostname or "").lower() not in LOCAL_HOSTS:
            raise RenderError(NOT_LOCAL)
        return RenderTarget(kind="url", target=target, url=target)
    try:
        path = ws.resolve(target)
    except SandboxError as e:
        raise RenderError(str(e)) from e
    if path.suffix.lower() not in HTML_EXTENSIONS:
        raise RenderError(f"Not an HTML file (.html or .htm): {target}")
    if not path.is_file():
        raise RenderError(f"There is no such file: {target}")
    return RenderTarget(kind="file", target=target, url=path.as_uri(), path=path)


def source_digest(ws: Workspace) -> str:
    """The state of every source file at render time. Not .gitignore but these names decide what is none: a page can be a build in dist/."""
    h = hashlib.sha256()
    for folder, dirs, names in os.walk(ws.root):
        dirs[:] = sorted({*dirs} - {".git", ".venv", ".koda", "node_modules", "__pycache__"})
        for name in sorted(names):
            path = os.path.join(folder, name)
            h.update(f"{os.path.relpath(path, ws.root)}\0{content_id(path)}\n".encode("utf-8", "surrogateescape"))
    return h.hexdigest()


def derive_name(ws: Workspace, target: RenderTarget, name: str = "") -> str:
    """Explicit name, else site/index.html -> site_index and http://localhost:3000/app -> localhost_3000_app."""
    if name and name.strip():
        return sanitize_name(name.strip())
    if target.kind == "file":
        rel = target.path.relative_to(ws.root).with_suffix("")
        return sanitize_name("_".join(rel.parts))
    u = urlparse(target.url)
    parts = [u.hostname or "localhost", str(u.port or 80)]
    parts += [seg for seg in (u.path or "").split("/") if seg]
    return sanitize_name("_".join(parts))


def _file_allowed(ws: Workspace, url: str) -> bool:
    """A file: URL under the workspace root. .koda/ is koda's own state (sessions, memory, artifacts)
    and stays hidden from the page as Workspace.resolve hides it from the tools; only .koda/renders/,
    the one folder the screen tools read back, may be loaded."""
    try:
        p = Path(url2pathname(urlparse(url).path)).resolve()
    except (ValueError, OSError):
        return False
    if not (p == ws.root or ws.root in p.parents):
        return False
    parts = p.relative_to(ws.root).parts
    if parts and parts[0].lower() == ".koda":
        return len(parts) >= 2 and parts[1] == "renders"
    return True


def _origin(url: str) -> tuple[str, str, int | None]:
    u = urlparse(url)
    return (u.scheme, (u.hostname or "").lower(), u.port or (80 if u.scheme == "http" else 443 if u.scheme == "https" else None))


def _allow_request(ws: Workspace, target: RenderTarget, url: str) -> bool:
    if url.startswith(("data:", "blob:", "about:")):
        return True
    if url.startswith("file:"):
        return target.kind == "file" and _file_allowed(ws, url)
    return url.startswith(("http:", "https:")) and _origin(url) in {_origin(target.url), *map(_origin, target.servers)}


def _first_line(text: str) -> str:
    return (str(text).strip().splitlines() or [""])[0][:MAX_CONSOLE_CHARS]


_absent = Path()        # the browser that Playwright did not find at the last try


def _with_chromium(ws: Workspace, target: RenderTarget, viewport: tuple[int, int], full_page: bool, script: str = "") -> Shot:
    global _absent
    if _absent != Path() and not _absent.exists():          # each try costs time and leaves two empty folders behind
        raise _NoBrowser(PLAYWRIGHT_MISSING)
    try:
        from playwright.sync_api import sync_playwright
    except ImportError as e:
        raise _NoBrowser(PLAYWRIGHT_MISSING) from e

    vw, vh = viewport
    blocked: list[str] = []
    console: list[tuple[str, str]] = []
    page_errors: list[str] = []
    document_type: dict[str, str] = {}
    height_capped = False

    def on_route(route):
        url = route.request.url
        if not _allow_request(ws, target, url):
            blocked.append(url)
            route.abort("blockedbyclient")
            return
        if not url.startswith(("http:", "https:")):
            route.continue_()
            return
        # The server answers through koda, not the browser, so a same-origin 3xx cannot bounce the
        # page to another origin: the Location is checked like any other request before it is followed.
        try:
            response = route.fetch(max_redirects=0)
        except Exception:
            route.abort("connectionfailed")
            return
        location = response.headers.get("location")
        if 300 <= response.status < 400 and location:
            dest = urljoin(url, location)
            if not _allow_request(ws, target, dest):
                blocked.append(dest)
                route.abort("blockedbyclient")
                return
        if route.request.resource_type == "document" and response.status < 300:
            # A static server that labels the page application/octet-stream makes Chromium download it
            # ("Download is starting"), text/plain shows the markup as one text block, and no header
            # decodes UTF-8 as Latin-1. The caller asked for a page, so documents are always served as HTML.
            ct = response.headers.get("content-type", "")
            if "html" not in ct.lower():
                document_type["original"] = ct
                route.fulfill(response=response, content_type="text/html; charset=utf-8")
                return
        route.fulfill(response=response)

    def on_web_socket(ws_route):
        # Not calling connect_to_server leaves the socket mocked, so nothing reaches another server.
        if _allow_request(ws, target, re.sub("^ws", "http", ws_route.url)):
            ws_route.connect_to_server()
        else:
            blocked.append(ws_route.url)

    def on_console(msg):
        if msg.type == "error":
            location = msg.location or {}
            console.append((msg.text, str(location.get("url") or "")))

    with sync_playwright() as p:
        try:
            browser = p.chromium.launch(headless=True, timeout=LAUNCH_TIMEOUT_MS)
        except Exception as e:      # not installed, or on a Linux without the libraries it needs
            detail, _absent = " ".join(str(e).split()), Path(str(e).split("\n")[0].partition(" doesn't exist at ")[2].strip())
            raise _NoBrowser(PLAYWRIGHT_MISSING if re.search("xecutable|install|missing", detail, re.I) else f"The browser could not be started ({detail[:MAX_CONSOLE_CHARS]}). {PLAYWRIGHT_MISSING}") from e
        try:
            context = browser.new_context(
                viewport={"width": vw, "height": vh}, device_scale_factor=1, timezone_id="UTC", locale="en-US",
                service_workers="block",
            )
            # context.route sees a popup's first request; page.route does not.
            context.route("**/*", on_route)
            context.route_web_socket("**/*", on_web_socket)
            page = context.new_page()
            context.on("page", lambda popup: popup is not page and popup.close())
            page.add_init_script(_init(script))
            page.on("console", on_console)
            page.on("pageerror", lambda err: page_errors.append(_first_line(err)))
            try:
                response = page.goto(target.url, wait_until="load", timeout=GOTO_TIMEOUT_MS)
            except Exception as e:
                if "Download is starting" in str(e):
                    raise RenderError("The browser took the target for a download. It is not an HTML document, or the server sends "
                                      "Content-Disposition: attachment") from e
                raise RenderError(f"The page cannot be opened ({type(e).__name__}): {_first_line(e)}") from e
            if "original" in document_type:
                content_type = document_type["original"].strip()
            else:
                content_type = (response.headers.get("content-type", "") if response else "").strip()
            page.wait_for_timeout(SETTLE_MS)
            played = None
            if script:
                try:
                    played = evaluate_isolated(page, _played(script), PLAY_MS + 5000, own_world=True)
                except Exception as e:
                    played = {"gone": True} if re.search("navigated|context was destroyed", str(e)) else {"error": _first_line(e)}
                    with contextlib.suppress(Exception):
                        page.wait_for_load_state(timeout=GOTO_TIMEOUT_MS)
                page.wait_for_timeout(SETTLE_MS)
            else:
                with contextlib.suppress(Exception):        # a picture of what moves is better than none
                    for _ in range(MOVING_S * 10):
                        if not evaluate_isolated(page, "!!window.__koda_moving && window.__koda_moving()", own_world=True):
                            break
                        page.wait_for_timeout(100)
            with contextlib.suppress(Exception):        # the picture holds animations still by itself and lets them go again, and the boxes, which are measured behind it, would show another moment
                evaluate_isolated(page, webkit.STILL)
            shot: dict = {
                "full_page": full_page, "scale": "css", "animations": "disabled", "caret": "hide",
                "timeout": SCREENSHOT_TIMEOUT_MS,
            }
            if full_page:
                doc_height = _evaluate(page, DOC_HEIGHT_JS)
                if isinstance(doc_height, (int, float)) and doc_height > MAX_FULL_PAGE_HEIGHT:
                    height_capped = True
                    shot["clip"] = {"x": 0, "y": 0, "width": vw, "height": MAX_FULL_PAGE_HEIGHT}
            try:
                png = page.screenshot(**shot)
            except Exception as e:
                raise RenderError(f"The screenshot has failed ({type(e).__name__}): {_first_line(e)}") from e
            try:
                boxes = extract_dom_boxes(page, store.png_size(png) or (vw, vh), EVALUATE_TIMEOUT_MS)
            except Exception as e:
                raise RenderError(f"Extracting the DOM has failed ({type(e).__name__}): {_first_line(e)}") from e
            at = "" if webkit._same(page.url, target.url) else page.url
        finally:
            browser.close()

    blocked_set = set(blocked)
    errors: list[str] = []
    for text, url in console:
        if "ERR_BLOCKED_BY_CLIENT" in text:
            continue
        if text.startswith("Failed to load resource") and url in blocked_set:
            continue
        errors.append(_first_line(text) + (f" ({url})" if url and text.startswith("Failed to load resource") else ""))
    return Shot(png, boxes, errors + page_errors, blocked, height_capped, content_type, "original" in document_type, played, at)


def _with_webkit(ws: Workspace, target: RenderTarget, viewport: tuple[int, int], full_page: bool, script: str = "", running: list | None = None) -> Shot:
    try:
        shot = webkit.shoot(target.url, ws.root, viewport, full_page, _played(script) if script else "", init=_init(script), measure=DOC_HEIGHT_JS, boxes=DOM_BOXES_JS,
                            tallest=MAX_FULL_PAGE_HEIGHT, patience_s=GOTO_TIMEOUT_MS / 1000, settle_s=SETTLE_MS / 1000, moving_s=MOVING_S, running=running, servers=target.servers)
        shot.boxes = boxes_from_raw(shot.boxes, store.png_size(shot.png) or viewport)
        return shot
    except webkit.Hung as e:
        raise RenderError(f"The page hangs and could not be drawn: {'script, or code that it has called,' if str(e) == 'script' else 'a script of the page'} is caught in a loop that does not end. This fault would hang the user's browser too, so look at the condition that ends the loop") from e
    except ConnectionError as e:
        raise RenderError(f"The page cannot be opened: {target.url}" + (f" ({e})" if str(e) else "")) from e
    except RuntimeError as e:
        raise RenderError(f"It could not be drawn with the WebKit of macOS either ({e}). {PLAYWRIGHT_MISSING}") from e


def _render(ws: Workspace, target: RenderTarget, name: str, viewport: tuple[int, int], full_page: bool, script: str = "", running: list | None = None) -> RenderResult:
    digest = source_digest(ws)
    try:
        shot = _with_chromium(ws, target, viewport, full_page, script)
    except _NoBrowser:
        if not webkit.available():
            raise
        shot = _with_webkit(ws, target, viewport, full_page, script, running)
    if running and None in running:         # stopped: nothing is written for somebody who has gone
        raise RenderError("Stopped")
    size, boxes, often = store.png_size(shot.png) or viewport, shot.boxes, Counter(_first_line(e) for e in shot.errors)
    errors = [text + (f" ({n} times)" if n > 1 else "") for text, n in often.items()][:MAX_CONSOLE_ERRORS]
    if len(shot.png) > MAX_PNG_BYTES:
        for path in (store.png_path(ws, name), store.dom_path(ws, name), store.meta_path(ws, name),
                     store.render_path(ws, name, store.PARSE_SUFFIX)):
            path.unlink(missing_ok=True)
        raise RenderError(f"The render is larger than 5MB ({size[0]}x{size[1]}). Make the viewport smaller")

    png_file = store.save_png(ws, name, shot.png)
    dom_file = store.save_dom(ws, name, boxes, size)
    meta = store.RenderMeta(
        target=target.target, source_digest=digest, viewport=f"{viewport[0]}x{viewport[1]}", full_page=full_page,
        png_sha256=store.file_sha256(png_file), ordinal=store.next_ordinal(),
        created_at=datetime.now(timezone.utc).isoformat(timespec="seconds"),
    )
    meta_file = store.save_meta(ws, name, meta)
    # Any parse of the previous render under this name describes bytes that no longer exist.
    store.render_path(ws, name, store.PARSE_SUFFIX).unlink(missing_ok=True)
    return RenderResult(
        name=name, png=png_file, dom=dom_file, meta=meta_file, width=size[0], height=size[1], viewport=viewport,
        full_page=full_page, height_capped=shot.capped, console_errors=errors, blocked_urls=shot.blocked, boxes=boxes,
        content_type=shot.content_type, content_type_overridden=shot.overridden, played=shot.played, at=shot.at, apps=shot.apps, saved=shot.saved,
    )


def _evaluate(page, expression: str):
    """Isolated-world evaluation with the timeout, turned into a RenderError on failure."""
    try:
        return evaluate_isolated(page, expression, EVALUATE_TIMEOUT_MS)
    except Exception as e:
        raise RenderError(f"Evaluating in the page has failed ({type(e).__name__}): {_first_line(e)}") from e


def render(ws: Workspace, target: str, viewport: str = DEFAULT_VIEWPORT, name: str = "", full_page: bool = False, script: str = "", running: list | None = None, ports=set) -> RenderResult:
    """Render a workspace HTML file or a localhost URL headlessly into .koda/renders/<name>.{png,dom.json,meta.json}. script: runs in the page before the picture is taken. running: see webkit._run(). ports: says at which ports the servers of this project listen. The page may ask them as well: a front end that is served here has its data from there.

    Raises RenderError with the message to show. The sync Playwright API refuses to run on a thread
    that has a running event loop, so in that case the work moves to a helper thread.
    """
    checked = check_target(ws, target)
    open_ = ports() if checked.kind == "url" or not script else None        # nobody was asked about a script in a file, because it can change nothing
    checked.servers = tuple(f"http://{host}:{port}" for port in sorted(open_ or ()) for host in sorted(LOCAL_HOSTS))
    size = parse_viewport(viewport)
    final_name = derive_name(ws, checked, name)
    store.renders_dir(ws)
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        out = _render(ws, checked, final_name, size, full_page, script, running)
    else:
        with ThreadPoolExecutor(max_workers=1) as pool:
            out = pool.submit(_render, ws, checked, final_name, size, full_page, script, running).result()
    late = ports() - open_ if out.blocked_urls and open_ is not None else set()
    dead: dict[str, list[str]] = {}
    for url in webkit.unheard(out.blocked_urls, late):        # nothing there was kept from the page
        dead.setdefault(urlparse(url).netloc, []).append(url)
    out.blocked_urls = [url for url in out.blocked_urls if url not in sum(dead.values(), [])]
    out.console_errors = [*(f"not loaded: {urls[0]}" + f" and {len(urls) - 1} more" * (len(urls) > 1) + " (no server was listening at that port. See whether it is up and whether the port is right)" for urls in dead.values()), *out.console_errors][:MAX_CONSOLE_ERRORS]
    return out
