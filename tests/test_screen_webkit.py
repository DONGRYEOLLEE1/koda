"""Pages rendered with the WebKit of macOS: real renders, without a browser and without a window."""
from __future__ import annotations

import functools
import http.server
import sys
import threading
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
    assert "외부 차단 1건" in out and "콘솔 에러 2건" in out and "missing.png" in out and '직접 {"a":1}' in out and "example.invalid" not in out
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


def test_a_page_of_a_local_server(page, tmp_path):
    handler = functools.partial(http.server.SimpleHTTPRequestHandler, directory=str(tmp_path))
    handler.func.log_message = lambda *a: None
    with http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler) as server:
        threading.Thread(target=server.serve_forever, daemon=True).start()
        url = f"http://127.0.0.1:{server.server_port}/"
        out = page('<body><script type="module">import {x} from "./m.js"; const d = await (await fetch("d.json")).json(); document.body.innerHTML = `<h1>${x} ${d.a}</h1>`</script>',
                   target=url, name="served", files={"m.js": "export const x = '모듈'", "d.json": '{"a": "데이터"}'})
        assert "콘솔 에러 0건" in out and "모듈 데이터" in (tmp_path / ".koda" / "renders" / "served.dom.json").read_text(encoding="utf-8")
        server.shutdown()
    assert page(target=url).startswith("오류: 페이지를 열 수 없다")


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
