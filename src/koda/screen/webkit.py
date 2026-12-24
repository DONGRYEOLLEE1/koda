"""Renders a page with the WebKit that every Mac has, for a koda without Playwright's chromium.

A page is what people ask for first, and a script that breaks as it runs shows in no syntax check. The script below runs in osascript: no browser of the user, nothing to install. For a page that nobody sees WebKit spares itself timers, frames, the focus and sound, so the page stands in a window that says it is in front of a person. That window is never shown and lies far off every screen, for whatever WebKit might open beside it.
"""
from __future__ import annotations

import json
import re
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import quote, unquote, urlparse

from .dom import whole

_OSASCRIPT = "/usr/bin/osascript"
_TIMEOUT_S = 45
_MASKED = "Script error"        # what a page opened as a file is told of the faults of its scripts
_PROMISE = "처리하지 않은 Promise 오류: "
_AS_FILE = "파일로 연 페이지에서는 import 와 fetch 가 막힌다. 서버로 띄우거나 한 파일에 담아라"

_JXA = r"""ObjC.import('WebKit'); ObjC.import('Cocoa');
function run(argv) {
  const job = JSON.parse($.NSString.stringWithContentsOfFileEncodingError(argv[0], $.NSUTF8StringEncoding, $()).js);
  $.NSApplication.sharedApplication.setActivationPolicy($.NSApplicationActivationPolicyProhibited);
  $.NSUserDefaults.standardUserDefaults.registerDefaults($({AppleShowScrollBars: 'WhenScrolling'}));     // for this process alone: a bar would take its width from the page
  const loop = $.NSRunLoop.currentRunLoop;
  const wait = (seconds, done) => {
    const end = Date.now() + seconds * 1000;
    while (Date.now() < end && !(done && done())) loop.runModeBeforeDate($.NSDefaultRunLoopMode, $.NSDate.dateWithTimeIntervalSinceNow(0.02));
  };
  const conf = $.WKWebViewConfiguration.alloc.init;
  let hears = true;
  try {         // WebKit passes on its console only when the store is one on disk
    conf._setShouldSendConsoleLogsToUIProcessForTesting(true);
    conf.websiteDataStore = $.WKWebsiteDataStore.alloc._initWithConfiguration($._WKWebsiteDataStoreConfiguration.alloc.initWithDirectory($.NSURL.fileURLWithPathIsDirectory(job.store, true)));
  } catch (e) { hears = false; conf.websiteDataStore = $.WKWebsiteDataStore.nonPersistentDataStore; }
  if (job.lenient) conf.preferences.setValueForKey(true, 'allowFileAccessFromFileURLs');
  conf.mediaTypesRequiringUserActionForPlayback = job.script ? 0 : 1;         // sound that begins by itself is refused, as in a browser
  let closed = 0;         // the two ways out that the rules do not cover
  try {
    const features = $.WKPreferences._features;
    for (let i = 0; i < features.count; i++) {
      const one = features.objectAtIndex(i);
      if (['WebTransportEnabled', 'PeerConnectionEnabled'].includes(ObjC.unwrap(one.key))) { conf.preferences._setEnabledForFeature(false, one); closed++; }
    }
  } catch (e) {}
  if (job.lenient && closed < 2) return JSON.stringify({failed: 'a page that may read files must not reach the network'});
  let ready = false, rules = null;
  $.WKContentRuleListStore.storeWithURL($.NSURL.fileURLWithPath(job.folder)).compileContentRuleListForIdentifierEncodedContentRuleListCompletionHandler('koda', job.rules, (list, error) => { rules = list; ready = true; });
  wait(10, () => ready);
  if (!rules || rules.isNil()) return JSON.stringify({failed: 'no rules'});
  conf.userContentController.addContentRuleList(rules);
  for (const source of [job.hook, job.init])
    conf.userContentController.addUserScript($.WKUserScript.alloc.initWithSourceInjectionTimeForMainFrameOnly(source, $.WKUserScriptInjectionTimeAtDocumentStart, false));
  const web = $.WKWebView.alloc.initWithFrameConfiguration($.NSMakeRect(0, 0, job.width, job.height), conf);
  web._setPageMuted(1);

  const says = (type, value) => ({ types: [type, []], implementation: () => value });
  ObjC.registerSubclass({ name: 'KodaWindow', superclass: 'NSWindow', methods: { isVisible: says('bool', true), isKeyWindow: says('bool', true), isMainWindow: says('bool', true), canBecomeKeyWindow: says('bool', true), occlusionState: says('unsigned long long', 2), backingScaleFactor: says('double', 1),
    'addChildWindow:ordered:': { types: ['void', ['id', 'long long']], implementation: () => {} } } });         // hints and suggestions at a field
  const window = $.KodaWindow.alloc.initWithContentRectStyleMaskBackingDefer($.NSMakeRect(-20000, -20000, job.width, job.height), 0, 2, true);
  window.setReleasedWhenClosed(false);
  window.contentView.addSubview(web);
  window.makeFirstResponder(web);

  const told = { blocked: [], answers: {}, refused: [], broken: {}, heard: hears ? [] : null };
  const keep = (list, what) => { if (list.length < 300 && !list.includes(what)) list.push(what); };
  const address = (url) => ObjC.unwrap(url.absoluteString);
  const listener = (name, methods) => {
    for (const [heard, does] of Object.entries(methods)) methods[heard] = { types: ['void', heard.match(/:/g).map(() => 'id')], implementation: does };
    ObjC.registerSubclass({ name, methods });
    return $[name].alloc.init;
  };
  const moves = listener('KodaMoves', {
    '_webView:contentRuleListWithIdentifier:performedAction:forURL:': (w, name, action, url) => { if (action.blockedLoad) keep(told.blocked, address(url)); },
    'webView:didFailProvisionalNavigation:withError:': (w, which, error) => { told.stopped = Number(error.code); },
  });
  const loads = listener('KodaLoads', {
    'webView:resourceLoad:didReceiveResponse:': (w, load, answer) => {
      const from = address(answer.URL), status = answer.respondsToSelector('statusCode') ? Number(answer.statusCode) : 0;
      if (/^(http|file)/.test(from)) told.answers[from] = [status, ObjC.unwrap(answer.MIMEType) || ''];
      if (status >= 400) keep(told.refused, `${status} ${ObjC.unwrap(load.originalHTTPMethod) || 'GET'} ${from}`);          // a GET that goes well must not hide a POST to the same address that did not
    },
    'webView:resourceLoad:didCompleteWithError:response:': (w, load, error, answer) => { if (error && !error.isNil() && Number(error.code) !== -999) told.broken[address(load.originalURL)] = ObjC.unwrap(error.localizedDescription); },
  });
  const console = listener('KodaConsole', { '_webView:didReceiveConsoleLogForTesting:': (w, line) => { if (hears) keep(told.heard, ObjC.unwrap(line).slice(0, 500)); } });
  web.setNavigationDelegate(moves); web.setUIDelegate(console); web._setResourceLoadDelegate(loads);

  const ask = (code) => {         // undefined: the page has not answered, so it hangs
    let got;
    web.evaluateJavaScriptCompletionHandler('JSON.stringify(' + code + ')', (value, error) => { got = value && !value.isNil() ? ObjC.unwrap(value) : null; });
    wait(job.patience, () => got !== undefined);
    return got ? JSON.parse(got) : got;
  };
  const url = $.NSURL.URLWithString(job.url);
  if (!job.file) web.loadRequest($.NSURLRequest.requestWithURL(url));
  else web.loadFileURLAllowingReadAccessToURL(url, $.NSURL.fileURLWithPathIsDirectory(job.root, true));
  wait(job.patience, () => !web.isLoading);
  wait(job.settle);
  told.at = ask('location.href');
  if (told.at === undefined) return JSON.stringify({hung: 'page'});
  if (!told.at || told.at === 'about:blank') return JSON.stringify({...told, at: ''});
  wait(2.5, () => !ask('window.__koda_moving && window.__koda_moving()'));
  let height = job.height, played = null;
  if (job.full) {
    const all = ask(job.measure) || height;
    height = Math.max(1, Math.min(all, job.tallest)); told.capped = all > job.tallest;
    if (web.respondsToSelector('_setViewportSizeForCSSViewportUnits:')) web._setViewportSizeForCSSViewportUnits($.NSMakeSize(job.width, job.height));       // or 100vh grows with the view
    window.setContentSize($.NSMakeSize(job.width, height));
    web.setFrame($.NSMakeRect(0, 0, job.width, height));
    wait(job.settle);
  }
  if (job.script) {
    try { new Function('return ' + job.script); } catch (e) { played = {error: 'SyntaxError: ' + e.message}; }
    if (!played) {
      let gone = false;       // with the page the script is gone, and what it would have returned
      if (ask('(window.__koda_here = 1, ' + job.script + ', 1)') === undefined) return JSON.stringify({hung: 'script'});
      wait(job.patience, () => (played = ask('window.__koda_played || null')) !== null || (gone = !web.isLoading && ask('window.__koda_here || null') === null));
      if (played === undefined) return JSON.stringify({hung: 'script'});
      if (gone) played = {value: null};
    }
    wait(job.settle);
    wait(job.patience, () => !web.isLoading);
    const now = ask('location.href');
    if (played && now && now !== told.at) { played.at = now; wait(job.settle); }
  }
  ask(job.still);
  Object.assign(told, { played, boxes: ask('(' + job.boxes + ')()'), said: ask('window.__koda_said') });
  const shoot = (how, seconds) => {
    let shot;
    web.takeSnapshotWithConfigurationCompletionHandler(how, (image, error) => { shot = image && !image.isNil() ? image : null; });
    wait(seconds, () => shot !== undefined);
    return shot;
  };
  const once = $.WKSnapshotConfiguration.alloc.init;
  once.afterScreenUpdates = false;          // a display that sleeps gives no updates to wait for
  const shot = shoot($(), 5) || shoot(once, job.patience);
  if (!shot) return JSON.stringify({failed: 'no picture'});
  const rep = $.NSBitmapImageRep.alloc.initWithBitmapDataPlanesPixelsWidePixelsHighBitsPerSampleSamplesPerPixelHasAlphaIsPlanarColorSpaceNameBytesPerRowBitsPerPixel(
    null, job.width, height, 8, 4, true, false, $.NSDeviceRGBColorSpace, 0, 0);
  $.NSGraphicsContext.saveGraphicsState;
  $.NSGraphicsContext.setCurrentContext($.NSGraphicsContext.graphicsContextWithBitmapImageRep(rep));
  shot.drawInRect($.NSMakeRect(0, 0, job.width, height));
  $.NSGraphicsContext.restoreGraphicsState;
  rep.representationUsingTypeProperties($.NSBitmapImageFileTypePNG, $()).writeToFileAtomically(job.png, true);
  return JSON.stringify(told);
}
"""

