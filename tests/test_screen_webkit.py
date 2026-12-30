"""Pages rendered with the WebKit of macOS: real renders, without a browser and without a window."""
from __future__ import annotations

import asyncio
import base64
import contextlib
import functools
import hashlib
import http.server
import json
import socket
import struct
import subprocess
import sys
import threading
import time
import unicodedata
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest
from harness import invoke

from koda.screen import render as R
from koda.screen import webkit as W
from koda.tools.screen import make_screen_tools
from koda.workspace import Workspace

pytestmark = pytest.mark.skipif(sys.platform != "darwin", reason="WebKit comes with macOS")


@pytest.fixture
def ports():
    """Of the servers koda has started. A test adds its own."""
    return set()


@pytest.fixture
def page(tmp_path, monkeypatch, ports):
    """page(html, **files) -> what render_page says of it, without Playwright's chromium."""
    def none(*args):
        raise R._NoBrowser(R.PLAYWRIGHT_MISSING)

    monkeypatch.setattr(R, "_with_chromium", none)
    tool = next(t for t in make_screen_tools(Workspace(tmp_path), None, lambda: ports) if t.name == "render_page")
    tool.handle_tool_error = True           # as in agent/calls.py

    def go(html="", target="index.html", files=None, **args):
        (tmp_path / "index.html").write_text("<!DOCTYPE html><meta charset=utf-8>" + html, encoding="utf-8")
        for name, text in (files or {}).items():
            (tmp_path / name).write_text(text, encoding="utf-8")
        out = invoke(tool, target=target, **args)
        if "with the WebKit of macOS either" in out:
            pytest.skip(out)        # no screen to render for, as over ssh
        return out
    return go


def test_a_fault_that_only_shows_when_the_page_runs_is_named_with_its_line(page):
    out = page("<body><h1>메모</h1><p>목록</p>\n<script>\nconst rgb = null;\ndocument.body.append(rgb.join(','));\n</script>")
    assert "console errors: 1 · outside requests blocked: 0 · DOM elements: 2\n" in out and "Console: TypeError" in out and "rgb.join" in out and "(index.html:4)" in out


def test_what_a_file_may_not_do_in_a_browser_it_may_not_do_here(page):
    out = page('<body><h1>앱</h1><script type="module">import {x} from "./m.js"; document.title = x</script>', files={"m.js": "export const x = 1"})
    assert "console errors: 1 ·" in out and "m.js (the file is there." in out and "Serve it from a server or" in out


def test_nothing_from_outside_is_loaded_and_that_is_no_fault(page):
    out = page('<link rel="stylesheet" href="https://example.invalid/a.css"><body><h1>차트</h1><img src="missing.png"><canvas width="50" height="50"></canvas><script>console.error("직접", {a: 1})</script>')
    assert "outside requests blocked: 1 ·" in out and "console errors: 2 ·" in out and "missing.png" in out and '직접 {"a":1}' in out and "Blocked addresses: https://example.invalid/a.css" in out
    assert "DOM elements: 2\n" in out          # a picture that is not there takes no room, a canvas does


def test_a_page_looks_the_same_every_time_and_can_be_taken_whole(page, tmp_path):
    html = "<body style='margin:0'><h1>긴 화면</h1><p id=t></p><div style='height:1500px'></div><b>끝</b><script>t.textContent = new Date().toISOString() + Math.random()</script>"
    assert page(html, name="a").startswith("Rendered · .koda/renders/a.png · 1280x800 · console errors: 0 ·")
    page(html, name="b")
    renders = tmp_path / ".koda" / "renders"
    assert (renders / "a.png").read_bytes() == (renders / "b.png").read_bytes() and f"{datetime.fromtimestamp(R.noon_ms() / 1000, timezone.utc):%Y-%m-%dT%H:%M}:00.000Z" in (renders / "a.dom.json").read_text(encoding="utf-8")
    size = page(html, name="whole", viewport="600x400", full_page=True).split(" · ")[2]
    assert size.startswith("600x1") and int(size.split("x")[1]) > 1500
    assert "4000" in page("<body style='margin:0'><div style='height:9000px'>x</div>", full_page=True).split("\n")[0] and "height limit applied" in page("<body><div style='height:9000px'>x</div>", full_page=True)


def test_the_clock_runs_where_a_script_plays_with_the_page(page):
    html = "<body><p id=left>3</p><script>const end = Date.now() + 300; const t = setInterval(() => { if (Date.now() >= end) { left.textContent = '끝'; clearInterval(t) } }, 20)</script>"
    out = page(html, script="const at = Date.now(); await new Promise(r => setTimeout(r, 500)); return [left.textContent, Date.now() - at >= 490, new Date().toISOString().slice(0, 13)]")
    assert '["끝",true,"' in out and any(f"{datetime.now(timezone.utc) - timedelta(minutes=m):%Y-%m-%dT%H}" in out for m in (0, 2))


def test_what_moves_is_seen_in_its_place(page, tmp_path):
    out = page("""<style>@keyframes in { from { opacity: 0 } to { opacity: 1 } } .card { animation: in 2s ease 1s both }</style>
        <body><p class=card>나타나는 카드</p><h1 id=n></h1><script>let i = 0; (function f() { n.textContent = document.hidden + ' ' + (++i > 3); requestAnimationFrame(f) })()</script>""")
    boxes = (tmp_path / ".koda" / "renders" / "index.dom.json").read_text(encoding="utf-8")
    assert "DOM elements: 2\n" in out and "나타나는 카드" in boxes and "false true" in boxes


APP = """<body><input id=t><button id=add>추가</button><button id=clear>비우기</button><ul id=list></ul><script>
const items = JSON.parse(localStorage.getItem('items') || '[]');
const draw = () => { list.innerHTML = items.map(x => `<li>${x}</li>`).join(''); localStorage.setItem('items', JSON.stringify(items)); };
add.onclick = () => { if (!t.value) return alert('비어 있어요'); setTimeout(() => { items.push(t.value); t.value = ''; draw(); }, 50); };
clear.onclick = () => { if (confirm('모두 지울까요?')) { items.length = 0; draw(); } };
draw();
</script>"""


