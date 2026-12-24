"""Pages rendered with the WebKit of macOS: real renders, without a browser and without a window."""
from __future__ import annotations

import asyncio
import functools
import http.server
import json
import subprocess
import sys
import threading
import time
from datetime import datetime, timedelta, timezone

import pytest

from koda.screen import render as R
from koda.screen import webkit as W
from koda.tools.screen import make_screen_tools
from koda.workspace import Workspace

pytestmark = pytest.mark.skipif(sys.platform != "darwin", reason="WebKit comes with macOS")


@pytest.fixture
def page(tmp_path, monkeypatch):
    """page(html, **files) -> what render_page says of it, without Playwright's chromium."""
    def none(*args):
        raise R._NoBrowser(R.PLAYWRIGHT_MISSING)

    monkeypatch.setattr(R, "_with_chromium", none)
    tool = next(t for t in make_screen_tools(Workspace(tmp_path), None, "http://x/props") if t.name == "render_page")

    def go(html="", target="index.html", files=None, **args):
        (tmp_path / "index.html").write_text("<!DOCTYPE html><meta charset=utf-8>" + html, encoding="utf-8")
        for name, text in (files or {}).items():
            (tmp_path / name).write_text(text, encoding="utf-8")
        out = tool.invoke({"target": target, **args})
        if "WebKit 으로도" in out:
            pytest.skip(out)        # no screen to render for, as over ssh
        return out
    return go


def test_a_fault_that_only_shows_when_the_page_runs_is_named_with_its_line(page):
    out = page("<body><h1>메모</h1><p>목록</p>\n<script>\nconst rgb = null;\ndocument.body.append(rgb.join(','));\n</script>")
    assert "콘솔 에러 1건 · 외부 차단 0건 · DOM 요소 2개" in out and "콘솔: TypeError" in out and "rgb.join" in out and "(index.html:4)" in out


def test_what_a_file_may_not_do_in_a_browser_it_may_not_do_here(page):
    out = page('<body><h1>앱</h1><script type="module">import {x} from "./m.js"; document.title = x</script>', files={"m.js": "export const x = 1"})
    assert "콘솔 에러 1건" in out and "서버로 띄우거나" in out


def test_nothing_from_outside_is_loaded_and_that_is_no_fault(page):
    out = page('<link rel="stylesheet" href="https://example.invalid/a.css"><body><h1>차트</h1><img src="missing.png"><canvas width="50" height="50"></canvas><script>console.error("직접", {a: 1})</script>')
    assert "외부 차단 1건" in out and "콘솔 에러 2건" in out and "missing.png" in out and '직접 {"a":1}' in out and "차단한 주소: https://example.invalid/a.css" in out
    assert "DOM 요소 2개" in out          # a picture that is not there takes no room, a canvas does


def test_a_page_looks_the_same_every_time_and_can_be_taken_whole(page, tmp_path):
    html = "<body style='margin:0'><h1>긴 화면</h1><p id=t></p><div style='height:1500px'></div><b>끝</b><script>t.textContent = new Date().toISOString() + Math.random()</script>"
    assert page(html, name="a").startswith("렌더 완료 · .koda/renders/a.png · 1280x800 · 콘솔 에러 0건")
    page(html, name="b")
    renders = tmp_path / ".koda" / "renders"
    assert (renders / "a.png").read_bytes() == (renders / "b.png").read_bytes() and f"{datetime.fromtimestamp(R.noon_ms() / 1000, timezone.utc):%Y-%m-%dT%H:%M}:00.000Z" in (renders / "a.dom.json").read_text(encoding="utf-8")
    size = page(html, name="whole", viewport="600x400", full_page=True).split(" · ")[2]
    assert size.startswith("600x1") and int(size.split("x")[1]) > 1500
    assert "4000" in page("<body style='margin:0'><div style='height:9000px'>x</div>", full_page=True).split("\n")[0] and "높이 상한 적용" in page("<body><div style='height:9000px'>x</div>", full_page=True)


def test_the_clock_runs_where_a_script_plays_with_the_page(page):
    html = "<body><p id=left>3</p><script>const end = Date.now() + 300; const t = setInterval(() => { if (Date.now() >= end) { left.textContent = '끝'; clearInterval(t) } }, 20)</script>"
    out = page(html, script="const at = Date.now(); await new Promise(r => setTimeout(r, 500)); return [left.textContent, Date.now() - at >= 490, new Date().toISOString().slice(0, 13)]")
    assert '["끝",true,"' in out and any(f"{datetime.now(timezone.utc) - timedelta(minutes=m):%Y-%m-%dT%H}" in out for m in (0, 2))