# What a page says of its own faults, and what it has asked for in vain. koda finds out why.
_HOOK = r"""(() => {
  let said = [];
  try { if (top !== window && top.__koda_said) said = top.__koda_said; } catch (e) {}
  window.__koda_said = said;
  const say = (kind, text) => { if (said.length < 200) said.push([kind, String(text)]); };
  const missed = (what) => { try { say('resource', new URL(what && what.url || what, document.baseURI).href); } catch (e) {} };
  addEventListener('error', (e) => {
    const t = e.target;
    if (!t || t === window) return say('error', (e.error && e.error.name && !String(e.message).includes(e.error.name) ? e.error.name + ': ' : '') + e.message + (e.lineno ? ' (' + String(e.filename || '').split('/').pop() + ':' + e.lineno + ')' : ''));
    if (t.getAttribute && (t.getAttribute('src') === '' || t.getAttribute('href') === '')) return;
    const from = t.currentSrc || t.src || (t.href && t.href.baseVal !== undefined ? t.href.baseVal : t.href) || (t.srcset || '').trim().split(/\s/)[0];
    if (/^(script|style|link)$/i.test(t.tagName)) say(/^script$/i.test(t.tagName) ? 'script' : 'style', from || '');       // itself, or what it imports
    else if (from) missed(from);
  }, true);
  addEventListener('unhandledrejection', ({ reason: r }) => say('error', 'PROMISE' + (r && r.message ? (r.name && r.name !== 'Error' ? r.name + ': ' : '') + r.message : r)));
  const get = window.fetch, open = XMLHttpRequest.prototype.open, asked = new WeakMap();
  window.fetch = (what, how) => get(what, how).catch((e) => { if (e.name !== 'AbortError') missed(what); throw e; });
  XMLHttpRequest.prototype.open = function (how, what, ...more) {
    if (!asked.has(this)) this.addEventListener('error', () => missed(asked.get(this)));
    asked.set(this, what);
    return open.call(this, how, what, ...more);
  };
  const Socket = window.WebSocket;
  window.WebSocket = class WebSocket extends Socket { constructor(...a) { super(...a); this.addEventListener('error', () => say('socket', this.url)); } };
  const old = console.error;
  const plain = (x) => { try { return x instanceof Error ? x.name + ': ' + x.message : typeof x === 'object' ? JSON.stringify(x) : String(x); } catch (e) { return Object.prototype.toString.call(x); } };
  console.error = function (...a) { say('error', a.map(plain).join(' ')); return old.apply(this, a); };
})();""".replace("PROMISE", _PROMISE)