def test_the_agent_can_use_the_page(page, tmp_path):
    out = page(APP, script="add.click(); t.value = '우유'; add.click(); await new Promise(r => setTimeout(r, 200)); return [list.innerText, localStorage.length]").split("\n")
    assert out[0].startswith("Rendered") and out[1] == 'Script result: ["우유",1]' and out[2] == "Dialogs that came up: 비어 있어요"
    assert "우유" in (tmp_path / ".koda" / "renders" / "index.dom.json").read_text(encoding="utf-8")        # the picture is of afterwards
    again = page(APP, script="const before = list.innerText; t.value = '빵'; add.click(); await new Promise(r => setTimeout(r, 200)); clear.click(); return `${before}|${list.innerText}|`")
    assert "Script result: ||" in again and "모두 지울까요?" in again         # it begins with nothing each time, and yes is what a dialog hears


def test_a_script_that_fails_or_never_ends_says_so(page, monkeypatch):
    assert "Script error: TypeError" in page(APP, script="document.querySelector('#nope').click()").split("\n")[1]
    assert "Script error: SyntaxError" in page(APP, script="return (").split("\n")[1]
    monkeypatch.setattr(R, "PLAY_MS", 1000)
    assert "did not end within" in page(APP, script="await new Promise(() => {})").split("\n")[1]
    assert "no value returned" in page(APP, script="add.focus()")