def test_what_moves_is_seen_in_its_place(page, tmp_path):
    out = page("""<style>@keyframes in { from { opacity: 0 } to { opacity: 1 } } .card { animation: in 2s ease 1s both }</style>
        <body><p class=card>나타나는 카드</p><h1 id=n></h1><script>let i = 0; (function f() { n.textContent = document.hidden + ' ' + (++i > 3); requestAnimationFrame(f) })()</script>""")
    boxes = (tmp_path / ".koda" / "renders" / "index.dom.json").read_text(encoding="utf-8")
    assert "DOM 요소 2개" in out and "나타나는 카드" in boxes and "false true" in boxes


APP = """<body><input id=t><button id=add>추가</button><button id=clear>비우기</button><ul id=list></ul><script>
const items = JSON.parse(localStorage.getItem('items') || '[]');
const draw = () => { list.innerHTML = items.map(x => `<li>${x}</li>`).join(''); localStorage.setItem('items', JSON.stringify(items)); };
add.onclick = () => { if (!t.value) return alert('비어 있어요'); setTimeout(() => { items.push(t.value); t.value = ''; draw(); }, 50); };
clear.onclick = () => { if (confirm('모두 지울까요?')) { items.length = 0; draw(); } };
draw();
</script>"""


def test_the_agent_can_use_the_page(page, tmp_path):
    out = page(APP, script="add.click(); t.value = '우유'; add.click(); await new Promise(r => setTimeout(r, 200)); return [list.innerText, localStorage.length]").split("\n")
    assert out[0].startswith("렌더 완료") and out[1] == '스크립트 결과: ["우유",1]' and out[2] == "뜬 대화 상자: 비어 있어요"
    assert "우유" in (tmp_path / ".koda" / "renders" / "index.dom.json").read_text(encoding="utf-8")        # the picture is of afterwards
    again = page(APP, script="const before = list.innerText; t.value = '빵'; add.click(); await new Promise(r => setTimeout(r, 200)); clear.click(); return `${before}|${list.innerText}|`")
    assert "스크립트 결과: ||" in again and "모두 지울까요?" in again         # it begins with nothing each time, and yes is what a dialog hears


def test_a_script_that_fails_or_never_ends_says_so(page, monkeypatch):
    assert "스크립트 오류: TypeError" in page(APP, script="document.querySelector('#nope').click()").split("\n")[1]
    assert "스크립트 오류: SyntaxError" in page(APP, script="return (").split("\n")[1]
    monkeypatch.setattr(R, "PLAY_MS", 1000)
    assert "안에 끝나지 않았다" in page(APP, script="await new Promise(() => {})").split("\n")[1]
    assert "돌려준 값 없음" in page(APP, script="add.focus()")


@pytest.fixture
def served(tmp_path):
    """The address of a server that hands out the workspace. served.asked: what it was asked for. /500 breaks down, /slow never answers."""
    class Handler(http.server.SimpleHTTPRequestHandler):
        def log_message(self, *a): pass

        def do_GET(self):
            served.asked.append(self.path)
            if self.path == "/slow":
                threading.Event().wait(8)
            elif self.path == "/500":
                self.send_response(500)
                self.end_headers()
                self.wfile.write(b"<h1>Internal Server Error</h1>")
            else:
                super().do_GET()

        def do_POST(self):
            served.asked.append("POST " + self.path)
            self.send_response(204)
            self.end_headers()

    class served(str):
        asked: list = []

    with http.server.ThreadingHTTPServer(("127.0.0.1", 0), functools.partial(Handler, directory=str(tmp_path))) as server:
        server.daemon_threads = True
        threading.Thread(target=server.serve_forever, daemon=True).start()
        yield served(f"http://127.0.0.1:{server.server_port}/")
        server.shutdown()


def test_timers_and_frames_run_at_full_speed(page):
    out = page("<body><p>x</p><script>let ticks = 0, frames = 0; setInterval(() => ticks++, 50); (function f() { frames++; requestAnimationFrame(f) })()</script>",
               script="ticks = frames = 0; for (let i = 0; i < 25; i++) await new Promise(r => setTimeout(r, 100)); return [ticks > 30, frames > 60]")       # WebKit gives one a second to a page nobody sees
    assert "스크립트 결과: [true,true]" in out


@pytest.mark.parametrize("html, script, whose", [
    ("<body><p>x</p><script>let x = 1; while (x) {}</script>", "", "페이지의 스크립트"),
    ("<body><button id=b>눌러</button><script>b.onclick = () => { while (true) {} }</script>", "b.click()", "script 나 그것이 부른 코드"),
    ("<body><button id=b>눌러</button><script>b.onclick = () => setTimeout(() => { while (true) {} }, 50)</script>", "b.click(); await new Promise(r => setTimeout(r, 300))", "script 나 그것이 부른 코드"),
])
def test_a_page_that_hangs_is_not_a_missing_browser(page, monkeypatch, html, script, whose):
    monkeypatch.setattr(R, "GOTO_TIMEOUT_MS", 1500)
    out = page(html, script=script)
    assert out.startswith("오류: 페이지가 멈춰") and whose in out and "브라우저가 없다" not in out