# What the page must not have of the person at this Mac: the clipboard, and the pickers and menus WebKit would open.
_GUARD = r"""(() => {
  let copied = '';
  if (navigator.clipboard)
    for (const [name, value] of Object.entries({ writeText: async (t) => { copied = String(t); }, readText: async () => copied, write: async () => {}, read: async () => [] }))
      Object.defineProperty(navigator.clipboard, name, { value, writable: true, configurable: true });
  const command = Document.prototype.execCommand;
  Document.prototype.execCommand = function (what, ...more) { return /^(copy|cut|paste)$/i.test(what) || command.call(this, what, ...more); };
  for (const [kind, names] of [[HTMLInputElement, ['showPicker']], [HTMLSelectElement, ['showPicker']], [HTMLVideoElement, ['webkitEnterFullscreen', 'webkitEnterFullScreen', 'webkitSetPresentationMode', 'requestPictureInPicture']]])
    for (const name of names) if (name in kind.prototype) kind.prototype[name] = async () => {};
  const at = (e, kind) => e.composedPath()[0] instanceof kind;
  addEventListener('click', (e) => { if (at(e, HTMLInputElement) && /^(color|file|date|datetime-local|month|time|week)$/.test(e.composedPath()[0].type)) e.preventDefault(); }, true);
  addEventListener('mousedown', (e) => { if (at(e, HTMLSelectElement)) e.preventDefault(); }, true);
  const frame = window.requestAnimationFrame, drop = window.cancelAnimationFrame, late = new Map();
  window.requestAnimationFrame = (f) => {
    const go = (t) => { if (!late.has(id)) return; clearTimeout(late.get(id)); late.delete(id); drop(id); f(t); };
    const id = frame(go);
    late.set(id, setTimeout(() => go(performance.now()), 200));         // a display that sleeps gives no frames
    return id;
  };
  window.cancelAnimationFrame = (id) => { clearTimeout(late.get(id)); late.delete(id); drop(id); };
})();"""
# As Playwright does for a picture: what comes to an end is at its end, what goes on for ever is at its beginning.
_STILL = """(() => { for (const a of document.getAnimations()) try { a.effect.getComputedTiming().iterations === Infinity ? a.cancel() : a.finish(); } catch (e) {} return 1; })()"""