@pytest.fixture
def served(tmp_path):
    """The address of a server that hands out the workspace. served.asked: what it was asked for. /500 breaks down, /slow takes its time, /to500 and /away lead on, /dies hangs up, /kind/<type> sends a page as that type, /export.<csv or zip> a file to keep, /chat says hello through a socket."""
    class Handler(http.server.SimpleHTTPRequestHandler):
        def log_message(self, *a): pass

        def do_GET(self):
            served.asked.append(self.path)
            if self.path == "/slow":
                threading.Event().wait(served.slow)
                self.send_response(200)
                self.end_headers()
            elif self.path in ("/to500", "/away"):
                self.send_response(302)
                self.send_header("Location", "/500" if self.path == "/to500" else served.led)
                self.end_headers()
            elif self.path == "/dies":
                self.connection.shutdown(socket.SHUT_RDWR)
            elif self.path == "/chat":
                accept = base64.b64encode(hashlib.sha1((self.headers["Sec-WebSocket-Key"] + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode()).digest()).decode()
                self.wfile.write(f"HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Accept: {accept}\r\n\r\n".encode() + b"\x81\x05hello")
                threading.Event().wait(1)
            elif self.path.startswith("/kind/"):
                self.send_response(200)
                self.send_header("Content-Type", self.path[6:])
                self.end_headers()
                self.wfile.write(b"<h1>x</h1>")
            elif self.path.startswith("/export."):
                self.send_response(200)
                self.send_header("Content-Type", "text/csv" if self.path.endswith("csv") else "application/zip")
                self.send_header("Content-Disposition", f"attachment; filename=todos{self.path[7:]}")
                self.end_headers()
                self.wfile.write(b"milk,1\n")
            elif self.path == "/204":
                self.send_response(204)
                self.end_headers()
            elif self.path == "/500":
                self.send_response(500)
                self.end_headers()
                self.wfile.write(b"<h1>Internal Server Error</h1>")
            else:
                super().do_GET()

        def do_POST(self):
            served.asked.append("POST " + self.path)
            served.posted.append(self.rfile.read(int(self.headers["Content-Length"] or 0)).decode())
            self.send_response(204)
            self.end_headers()

    class served(str):
        asked: list = []
        posted: list = []
        led = "https://example.invalid/login"
        slow = 8

    with http.server.ThreadingHTTPServer(("127.0.0.1", 0), functools.partial(Handler, directory=str(tmp_path))) as server:
        server.daemon_threads = True
        threading.Thread(target=server.serve_forever, daemon=True).start()
        yield served(f"http://127.0.0.1:{server.server_port}/")
        server.shutdown()


def test_timers_and_frames_run_at_full_speed(page):
    out = page("<body><p>x</p><script>let ticks = 0, frames = 0; setInterval(() => ticks++, 50); (function f() { frames++; requestAnimationFrame(f) })()</script>",
               script="ticks = frames = 0; for (let i = 0; i < 25; i++) await new Promise(r => setTimeout(r, 100)); return [ticks > 15, frames > 8]")       # WebKit gives one a second to a page nobody sees
    assert "Script result: [true,true]" in out


@pytest.mark.parametrize("html, script, whose", [
    ("<body><p>x</p><script>let x = 1; while (x) {}</script>", "", "a script of the page"),
    ("<body><button id=b>눌러</button><script>b.onclick = () => { while (true) {} }</script>", "b.click()", "script, or code that it has called"),
    ("<body><button id=b>눌러</button><script>b.onclick = () => setTimeout(() => { while (true) {} }, 50)</script>", "b.click(); await new Promise(r => setTimeout(r, 300))", "script, or code that it has called"),
])
def test_a_page_that_hangs_is_not_a_missing_browser(page, monkeypatch, html, script, whose):
    monkeypatch.setattr(R, "GOTO_TIMEOUT_MS", 1500)
    out = page(html, script=script)
    assert out.startswith("The page hangs") and whose in out and "no browser to draw with" not in out


@pytest.mark.parametrize("html, what", [
    ("<style>@import url('https://example.invalid/font.css');</style><body><p>x</p>", "https://example.invalid/font.css"),
    ("<style>@font-face { font-family: Z; src: url(https://example.invalid/z.woff2) } p { font-family: Z }</style><body><p>x</p>", "https://example.invalid/z.woff2"),
    ("<style>p { background: url(https://example.invalid/hero.jpg) }</style><body><p>x</p>", "https://example.invalid/hero.jpg"),
    ("<body><p>x</p><iframe src='https://example.invalid/map'></iframe>", "https://example.invalid/map"),
    ('<script type="importmap">{"imports": {"three": "https://example.invalid/three.js"}}</script><body><p>x</p><script type="module">import * as T from "three"</script>', "https://example.invalid/three.js"),
    ("<body><p>x</p><script>fetch('https://example.invalid/w').catch(() => {})</script>", "https://example.invalid/w"),
    ("<body><p>x</p><script>const r = new XMLHttpRequest(); r.open('GET', 'https://example.invalid/r'); r.send()</script>", "https://example.invalid/r"),
    ("<body><p>x</p><script>new WebSocket('ws://127.0.0.1:PORT/chat')</script>", "ws://127.0.0.1:PORT/chat"),
])
def test_whatever_koda_blocks_is_named_as_blocked(page, behind, html, what):
    html, what = html.replace("PORT", behind), what.replace("PORT", behind)
    out = page(html)
    assert "outside requests blocked: 1 ·" in out.split("\n")[0] and f"Blocked addresses: {what}" in out and "Serve it from a server or" not in out


def test_a_fault_only_a_page_opened_as_a_file_has_is_a_fault(page):
    out = page("<body><ul id=menu></ul><script>let menu; fetch('menu.json').then(r => r.json()).then(m => { menu = m }).catch(() => {}); setTimeout(() => { menu.items.map(String) }, 100)</script>", files={"menu.json": '{"items": []}'})
    assert "console errors: 2 ·" in out and "Console: TypeError: undefined is not an object (evaluating 'menu.items')" in out and "menu.json (the file is there." in out


def test_what_is_there_but_may_not_be_loaded_says_why(page):
    out = page('<body><img src=""><p>x</p><script type="module" src="./main.js"></script>', files={"main.js": "export {}"})
    assert "console errors: 1 ·" in out and "main.js (the file is there. In a page that is opened as a file" in out         # and an image without an address is no fault


@pytest.mark.parametrize("html, files, said", [
    ("<script type=module>import {draw} from './draw.js'; draw('https://example.invalid/v1')</script>", {"draw.js": "export const draw = 1"}, "draw.js (the file is there."),
    ("<script type=module>import './nope.js'</script>", {}, "/nope.js"),
    ("<script type=module>import * as T from 'three'</script>", {}, "'three' does not resolve"),
    ("<style>p { background: url(nope.png) }</style>", {}, "/nope.png"),
    ("<link rel=stylesheet href=a.css>", {"a.css": "@import 'reset.css'; p { color: red }"}, "/reset.css"),
    ("<script>new Image().src = 'plyer.png'</script>", {}, "/plyer.png"),
])
def test_what_is_missing_is_named_and_not_who_asked_for_it(page, html, files, said):
    out = page(f"<body><p>x</p>{html}", files=files)
    assert "console errors: 1 · outside requests blocked: 0 ·" in out and said in out.split("Console: ")[1]


def test_a_file_of_the_page_that_leans_on_the_outside_is_no_fault(page, served):
    files = {"a.css": "@import url('https://example.invalid/font.css'); p { width: 321px }", "main.js": "import 'https://example.invalid/three.js'"}
    for target, body in (("index.html", ""), (served, "<script type=module src=main.js></script>")):
        out = page(f"<link rel=stylesheet href=a.css><body><p id=p>x</p>{body}", files=files, target=target, script="return p.offsetWidth")
        assert "console errors: 0 ·" in out and "Script result: 321" in out and "https://example.invalid/font.css" in out and ("three.js" in out) == bool(body)


def test_a_fault_that_comes_again_and_again_is_one_line(page):
    out = page("<body><p>x</p><script>let n = 0; const t = setInterval(() => { if (++n > 11) clearInterval(t); null.x }, 5); setTimeout(() => { undefined.other }, 100)</script>")
    assert "console errors: 2 ·" in out and "(evaluating 'null.x') (index.html:1) (12 times)" in out and "undefined.other" in out


def test_a_whole_page_is_laid_out_for_the_viewport_it_is_asked_for(page, tmp_path):
    html = "<style>body { margin: 0 } section { height: 100vh }</style><body><section><b>하나</b></section><section><b>둘</b></section><footer>끝</footer>"
    out = page(html, viewport="800x600", full_page=True, script="return innerWidth")
    boxes = json.loads((tmp_path / ".koda" / "renders" / "index.dom.json").read_text(encoding="utf-8"))["boxes"]
    top = {b["text"]: b["bbox_px"][1] for b in boxes}
    assert "Script result: 800" in out and 600 <= top["둘"] < 610 and 1200 <= top["끝"] < 1210        # no scroll bar takes its width


def test_a_page_that_may_read_files_has_no_way_out(page):
    said = page("<body><p>x</p><script>const see = () => [typeof RTCPeerConnection, typeof WebTransport]; if (location.protocol === 'file:') fetch('index.html').then(() => { throw new Error('가능: ' + see()) }, () => {}); setTimeout(() => null.x, 50)</script>")       # the fault without a place brings the second look
    assert "가능: undefined,undefined" in said


def test_koda_s_own_folder_is_closed_to_a_page(page, tmp_path):
    for folder in ("sessions", "renders"):
        (tmp_path / ".koda" / folder).mkdir(parents=True, exist_ok=True)
        (tmp_path / ".koda" / folder / "a.js").write_text(f"document.title += '{folder}'")
    out = page("<body><p>x</p><script src='.koda/sessions/a.js'></script><script src='.koda/renders/a.js'></script>", script="return document.title")
    assert "Script result: renders" in out


def test_events_come_as_in_front_of_a_person(page):
    out = page("""<style>.gone { opacity: 0; transition: opacity .1s } @keyframes in { from { opacity: 0 } } .new { animation: in .1s }</style><body><input id=a><p id=b>x</p><p id=c>y</p><script>
        window.seen = []; a.onfocus = () => seen.push('focus'); a.addEventListener('blur', () => seen.push('blur')); b.ontransitionend = () => seen.push('faded'); c.onanimationend = () => seen.push('came')</script>""",
        script="a.focus(); a.blur(); b.className = 'gone'; c.className = 'new'; await new Promise(r => setTimeout(r, 700)); return seen.sort()")
    assert 'Script result: ["blur","came","faded","focus"]' in out


_SILENCE = "data:audio/wav;base64," + base64.b64encode(b"RIFF" + struct.pack("<I", 8036) + b"WAVEfmt " + struct.pack("<IHHIIHH", 16, 1, 1, 8000, 8000, 1, 8) + b"data" + struct.pack("<I", 8000) + b"\x80" * 8000).decode()


@pytest.mark.parametrize("html, script, came_to", [
    ("<ul id=u><li id=a>우유</li></ul><script>a.onclick = () => { a.animate([{opacity: 1}, {opacity: 0}], 200).onfinish = () => a.remove() }</script>", "a.click(); await rest(600); return u.children.length", "0"),
    ("<style>input:focus { width: 300px } .m ul { display: none } .m:focus-within ul { display: block }</style><div class=m><input id=a><ul id=u><li>메뉴</ul></div>", "a.focus(); return [a.offsetWidth > 300, u.offsetHeight > 0]", "[true,true]"),
    (f"<h1 id=t>대기</h1><button id=b></button><script>const bell = new Audio('{_SILENCE}'), ctx = new AudioContext(); b.onclick = async () => {{ await bell.play(); await ctx.resume(); t.textContent = '진행 중' }}</script>", "b.click(); await rest(900); return t.textContent", "진행 중"),
    ("<button id=b></button><script>b.onclick = async () => { const v = document.startViewTransition(() => { document.body.className = 'dark' }); await v.ready; window.ready = true }</script>", "b.click(); await rest(500); return [document.body.className, window.ready]", '["dark",true]'),
    ("<button id=b></button><p id=o>재생</p><script>b.onclick = () => navigator.clipboard.writeText('#f00'); document.addEventListener('visibilitychange', () => { if (document.hidden) o.textContent = '일시정지' })</script>",
     "let copied; navigator.clipboard.writeText = async (t) => { copied = t }; b.click(); Object.defineProperty(document, 'hidden', { get: () => true, configurable: true }); document.dispatchEvent(new Event('visibilitychange')); return [copied, o.textContent]", '["#f00","일시정지"]'),
    ("<h2 id=done>끝난 일</h2><script>let value = 0, work = 25, own = 'x', dialogs = [1]</script>", "value++; return [value, work, own, dialogs, done.innerText]", '[1,25,"x",[1],"끝난 일"]'),
])
def test_what_works_in_front_of_a_person_works_here(page, html, script, came_to):
    out = page("<body>" + html, script="const rest = (ms) => new Promise(r => setTimeout(r, ms)); " + script)
    assert f"Script result: {came_to}\n" in out and "console errors: 0 ·" in out


def test_frames_come_also_from_a_display_that_sleeps(page, monkeypatch):
    monkeypatch.setattr(W, "_GUARD", W._GUARD.replace("const frame = window.requestAnimationFrame", "let n = 0; const frame = () => ++n"))
    assert "Script result: 3" in page("<body><p>x</p>", script="let n = 0; for (; n < 3; n++) await new Promise(requestAnimationFrame); return n")


def test_no_window_is_ever_shown(page):
    watch = subprocess.Popen([W._OSASCRIPT, "-l", "JavaScript", "-e", """ObjC.import('CoreGraphics'); const shown = new Set(), end = Date.now() + 5000;
        while (Date.now() < end) { for (const w of ObjC.deepUnwrap(ObjC.castRefToObject($.CGWindowListCopyWindowInfo(1, 0))) || []) if (/osascript/.test(w.kCGWindowOwnerName)) shown.add(JSON.stringify(w.kCGWindowBounds)); delay(0.05) } [...shown].join(' ')"""], stdout=subprocess.PIPE, text=True)
    out = page("<body><form id=f><input id=need required><button id=go>보내기</button></form><input id=c type=color><input id=d type=date><input id=u type=file><select id=s><option>1</select><input id=l list=o><datalist id=o><option>사과</datalist>",
               script="go.click(); for (const x of [c, d, u]) { x.click(); x.showPicker() } s.dispatchEvent(new MouseEvent('mousedown', { bubbles: true, cancelable: true })); print(); l.focus(); document.execCommand('insertText', false, '사'); await new Promise(r => setTimeout(r, 800)); return l.value")
    assert "Script result: 사" in out and "Dialogs that came up: a field is empty or not valid (need): " in out and watch.communicate()[0].strip() == ""


def test_the_clock_of_a_page_goes_on_with_what_it_does(page, tmp_path):
    def shown(html):
        page("<body><h1 id=t>x</h1><script>" + html + "</script>")
        return json.loads((tmp_path / ".koda" / "renders" / "index.dom.json").read_text(encoding="utf-8"))["boxes"][0]["text"]
    assert shown("const t0 = Date.now(); (function f() { const part = Math.min(1, (Date.now() - t0) / 1000); t.textContent = part; if (part < 1) requestAnimationFrame(f) })()") == "1"         # a chart that grows
    assert shown("const t0 = Date.now(); (function f() { const slow = performance.now() + 120; while (performance.now() < slow); const part = Math.min(1, (Date.now() - t0) / 200); t.textContent = part; if (part < 1) requestAnimationFrame(f) })()") == "1"         # and one that is slow about it, as everything is on a busy machine
    assert shown("const at = Date.now(); const due = () => { const left = 50 - (Date.now() - at); left > 0 ? setTimeout(due, left) : t.textContent = '그렸다' }; setTimeout(due, 50)") == "그렸다"         # as lodash waits
    assert shown("const t0 = Date.now(); while (Date.now() - t0 < 100); t.textContent = '끝'") == "끝"
    assert shown("class Day extends Date { name() { return 'day' } } t.textContent = [new Day().name(), new Date() instanceof Date, new Date().constructor === Date, new Date(0).getTime()]") == "day,true,true,0"


def test_a_component_with_a_tree_of_its_own_is_seen(page, tmp_path):
    out = page("<body><my-app></my-app><script>customElements.define('my-app', class extends HTMLElement { connectedCallback() { this.attachShadow({ mode: 'open' }).innerHTML = '<h1>할 일</h1><button>추가</button>' } })</script>")
    assert "DOM elements: 2\n" in out and "할 일" in (tmp_path / ".koda" / "renders" / "index.dom.json").read_text(encoding="utf-8")


def test_an_address_of_another_app_opens_none(page, served, ports):
    lead = "location.href = 'koda-nobody:hello'"          # as mailto: does, but no app has this one
    for out in (page("<body><a id=a href='koda-nobody:hello'>문의</a>", script="a.click(); await new Promise(r => setTimeout(r, 300))"), page(f"<body><p>x</p><script>{lead}</script>"), page(f"<body><p>x</p><script>{lead}</script>", target=served)):
        assert "console errors: 0 · outside requests blocked: 0 ·" in out and "Not opened, because another app opens such addresses: koda-nobody:hello" in out
    out = page("<body><a id=a href='https://example.invalid/j/123'>회의</a>", script="a.click(); await new Promise(r => setTimeout(r, 300)); return 'stays'")
    assert "Blocked addresses: https://example.invalid/j/123" in out and "Script result: stays" in out


def test_an_outside_address_is_named_before_macos_has_said_whose_it_is(page, monkeypatch):
    asks = "owner[call](nobodys, ...more);"
    assert asks in W._JXA
    monkeypatch.setattr(W, "_JXA", W._JXA.replace(asks, ""))         # a Mac that has just started, or one in a data centre, takes its time
    assert "Blocked addresses: https://example.invalid/j/123" in page("<body><a id=a href='https://example.invalid/j/123'>회의</a>", script="a.click(); await new Promise(r => setTimeout(r, 300))")


def test_the_other_name_of_this_machine_leads_on_as_its_own_does(page, served, ports):
    other = served.replace("127.0.0.1", "localhost")
    ports.add(served.split(":")[2].strip("/"))
    assert f"The address has changed: {other}500." in page(f"<body><a id=a href='{other}500'>x</a>", target=served, script="a.click(); await new Promise(r => setTimeout(r, 500))")
    page(f"<body><form id=f method=post action='{other}order'><input name=who value=철수></form>", target=served, script="f.submit(); await new Promise(r => setTimeout(r, 500))")
    assert "POST /order" in served.asked and served.posted[-1] == "who=%EC%B2%A0%EC%88%98"
    out = page(f"<body><a id=a target=_blank href='{other}docs'>문서</a>", target=served, script="a.click(); await new Promise(r => setTimeout(r, 300)); return 'stays'")
    assert "Script result: stays" in out and f"Dialogs that came up: new window: {other}docs" in out and "The address has changed" not in out


def test_a_button_that_leads_outside_by_way_of_the_server_does_not_hold_the_picture_up(page, served):
    began = time.monotonic()
    out = page("<body><a id=a href='/away'>결제</a>", target=served, script="a.click(); await new Promise(r => setTimeout(r, 300)); return 1")
    assert "Blocked addresses: https://example.invalid/login" in out and "Blocked because you have not started it" not in out and time.monotonic() - began < 13


@pytest.mark.parametrize("save", ["URL.createObjectURL(new Blob(['milk,1'], { type: 'text/csv' }))", "'data:image/png;base64,iVBORw0KGgo='"])
def test_a_file_the_page_makes_itself_is_saved_without_a_word(page, served, save):
    out = page("<body><button id=b>내보내기</button>", target=served, script=f"const a = document.createElement('a'); a.href = {save}; a.download = 'todos.csv'; a.click(); await new Promise(r => setTimeout(r, 300)); return 'stays'")
    assert "console errors: 0 · outside requests blocked: 0 ·" in out and "Script result: stays" in out and "another app" not in out


def test_a_page_that_is_made_in_the_page_is_shown(page, served, tmp_path):
    out = page("<body><p>x</p>", target=served, name="made", script="location.href = URL.createObjectURL(new Blob(['<h1>영수증</h1>'], { type: 'text/html;charset=utf-8' })); await new Promise(r => setTimeout(r, 500))")
    assert "The address has changed: blob:" in out and "영수증" in (tmp_path / ".koda" / "renders" / "made.dom.json").read_text(encoding="utf-8")


def test_a_file_the_server_has_for_keeping_is_named_as_such(page, served):
    html, press = "<body><a id=a href='/export.KIND'>받기</a>", "a.click(); await new Promise(r => setTimeout(r, 500)); return 'stays'"
    out = page(html.replace("KIND", "csv"), target=served, script=press)
    assert f"It is a file to download: {served}export.csv. A browser saves it, and the page stays as it is. Here" in out and "opened anew" not in out
    out = page(html.replace("KIND", "zip"), target=served, script=press)
    assert f"It is a file to download: {served}export.zip. A browser saves it, and the page stays as it is\n" in out and "Script result: stays" in out
    assert "sends it as an attachment, so a browser downloads it" in page(target=served + "export.csv")


def test_a_back_end_that_is_not_there_is_a_fault(page, served):
    with socket.create_server(("127.0.0.1", 0)) as s:
        port = s.getsockname()[1]
    type(served).led = f"http://localhost:{port}/login"
    out = page(f"<body><p>x</p><script>for (let i = 0; i < 12; i++) fetch('http://localhost:{port}/items/' + i).catch(() => {{}}); null.items</script>", target=served)
    assert "console errors: 2 · outside requests blocked: 0 ·" in out and f"not loaded: http://localhost:{port}/items/0 and 11 more (no server was listening at that port" in out and "null.items" in out
    assert f"it redirects to {served.led}, but no server listens at that port" in page(target=served + "away")


def test_a_local_server_behind_https_is_not_called_somebody_elses(page, behind):
    out = page(f"<body><p>x</p><script>fetch('https://localhost:{behind}/items').catch(() => {{}})</script>")
    assert "outside requests blocked: 1 ·" in out and "Over https not even a server on this computer gets through in a render" in out and "Blocked because you have not started it" not in out


@pytest.mark.parametrize("url, late, unheard", [("http://localhost:PORT/a", set(), False), ("ws://127.0.0.1:PORT/a", {"PORT"}, True), ("https://example.invalid/a", {"443"}, False)])
def test_a_server_that_has_come_up_since_was_not_there(behind, url, late, unheard):
    url = url.replace("PORT", behind)
    assert W.unheard([url, url], {port.replace("PORT", behind) for port in late}) == [url] * unheard


def test_a_file_in_a_folder_of_any_name_is_the_page_that_was_asked_for(page, tmp_path):
    for name in ("landing (1)", "Q&A's + 더, 50%"):
        (tmp_path / name).mkdir()
        assert "The address has changed" not in page(target=f"{name}/a.html", files={f"{name}/a.html": "<h1>x</h1>"})


@pytest.mark.parametrize("name", [unicodedata.normalize("NFC", "문서/앱"), unicodedata.normalize("NFD", "문서/앱"), unicodedata.normalize("NFC", "café 100%20 #1")])
def test_a_workspace_in_a_folder_of_any_name_can_be_drawn(monkeypatch, tmp_path, name):
    # macOS spells an accent or a Korean letter in parts where it makes an address of a path, and WebKit then takes the page for one outside of its folder.
    root = tmp_path / name
    root.mkdir(parents=True)
    (root / "index.html").write_text("<!DOCTYPE html><meta charset=utf-8><link rel=stylesheet href=모양.css><h1 id=t>메모</h1><script src=../밖.js></script>", encoding="utf-8")
    (root / "모양.css").write_text("h1 { width: 321px }", encoding="utf-8")
    (root.parent / "밖.js").write_text("t.textContent = 'read from outside'", encoding="utf-8")
    monkeypatch.setenv("PLAYWRIGHT_BROWSERS_PATH", "/nonexistent")
    try:
        drawn = R.render(Workspace(root), "index.html", "800x600", "a", False, "return t.offsetWidth + t.textContent")
    except R.RenderError as e:
        if "with the WebKit of macOS either" in str(e):
            pytest.skip(str(e))         # no screen to render for, as over ssh
        raise
    assert drawn.played["value"] == "321메모" and drawn.blocked == 1 and not drawn.console_errors and not drawn.at


@pytest.mark.parametrize("html, script, came_to", [
    ("<p>x</p>", "const u = new SpeechSynthesisUtterance('a'); speechSynthesis.speak(u); return u.volume", "0"),
    ("<button id=b>전체 화면</button><script>b.onclick = () => document.fullscreenElement ? document.exitFullscreen() : document.documentElement.requestFullscreen(); document.addEventListener('fullscreenchange', () => { b.textContent = document.fullscreenElement ? '끝내기' : '전체 화면' })</script>",
     "b.click(); await 0; const one = b.textContent; b.click(); await 0; return [one, b.textContent]", '["끝내기","전체 화면"]'),
    ("<p>x</p>", "try { await navigator.mediaDevices.getUserMedia({ video: true }); return 'seen' } catch (e) { return 'refused' }", "refused"),
])
def test_the_ears_the_screen_and_the_camera_of_the_user_are_left_alone(page, html, script, came_to):
    out = page("<body>" + html, script=script)
    assert f"Script result: {came_to}\n" in out and "console errors: 0 ·" in out


def test_a_password_field_does_not_take_the_keyboard_of_the_mac(page):
    look = "ObjC.import('Carbon'); let on = 0; const end = Date.now() + SECONDS * 1000; while (Date.now() < end) { on += $.IsSecureEventInputEnabled() ? 1 : 0; delay(0.02) } on"
    ask = lambda seconds: subprocess.Popen([W._OSASCRIPT, "-l", "JavaScript", "-e", look.replace("SECONDS", str(seconds))], stdout=subprocess.PIPE, text=True)
    if ask(0.1).communicate()[0].strip() != "0":
        pytest.skip("another program has it")
    watch = ask(4)
    out = page("<body><input type=password id=pw>", script="pw.focus(); await new Promise(r => setTimeout(r, 1500)); return pw.matches(':focus')")
    assert "Script result: true" in out and int(watch.communicate()[0]) <= 3


def test_what_a_page_has_caught_and_logged_is_no_error(page):
    out = page("<body><p>x</p><script>try { JSON.parse('{') } catch (e) { console.warn(e) } console.info('Error count: 0'); new Audio('a.wav').play().catch(e => console.log(e)); Promise.reject(new TypeError('약속'))</script>", files={"a.wav": "x"})
    assert "console errors: 1 ·" in out and "TypeError: 약속" in out


def test_what_a_page_has_logged_is_no_error_of_the_next_one(page, served):
    html = "<body><a id=a href='/kind/text/html'>들어가기</a><script>for (let i = 0; i < 400; i++) console.log('tick'); try { JSON.parse('{') } catch (e) { console.warn('Error loading:', e) }</script>"
    out = page(html, target=served, script="a.click(); await new Promise(r => setTimeout(r, 500))")
    assert "console errors: 0 ·" in out and "The address has changed" in out


def test_a_picture_that_cannot_be_read_is_not_a_matter_of_the_server(page, served):
    html = "<body><p>x</p><img src=logo.svg>"
    files = {"logo.svg": "<svg width='80' height='80'><rect width='80' height='80'/></svg>"}
    out = page(html, files=files)
    assert "console errors: 1 ·" in out and "logo.svg (the file is there, but it cannot be read as a picture or a sound" in out and "Serve it from a server or" not in out
    assert "logo.svg (the server sent it as content-type image/svg+xml. It cannot be read as a picture or a sound)" in page(html, target=served)


def test_a_worker_that_a_file_may_not_start_is_named(page, served):
    html, files = "<body><p id=p>계산 중</p><script>const w = new Worker('w.js'); w.onmessage = (e) => { p.textContent = e.data }; w.postMessage(2)</script>", {"w.js": "onmessage = (e) => postMessage(e.data * 21)"}
    assert "w.js (the file is there. In a page that is opened as a file" in page(html, files=files)
    out = page(html, target=served, script="await new Promise(r => setTimeout(r, 300)); return p.textContent")
    assert "console errors: 0 ·" in out and "Script result: 42" in out


def test_a_page_that_leads_elsewhere_says_where(page, served):
    html = "<title>처음</title><body><a id=a href='500'>x</a><form id=f action=index.html><input name=q value=1></form>"
    for script, where in (("a.click(); await new Promise(() => {})", "500"), ("f.submit(); return 1", "index.html?q=1"), ("location.hash = 'more'; return document.title", "#more")):
        began = time.monotonic()
        out = page(html, target=served, script=script)
        assert f"The address has changed: {served}{where}. The screen and the DOM are" in out and "Script error" not in out and time.monotonic() - began < 13
    out = page(html, target=served, script="localStorage.a = 1; location.reload(); await new Promise(r => setTimeout(r, 800)); return 1")
    assert "the page was opened anew, so the rest of script and" in out and "The address has changed" not in out
    assert f"The address has changed: {served}500." in page(target=served + "to500")         # as a page that needs a login leads to the login


def test_what_a_page_logs_or_shows_does_not_change_it(page, tmp_path, served):
    out = page(target=served, name="index", html="<body><h1 id=t>x</h1><iframe srcdoc='<script>null.inside</script>'></iframe><script>const me = {}; me.me = me; try { console.error('고리', me) } catch (e) { t.textContent = '깨짐' } t.append(' 😀'.slice(0, 2))</script>")
    boxes = (tmp_path / ".koda" / "renders" / "index.dom.json").read_text(encoding="utf-8")
    assert "Console: 고리 [object Object]" in out and "깨짐" not in boxes and "Console: TypeError: null is not an object (evaluating 'null.inside')" in out and out.startswith("Rendered")


def test_nothing_of_the_user_is_touched(page, served):
    out = page("<body><p>x</p>", target=served, script="await navigator.clipboard.writeText('비밀번호'); const w = window.open('/receipt'); w.document.write('<p>영수증</p>'); w.print(); return [await navigator.clipboard.readText(), document.execCommand('copy'), prompt('이름?', '아무개')]")
    assert "Dialogs that came up: new window: https://example.invalid/more" in page("<body><a id=a target=_blank href='https://example.invalid/more'>더 보기</a>", script="a.click()")
    assert 'Script result: ["비밀번호",true,"아무개"]' in out and "Dialogs that came up: new window: /receipt / 이름?" in out and "console errors: 0 ·" in out


def test_a_script_plays_once_at_a_server(page, served):
    out = page("<body><button id=b>주문</button><script>b.onclick = () => { const o = {}; o.o = o; console.error(o); fetch('/order', { method: 'POST' }) }</script>", target=served, script="b.click(); await new Promise(r => setTimeout(r, 300))")
    assert served.asked.count("POST /order") == 1 and "console errors: 1 ·" in out


@pytest.fixture
def behind(tmp_path):
    """The port of a second server, as a back end is one. /open may be read from anywhere, /closed has forgotten to say so."""
    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, *a): pass

        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            if self.path == "/open":
                self.send_header("Access-Control-Allow-Origin", "*")
            self.end_headers()
            self.wfile.write(b'["milk"]')

    with http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        threading.Thread(target=server.serve_forever, daemon=True).start()
        yield str(server.server_port)
        server.shutdown()