@pytest.mark.parametrize("html, what", [
    ("<style>@import url('https://example.invalid/font.css');</style><body><p>x</p>", "https://example.invalid/font.css"),
    ('<script type="importmap">{"imports": {"three": "https://example.invalid/three.js"}}</script><body><p>x</p><script type="module">import * as T from "three"</script>', "https://example.invalid/three.js"),
    ("<body><p>x</p><script>fetch('https://example.invalid/w').catch(() => {})</script>", "https://example.invalid/w"),
    ("<body><p>x</p><script>const r = new XMLHttpRequest(); r.open('GET', 'https://example.invalid/r'); r.send()</script>", "https://example.invalid/r"),
    ("<body><p>x</p><script>new WebSocket('ws://127.0.0.1:9/chat')</script>", "ws://127.0.0.1:9/chat"),
])
def test_whatever_koda_blocks_is_named_as_blocked(page, html, what):
    out = page(html)
    assert "외부 차단 1건" in out.split("\n")[0] and f"차단한 주소: {what}" in out and "서버로 띄우거나" not in out


def test_a_fault_only_a_page_opened_as_a_file_has_is_a_fault(page):
    out = page("<body><ul id=menu></ul><script>let menu; fetch('menu.json').then(r => r.json()).then(m => { menu = m }).catch(() => {}); setTimeout(() => { menu.items.map(String) }, 100)</script>", files={"menu.json": '{"items": []}'})
    assert "콘솔 에러 0건" not in out and "스크립트 오류가 났는데 자리를 알 수 없다(파일로" in out and "menu.json (파일은 있다." in out


def test_what_is_there_but_may_not_be_loaded_says_why(page):
    out = page('<body><img src=""><p>x</p><script type="module" src="./main.js"></script>', files={"main.js": "export {}"})
    assert "콘솔 에러 1건" in out and "main.js (파일은 있다. 파일로 연 페이지에서는" in out         # and an image without an address is no fault


def test_a_whole_page_is_laid_out_for_the_viewport_it_is_asked_for(page, tmp_path):
    html = "<style>body { margin: 0 } section { height: 100vh }</style><body><section><b>하나</b></section><section><b>둘</b></section><footer>끝</footer>"
    out = page(html, viewport="800x600", full_page=True, script="return innerWidth")
    boxes = json.loads((tmp_path / ".koda" / "renders" / "index.dom.json").read_text(encoding="utf-8"))["boxes"]
    top = {b["text"]: b["bbox_px"][1] for b in boxes}
    assert "스크립트 결과: 800" in out and 600 <= top["둘"] < 610 and 1200 <= top["끝"] < 1210        # no scroll bar takes its width


def test_a_page_that_may_read_files_has_no_way_out(page):
    said = page("<body><p>x</p><script>const see = () => [typeof RTCPeerConnection, typeof WebTransport]; if (location.protocol === 'file:') fetch('index.html').then(() => { throw new Error('가능: ' + see()) }, () => {}); setTimeout(() => null.x, 50)</script>")       # the fault without a place brings the second look
    assert "가능: undefined,undefined" in said


def test_koda_s_own_folder_is_closed_to_a_page(page, tmp_path):
    for folder in ("sessions", "renders"):
        (tmp_path / ".koda" / folder).mkdir(parents=True, exist_ok=True)
        (tmp_path / ".koda" / folder / "a.js").write_text(f"document.title += '{folder}'")
    out = page("<body><p>x</p><script src='.koda/sessions/a.js'></script><script src='.koda/renders/a.js'></script>", script="return document.title")
    assert "스크립트 결과: renders" in out


def test_events_come_as_in_front_of_a_person(page):
    out = page("""<style>.gone { opacity: 0; transition: opacity .1s } @keyframes in { from { opacity: 0 } } .new { animation: in .1s }</style><body><input id=a><p id=b>x</p><p id=c>y</p><script>
        window.seen = []; a.onfocus = () => seen.push('focus'); a.addEventListener('blur', () => seen.push('blur')); b.ontransitionend = () => seen.push('faded'); c.onanimationend = () => seen.push('came')</script>""",
        script="a.focus(); a.blur(); b.className = 'gone'; c.className = 'new'; await new Promise(r => setTimeout(r, 700)); return seen.sort()")
    assert '스크립트 결과: ["blur","came","faded","focus"]' in out