@dataclass
class Shot:
    """A rendered page, whatever has rendered it."""

    png: bytes
    boxes: list             # of dom.DomBox. From shoot(): as the page gave them
    errors: list[str] = field(default_factory=list)
    blocked: list[str] = field(default_factory=list)        # addresses koda has kept the page from
    capped: bool = False
    content_type: str = ""
    overridden: bool = False
    played: dict | None = None      # what a script came to that was run in the page: {"value": json} or {"error": text}, what "dialogs" said, and where it is "at" when it has left the page


class Hung(Exception):
    """The page does not answer any more. The message: "page" for one that hangs by itself, "script" when it was played with."""


def available() -> bool:
    return sys.platform == "darwin" and Path(_OSASCRIPT).is_file()


def _origin(url: str) -> str:
    """Where a page comes from, as WebKit writes it. "" for a file."""
    u = urlparse(url)
    return "" if u.scheme == "file" else f"{u.scheme}://{u.hostname}" + (f":{u.port}" if u.port and u.port != 80 else "")


def _rules(origins: list[str]) -> str:
    """Nothing but these servers, and the files of the workspace without koda's own for a page that is one (its origin is "")."""
    pass_, stop = "ignore-previous-rules", "block"
    rows = [(".*", stop), *((a, pass_) for a in (r"^data:", r"^blob:", r"^about:"))]
    rows += [(rf"^{scheme}://([^/?#]*@)?{origin.split('://')[1].replace('.', chr(92) + '.')}[/?#]", pass_) for origin in filter(None, origins) for scheme in ("http", "ws")]
    if "" in origins:
        rows += [("^file:", pass_), (r"^file:.*/\.koda/", stop), (r"^file:.*/\.koda/renders/", pass_)]
    return json.dumps([{"trigger": {"url-filter": pattern}, "action": {"type": action}} for pattern, action in rows])