def test_a_page_reaches_the_other_servers_koda_has_started_and_no_others(page, served, behind, ports):
    html = "<body><p id=p>x</p><script>fetch('http://localhost:PORT/WHERE').then(r => r.json()).then(d => { p.textContent = d[0] }).catch(() => {})</script>".replace("PORT", behind)
    look = "await new Promise(r => setTimeout(r, 300)); return p.textContent"
    out = page(html.replace("WHERE", "open"), target=served, script=look)
    assert "outside requests blocked: 1 ·" in out and f"Blocked addresses: http://localhost:{behind}/open. Blocked because you have not started it and it does not run in the working folder either" in out
    ports.add(behind)
    assert "Script result: milk" in page(html.replace("WHERE", "open"), target=served, script=look)
    out = page(html.replace("WHERE", "closed"), target=served)
    assert "console errors: 1 · outside requests blocked: 0 ·" in out and f"http://localhost:{behind}/closed (Origin {served[:-1]} is not allowed by Access-Control-Allow-Origin" in out
    assert "console errors: 0 · outside requests blocked: 0 ·" in page(html.replace("WHERE", "open"))
    out = page(html.replace("WHERE", "open"), script=look)          # nobody was asked about a script in a file
    assert "outside requests blocked: 1 ·" in out and "Serve this page from a server as well" in out