def test_what_a_page_logs_or_shows_does_not_change_it(page, tmp_path, served):
    out = page(target=served, name="index", html="<body><h1 id=t>x</h1><iframe srcdoc='<script>null.inside</script>'></iframe><script>const me = {}; me.me = me; try { console.error('고리', me) } catch (e) { t.textContent = '깨짐' } t.append(' 😀'.slice(0, 2))</script>")
    boxes = (tmp_path / ".koda" / "renders" / "index.dom.json").read_text(encoding="utf-8")
    assert "콘솔: 고리 [object Object]" in out and "깨짐" not in boxes and "스크립트 오류가 났는데 자리를 알 수 없다(iframe" in out and out.startswith("렌더 완료")


def test_nothing_of_the_user_is_touched(page, served):
    out = page("<body><p>x</p>", target=served, script="await navigator.clipboard.writeText('비밀번호'); const w = window.open('/receipt'); w.document.write('<p>영수증</p>'); w.print(); return [await navigator.clipboard.readText(), document.execCommand('copy'), prompt('이름?', '아무개')]")
    assert '스크립트 결과: ["비밀번호",true,"아무개"]' in out and "뜬 대화 상자: 새 창: /receipt / 이름?" in out and "콘솔 에러 0건" in out


def test_a_script_plays_once_at_a_server(page, served):
    out = page("<body><button id=b>주문</button><script>b.onclick = () => { const o = {}; o.o = o; console.error(o); fetch('/order', { method: 'POST' }) }</script>", target=served, script="b.click(); await new Promise(r => setTimeout(r, 300))")
    assert served.asked.count("POST /order") == 1 and "콘솔 에러 1건" in out


def test_a_server_in_trouble_is_named_as_such(page, served, monkeypatch):
    out = page(target=served + "500")
    assert "콘솔 에러 1건" in out and f"서버가 500 로 답했다: {served}500" in out
    out = page("<body><p>x</p><script>fetch('nothing.json')</script>", target=served)
    assert f"서버가 404 로 답했다: {served}nothing.json" in out
    monkeypatch.setattr(R, "GOTO_TIMEOUT_MS", 1000)
    assert "답하지 않았다" in page(target=served + "slow")


def test_a_render_that_is_stopped_ends_at_once(page, tmp_path):
    page("<body><p>x</p><script>while (true) {}</script>", target="index.htm")          # writes the file, and that target is not there
    tool = next(t for t in make_screen_tools(Workspace(tmp_path), None, "http://x/props") if t.name == "render_page")

    async def stopped():
        task = asyncio.ensure_future(tool.ainvoke({"target": "index.html"}))
        await asyncio.sleep(2)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        await asyncio.sleep(0.5)

    began = time.monotonic()
    asyncio.run(stopped())
    left = [line for line in subprocess.run(["ps", "-axo", "command"], capture_output=True, text=True).stdout.splitlines() if line.startswith(W._OSASCRIPT) and "koda-page" in line]
    assert time.monotonic() - began < 5 and left == []


def test_a_page_of_a_local_server(page, tmp_path, served):
    out = page('<body><script type="module">import {x} from "./m.js"; const d = await (await fetch("d.json")).json(); document.body.innerHTML = `<h1>${x} ${d.a}</h1>`</script>',
               target=served, name="served", files={"m.js": "export const x = '모듈'", "d.json": '{"a": "데이터"}'})
    assert "콘솔 에러 0건" in out and "모듈 데이터" in (tmp_path / ".koda" / "renders" / "served.dom.json").read_text(encoding="utf-8")
    assert page(target="http://127.0.0.1:9/").startswith("오류: 페이지를 열 수 없다") and "떠 있는지 보라" in page(target="http://127.0.0.1:9/")


def test_chromium_comes_first_and_without_either_the_agent_is_told(tmp_path, monkeypatch):
    (tmp_path / "index.html").write_text("<h1>x</h1>")
    asked = []
    monkeypatch.setattr(R, "_with_webkit", lambda *a: asked.append("webkit"))
    monkeypatch.setattr(R, "_with_chromium", lambda *a: (_ for _ in ()).throw(R.RenderError("페이지를 열 수 없다")))
    with pytest.raises(R.RenderError, match="열 수 없다"):        # a fault of the page is none of the browser
        R.render(Workspace(tmp_path), "index.html")
    monkeypatch.setattr(R, "_with_chromium", lambda *a: (_ for _ in ()).throw(R._NoBrowser(R.PLAYWRIGHT_MISSING)))
    monkeypatch.setattr(W, "available", lambda: False)
    with pytest.raises(R.RenderError, match="설치하지 말고"):
        R.render(Workspace(tmp_path), "index.html")
    assert asked == []