def _run(folder: Path, job: dict, running: list) -> tuple[dict, bytes]:
    """(what the page says, its picture). running: holds the process while it runs, for whoever has to end it, and None from when nothing may begin any more."""
    png = Path(job["png"])
    png.unlink(missing_ok=True)
    (folder / "job.json").write_text(json.dumps({**job, "store": tempfile.mkdtemp(dir=folder)}), encoding="utf-8")
    if None in running:
        raise RuntimeError("stopped")
    try:
        with subprocess.Popen([_OSASCRIPT, "-l", "JavaScript", "-", str(folder / "job.json")], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) as p:
            running.append(p)
            if None in running:
                p.kill()
            try:
                out, err = p.communicate(_JXA, timeout=_TIMEOUT_S)
            except subprocess.TimeoutExpired:
                p.kill()
                raise Hung("page") from None
            finally:
                running.remove(p)
        told = json.loads(out)
    except OSError as e:
        raise RuntimeError(type(e).__name__) from e
    except ValueError:
        told = {"failed": (err.strip().splitlines() or ["no answer"])[-1][:200]}
    if told.get("hung"):
        raise Hung(told["hung"])
    if told.get("at") == "":
        raise ConnectionError(_unopened(told, job["patience"]))
    if told.get("failed") or not png.is_file():
        raise RuntimeError(told.get("failed") or "no picture")
    return whole(told), png.read_bytes()


def _unopened(told: dict, seconds: float) -> str:
    """Why there is no page."""
    if told.get("blocked"):
        return f"다른 곳으로 넘긴다: {told['blocked'][0]}. koda 는 받은 주소의 서버만 연다"
    if told.get("answers"):
        return f"서버가 content-type {next(iter(told['answers'].values()))[1] or '없이'} 로 보내 브라우저가 내려받는다"
    late = f"서버가 {seconds:.0f}초 안에 답하지 않았다"
    known = {None: late, -1001: late, -1004: "서버에 연결되지 않는다. 떠 있는지 보라", -1005: "서버가 답하지 않고 연결을 끊었다. 서버의 출력에서 오류를 보라", -1007: "리다이렉트가 끝나지 않는다", 103: "브라우저가 막는 포트다. 다른 포트로 띄워라"}
    return known.get(told.get("stopped")) or next(iter((told.get("broken") or {}).values()), "")


_ABSENT = "Not allowed to load local resource: "        # so WebKit calls a file that is not there
_REJECTED = "Unhandled Promise Rejection: "
_THROWN = re.compile(rf"(?:{_REJECTED})?\w*(?:Error|Exception)\b|{_REJECTED}|Refused to |Did not parse ")