def test_a_page_may_talk_to_its_own_server_through_a_socket(page, served):
    html = "<body><p id=p>x</p><script>const s = new WebSocket('WHERE'); s.onmessage = (e) => { p.textContent = e.data }</script>"
    out = page(html.replace("WHERE", "/chat"), target=served, script="await new Promise(r => setTimeout(r, 300)); return p.textContent")
    assert "console errors: 0 · outside requests blocked: 0 ·" in out and "Script result: hello" in out
    assert f"not loaded: ws{served[4:]}nobody" in page(html.replace("WHERE", "/nobody"), target=served)          # there it is a fault


def test_a_server_in_trouble_is_named_as_such(page, served, monkeypatch):
    out = page(target=served + "500")
    assert "console errors: 1 ·" in out and f"the server answered 500: {served}500" in out
    out = page("<body><p>x</p><script>fetch('nothing.json')</script>", target=served)
    assert f"the server answered 404: {served}nothing.json" in out
    out = page("<body><p>x</p><script>(async () => { await fetch('index.html'); await fetch('index.html', { method: 'PUT' }); await fetch('index.html') })()</script>", target=served, name="put")
    assert "console errors: 1 ·" in out and f"the server answered 501: PUT {served}index.html" in out         # what goes well at the same address does not hide it
    del served.asked[3:]
    assert served.asked == ["/500", "/", "/nothing.json"]         # each once, as from a browser
    out = page(target=served + "to500")
    assert "console errors: 1 ·" in out and f"the server answered 500: {served}500" in out
    for path, why in (("204", "answered 204 without content"), ("dies", "closed the connection"), ("away", "it redirects to another place: https://example.invalid/login"), ("kind/application/x-tar", "sends it as content-type application/x-tar")):
        assert why in page(target=served + path)
    monkeypatch.setattr(R, "GOTO_TIMEOUT_MS", 1000)
    assert "did not answer within 1 seconds" in page(target=served + "slow")


@pytest.mark.parametrize("address, stands_for", [("http://localhost:80/x", "http://localhost"), ("http://127.0.0.1:3000/", "http://127.0.0.1:3000"), ("http://me:pw@127.0.0.1:3000/x?y", "http://127.0.0.1:3000"), ("file:///a/b.html", "")])
def test_an_origin_is_written_as_webkit_writes_it(address, stands_for):
    assert W._origin(address) == stands_for


def test_an_address_with_korean_letters_is_opened(page, served, tmp_path):
    (tmp_path / "할일.html").write_text("<!DOCTYPE html><meta charset=utf-8><h1>할 일</h1>", encoding="utf-8")
    assert "console errors: 0 · outside requests blocked: 0 · DOM elements: 1\n" in page(target=served + "할일.html?q=우유")


def test_a_console_that_is_not_passed_on_leaves_what_the_page_says(tmp_path):
    told = {"said": [["error", W._MASKED], ["script", ""], ["resource", "file:///no/where.png"]], "heard": None, "blocked": ["https://x.invalid/a.js"]}
    errors, blocked = W._faults(told, "file:///w/index.html", tmp_path, [""])
    assert W._faults({"refused": ["404 GET http://a/favicon.ico", "404 GET http://a/x.png"]}, "http://a/", tmp_path, ["http://a"]) == (["the server answered 404: http://a/x.png"], [])
    assert [e.split("(")[0].strip() for e in errors] == ["a script error came up, but its place cannot be known", "not loaded: file:///no/where.png", "the page: what its script imports was not loaded. A blocked address may be the reason"] and blocked == ["https://x.invalid/a.js"]