def _faults(told: dict, page: str, root: Path, origins: list[str]) -> tuple[list[str], list[str]]:
    """(what is wrong with the page, the addresses koda has kept it from, which is no fault of the page), from what the page, the network and WebKit's console say. A console that is not passed on is None. origins: see _rules()."""
    said, heard, answers = told.get("said") or [], told.get("heard"), told.get("answers") or {}
    blocked, missing, thrown = dict.fromkeys(told.get("blocked") or []), {}, []
    refusals = [row.split(" ", 2) for row in told.get("refused") or []]
    refused, answered = {address for *_, address in refusals}, [f"서버가 {status} 로 답했다: {'' if how == 'GET' else how + ' '}{address}" for status, how, address in refusals]

    def absent(address: str, why: str = "") -> None:
        status, kind = answers.get(address) or (0, "")
        if address in blocked or address in refused:       # is named as such
            return
        if address.startswith("file:"):
            path = Path(unquote(urlparse(address).path))
            if path.is_file():
                if not path.resolve().is_relative_to(root):
                    blocked[address] = None
                    return
                why = f"파일은 있다. {_AS_FILE}"
        elif status and not why:
            why = f"서버는 {kind or 'content-type 없이'} 로 보냈다"
        missing.setdefault(address, why)

    for kind, text in said:
        if kind == "socket" and text.startswith(tuple(f"ws{origin[4:]}/" for origin in origins if origin)):       # there it may go
            absent(text)
        elif kind == "socket":
            blocked[text] = None
    for address, why in (told.get("broken") or {}).items():
        absent(address, why)
    for line in heard or []:
        if line.startswith(_ABSENT):
            absent(line[len(_ABSENT):])
        elif _THROWN.match(line) and not any(line.removeprefix(_REJECTED).removeprefix("Error: ") in text for kind, text in said if kind == "error"):
            thrown.append(_PROMISE + line[len(_REJECTED):] if line.startswith(_REJECTED) else line)
    imports = []
    for kind, text in said:
        if kind == "resource":
            absent(text)
        elif kind in ("script", "style"):
            own = Path(unquote(urlparse(text).path)) if text.startswith("file:") else None
            if own and (kind == "script" or not own.is_file()) or text in blocked or text in refused:
                absent(text)
            elif heard is None or not (blocked or missing or thrown or refused):       # else the reason is among them
                imports.append(f"{text or '페이지'} 의 {'스크립트가 import' if kind == 'script' else '스타일이 @import'} 하는 것을 불러오지 못했다" + (". 차단한 주소 때문일 수 있다" if blocked else f". {_AS_FILE}" if page.startswith("file:") and kind == "script" else ""))
    nameless = "스크립트 오류가 났는데 자리를 알 수 없다(" + ("파일로 연 페이지다. 서버로 띄워 다시 그리면 나온다" if page.startswith("file:") else "iframe 안이거나 다른 주소에서 온 스크립트다") + ")"
    errors = [nameless if text.startswith(_MASKED) else text for kind, text in said if kind == "error" and not (thrown and text.startswith(_MASKED))]
    errors = [text + (" (차단한 주소 때문일 수 있다)" if blocked and "module script failed" in text else "") for text in errors + thrown]
    first = int(bool(refusals) and refusals[0][2] == next(iter(answers), ""))         # the page itself
    return [*answered[:first], *errors, *answered[first:], *(f"불러오지 못함: {address}" + (f" ({why})" if why else "") for address, why in missing.items()), *imports], list(blocked)


def shoot(url: str, root: Path, viewport: tuple[int, int], full_page: bool, script: str = "", *, init: str, measure: str, boxes: str, tallest: int, patience_s: float, settle_s: float, running: list | None = None, servers: tuple[str, ...] = ()) -> Shot:
    """servers: origins the page may ask beside its own. ConnectionError when the page did not open, Hung when it stands still in a loop, RuntimeError when there was nothing to open it with."""
    folder, running, origin = Path(tempfile.mkdtemp(prefix="koda-page-")), running if running is not None else [], _origin(url)
    origins = [origin, *servers]
    try:
        job = {
            "url": quote(url, safe="%:/?#[]@!$&'()*+,;=~"), "file": not origin, "lenient": False, "root": str(root), "folder": str(folder), "png": str(folder / "page.png"), "width": viewport[0], "height": viewport[1], "full": full_page, "tallest": tallest,
            "patience": patience_s, "settle": settle_s, "init": init + _GUARD, "still": _STILL, "hook": _HOOK, "measure": measure, "boxes": boxes, "script": script, "rules": _rules(origins)}
        told, png = _run(folder, job, running)
        said, played = told.get("said") or [], told.get("played")
        if not origin and any(text.startswith(_MASKED) for _, text in said):        # where it went wrong, from a second look that takes the page less strictly than a browser does. The first one says what the user will see
            try:
                more, _ = _run(folder, {**job, "lenient": True, "full": False}, running)
            except (Hung, ConnectionError, RuntimeError):
                more = {}
            if ((played or {}).get("error") or "").startswith(_MASKED):
                played = more.get("played") or played
            if named := [row for row in more.get("said") or [] if row[0] == "error" and row not in said and not row[1].startswith(_MASKED)]:
                told["said"] = [row for row in said if not row[1].startswith(_MASKED)] + named
        errors, blocked = _faults(told, url, root, origins)
        kind = next(iter((told.get("answers") or {}).values()), (0, ""))[1] if origin else ""
        return Shot(png, told.get("boxes") or [], errors, blocked, bool(told.get("capped")), kind, played=played or ({"error": f"{patience_s:.0f}초 안에 끝나지 않았다"} if script else None))
    finally:
        shutil.rmtree(folder, ignore_errors=True)