def test_a_render_that_is_stopped_ends_at_once(page, tmp_path, served, monkeypatch):
    page("<body><p>x</p><script>while (true) {}</script>", target="index.htm")          # writes the file, and that target is not there
    tool = next(t for t in make_screen_tools(Workspace(tmp_path), None) if t.name == "render_page")

    started, popen = [], subprocess.Popen
    monkeypatch.setattr(W.subprocess, "Popen", lambda *a, **kw: started.append(popen(*a, **kw)) or started[-1])

    async def stopped():
        task = asyncio.ensure_future(tool.ainvoke({"target": "index.html"}))
        await asyncio.sleep(2)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        await asyncio.sleep(0.5)

    async def stopped_before_the_server_answers():
        served.slow = 1.5
        task = asyncio.ensure_future(tool.ainvoke({"target": served + "slow", "name": "slow", "script": "await fetch('/pressed')"}))
        async with asyncio.timeout(30):
            while not served.asked:
                await asyncio.sleep(0.05)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        await asyncio.sleep(2)

    asyncio.run(stopped_before_the_server_answers())
    assert served.asked == ["/slow"] and not (tmp_path / ".koda" / "renders" / "slow.png").exists()
    began = time.monotonic()
    asyncio.run(stopped())
    assert time.monotonic() - began < 13 and not [p for p in started if p.poll() is None]


def test_a_page_of_a_local_server(page, tmp_path, served):
    out = page('<body><script type="module">import {x} from "./m.js"; const d = await (await fetch("d.json")).json(); document.body.innerHTML = `<h1>${x} ${d.a}</h1>`</script>',
               target=served, name="served", files={"m.js": "export const x = '모듈'", "d.json": '{"a": "데이터"}'})
    assert "console errors: 0 ·" in out and "모듈 데이터" in (tmp_path / ".koda" / "renders" / "served.dom.json").read_text(encoding="utf-8")
    with socket.socket() as free:
        free.bind(("127.0.0.1", 0))
        nobody = f"http://127.0.0.1:{free.getsockname()[1]}/"
    assert page(target=nobody).startswith("The page cannot be opened") and "See whether it is up)" in page(target=nobody)


def test_a_browser_that_is_not_there_is_looked_for_once(tmp_path, monkeypatch):
    tried, where = [], tmp_path / "ms playwright" / "chrome"

    class NotThere:
        chromium = property(lambda self: self)

        def launch(self, **kw):
            tried.append(1)
            raise RuntimeError(f"BrowserType.launch: Executable doesn't exist at {where}\n╔══ Please run: playwright install ══╗")

    @contextlib.contextmanager
    def start():
        yield NotThere()
    monkeypatch.setitem(sys.modules, "playwright.sync_api", SimpleNamespace(sync_playwright=start))
    monkeypatch.setattr(R, "_absent", Path())
    for made, tries in ((False, 1), (False, 1), (True, 2)):
        if made:            # it was installed meanwhile
            where.parent.mkdir()
            where.touch()
        with pytest.raises(R._NoBrowser):
            R._with_chromium(None, None, (800, 600), False)
        assert len(tried) == tries


def test_chromium_comes_first_and_without_either_the_agent_is_told(tmp_path, monkeypatch):
    (tmp_path / "index.html").write_text("<h1>x</h1>")
    asked = []
    monkeypatch.setattr(R, "_with_webkit", lambda *a: asked.append("webkit"))
    monkeypatch.setattr(R, "_with_chromium", lambda *a: (_ for _ in ()).throw(R.RenderError("The page cannot be opened")))
    with pytest.raises(R.RenderError, match="cannot be opened"):        # a fault of the page is none of the browser
        R.render(Workspace(tmp_path), "index.html")
    monkeypatch.setattr(R, "_with_chromium", lambda *a: (_ for _ in ()).throw(R._NoBrowser(R.PLAYWRIGHT_MISSING)))
    monkeypatch.setattr(W, "available", lambda: False)
    with pytest.raises(R.RenderError, match="Do not install one"):
        R.render(Workspace(tmp_path), "index.html")
    assert asked == []
