"""Renders a page with the WebKit that every Mac has, for a koda without Playwright's chromium.

A page is what people ask for first, and a script that breaks as it runs shows in no syntax check. The script below runs in osascript: no window, no browser of the user, nothing to install. WebKit takes such a page for one that nobody sees and spares itself the work, so a good part of what is here gives the page back what it has in front of a person: timers at full speed, frames, the end of an animation, the focus.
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
from urllib.parse import unquote, urlparse

from .dom import whole

_OSASCRIPT = "/usr/bin/osascript"
_TIMEOUT_S = 45
_MASKED = "Script error"        # what a page opened as a file is told of the faults of its scripts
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
  conf.websiteDataStore = $.WKWebsiteDataStore.nonPersistentDataStore;
  if (job.lenient) conf.preferences.setValueForKey(true, 'allowFileAccessFromFileURLs');
  try { conf.preferences.setValueForKey(false, 'hiddenPageDOMTimerThrottlingEnabled'); } catch (e) {}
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
  const at = ask('location.href');
  if (at === undefined) return JSON.stringify({hung: 'page'});
  if (!at || at === 'about:blank') return JSON.stringify({at: ''});
  let height = job.height, capped = false;
  if (job.full) {
    const all = ask(job.measure) || height;
    height = Math.max(1, Math.min(all, job.tallest)); capped = all > job.tallest;
    if (web.respondsToSelector('_setViewportSizeForCSSViewportUnits:')) web._setViewportSizeForCSSViewportUnits($.NSMakeSize(job.width, job.height));       // or 100vh grows with the view
    web.setFrame($.NSMakeRect(0, 0, job.width, height));
    wait(job.settle);
  }
  let played = null;
  if (job.script) {
    try { new Function('return ' + job.script); } catch (e) { played = {error: 'SyntaxError: ' + e.message}; }
    if (!played) {
      if (ask('(' + job.script + ', 1)') === undefined) return JSON.stringify({hung: 'script'});
      wait(job.patience, () => (played = ask('window.__koda_played || null')) !== null);
      if (played === undefined) return JSON.stringify({hung: 'script'});
    }
    wait(job.settle);
  }
  ask(job.still);
  const boxes = ask('(' + job.boxes + ')()'), said = ask('window.__koda_said');
  let shot;
  web.takeSnapshotWithConfigurationCompletionHandler($(), (image, error) => { shot = image && !image.isNil() ? image : null; });
  wait(job.patience, () => shot !== undefined);
  if (!shot) return JSON.stringify({failed: 'no picture'});
  const rep = $.NSBitmapImageRep.alloc.initWithBitmapDataPlanesPixelsWidePixelsHighBitsPerSampleSamplesPerPixelHasAlphaIsPlanarColorSpaceNameBytesPerRowBitsPerPixel(
    null, job.width, height, 8, 4, true, false, $.NSDeviceRGBColorSpace, 0, 0);
  $.NSGraphicsContext.saveGraphicsState;
  $.NSGraphicsContext.setCurrentContext($.NSGraphicsContext.graphicsContextWithBitmapImageRep(rep));
  shot.drawInRect($.NSMakeRect(0, 0, job.width, height));
  $.NSGraphicsContext.restoreGraphicsState;
  rep.representationUsingTypeProperties($.NSBitmapImageFileTypePNG, $()).writeToFileAtomically(job.png, true);
  return JSON.stringify({at, boxes, said, capped, played});
}
"""

# What a page says of its own faults, and which addresses it has asked for in vain. koda finds out why.
_HOOK = r"""(() => {
  let said = [];
  try { if (top !== window && top.__koda_said) said = top.__koda_said; } catch (e) {}
  window.__koda_said = said;
  const say = (kind, text) => { if (said.length < 200) said.push([kind, String(text)]); };
  const missed = (what) => { try { say('resource', new URL(what && what.url || what, document.baseURI).href); } catch (e) {} };
  const refused = (status, where) => { if (status >= 400) say('error', '서버가 ' + status + ' 로 답했다: ' + where); };
  addEventListener('error', (e) => {
    const t = e.target;
    if (!t || t === window) return say('error', (e.error && e.error.name && !String(e.message).includes(e.error.name) ? e.error.name + ': ' : '') + e.message + (e.lineno ? ' (' + String(e.filename || '').split('/').pop() + ':' + e.lineno + ')' : ''));
    if (t.getAttribute && t.getAttribute('src') === '') return;
    const from = t.src || (t.href && t.href.baseVal !== undefined ? t.href.baseVal : t.href);
    if (from) return missed(from);
    // A style or a module does not say what it has missed.
    const outside = ((t.textContent || '') + [...document.querySelectorAll('script[type=importmap]')].map((m) => m.textContent)).match(/https?:[^'"\s)]+/);
    if (outside && !outside[0].startsWith(location.origin + '/')) missed(outside[0]);
    else say('error', '스크립트가 import 하는 것을 불러오지 못했다' + (location.protocol === 'file:' ? '. AS_FILE' : ''));
  }, true);
  addEventListener('unhandledrejection', (e) => say('error', '처리하지 않은 Promise 오류: ' + (e.reason && e.reason.message || e.reason)));
  const get = window.fetch, open = XMLHttpRequest.prototype.open;
  window.fetch = (what, how) => get(what, how).then((r) => { refused(r.status, r.url); return r; }, (e) => { if (e.name !== 'AbortError') missed(what); throw e; });
  XMLHttpRequest.prototype.open = function (how, what, ...more) {
    this.addEventListener('error', () => missed(what));
    this.addEventListener('load', () => refused(this.status, this.responseURL));
    return open.call(this, how, what, ...more);
  };
  const Socket = window.WebSocket;
  window.WebSocket = class WebSocket extends Socket { constructor(...a) { super(...a); this.addEventListener('error', () => missed(a[0])); } };
  const old = console.error;
  const plain = (x) => { try { return x instanceof Error ? x.name + ': ' + x.message : typeof x === 'object' ? JSON.stringify(x) : String(x); } catch (e) { return Object.prototype.toString.call(x); } };
  console.error = function (...a) { say('error', a.map(plain).join(' ')); return old.apply(this, a); };
})();""".replace("AS_FILE", _AS_FILE)


# What a page has when a person looks at it, and what it must not have of that person's: the clipboard.
_AWAKE = r"""(() => {
  const due = new Map();
  let last = 0;
  window.requestAnimationFrame = (f) => { const id = ++last; due.set(id, setTimeout(() => { due.delete(id); f(performance.now()); }, 16)); return id; };
  window.cancelAnimationFrame = (id) => { clearTimeout(due.get(id)); due.delete(id); };
  Object.defineProperty(document, 'hidden', { get: () => false });
  Object.defineProperty(document, 'visibilityState', { get: () => 'visible' });
  const focused = document.hasFocus.bind(document);
  document.hasFocus = () => true;
  for (const [heard, missing] of [['focusin', 'focus'], ['focusout', 'blur']])
    addEventListener(heard, (e) => { if (!focused()) e.target.dispatchEvent(new FocusEvent(missing, { relatedTarget: e.relatedTarget })); }, true);
  const since = new WeakMap();
  setInterval(() => {
    for (const a of document.getAnimations()) {
      const time = a.effect && a.effect.getComputedTiming();
      if (!time || time.endTime === Infinity || a.playState !== 'running') continue;
      if (!since.has(a)) since.set(a, performance.now());
      else if (performance.now() - since.get(a) >= time.endTime) {
        const on = a.effect.target;
        a.finish();
        if (on && a.transitionProperty) on.dispatchEvent(new TransitionEvent('transitionend', { propertyName: a.transitionProperty, bubbles: true }));
        else if (on && a.animationName) on.dispatchEvent(new AnimationEvent('animationend', { animationName: a.animationName, bubbles: true }));
      }
    }
  }, 30);
  let copied = '';
  if (navigator.clipboard)
    for (const [name, value] of Object.entries({ writeText: async (t) => { copied = String(t); }, readText: async () => copied, write: async () => {}, read: async () => [] }))
      Object.defineProperty(navigator.clipboard, name, { value });
  const command = Document.prototype.execCommand;
  Document.prototype.execCommand = function (what, ...more) { return /^(copy|cut|paste)$/i.test(what) || command.call(this, what, ...more); };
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
    played: dict | None = None      # what a script came to that was run in the page: {"value": json} or {"error": text}, and what dialogs said


class Hung(Exception):
    """The page does not answer any more. The message: "page" for one that hangs by itself, "script" when it was played with."""


def available() -> bool:
    return sys.platform == "darwin" and Path(_OSASCRIPT).is_file()


def _rules(origin: str) -> str:
    """Nothing but the files of the workspace without koda's own, or the one server that is looked at."""
    pass_, stop = "ignore-previous-rules", "block"
    rows = [(".*", stop), *((a, pass_) for a in (r"^data:", r"^blob:", r"^about:"))]
    if origin:
        rows.append(("^" + re.escape(origin).replace(r"\:", ":").replace(r"\-", "-") + "[/?#]", pass_))
    else:
        rows += [("^file:", pass_), (r"^file:.*/\.koda/", stop), (r"^file:.*/\.koda/renders/", pass_)]
    return json.dumps([{"trigger": {"url-filter": pattern}, "action": {"type": action}} for pattern, action in rows])


def _run(folder: Path, job: dict, running: list) -> tuple[dict, bytes]:
    """(what the page says, its picture). running: holds the process while it runs, for whoever has to end it."""
    png = Path(job["png"])
    png.unlink(missing_ok=True)
    (folder / "job.json").write_text(json.dumps(job), encoding="utf-8")
    try:
        with subprocess.Popen([_OSASCRIPT, "-l", "JavaScript", "-", str(folder / "job.json")], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) as p:
            running.append(p)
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
        raise ConnectionError
    if told.get("failed") or not png.is_file():
        raise RuntimeError(told.get("failed") or "no picture")
    return whole(told), png.read_bytes()


def _why_missing(text: str, page: str) -> str:
    """Behind the address of a file that is there after all."""
    path = Path(unquote(urlparse(text).path))
    return f" (파일은 있다. {_AS_FILE})" if text.startswith("file:") and text.split("?")[0].split("#")[0] != page and path.is_file() else ""


def shoot(url: str, root: Path, viewport: tuple[int, int], full_page: bool, script: str = "", *, origin: str, init: str, measure: str, boxes: str, tallest: int, patience_s: float, settle_s: float, running: list | None = None) -> Shot:
    """origin: of a page that a server sends, "" for a file. ConnectionError when the page did not open, Hung when it stands still in a loop, RuntimeError when there was nothing to open it with."""
    folder, running = Path(tempfile.mkdtemp(prefix="koda-page-")), running if running is not None else []
    try:
        job = {
            "url": url, "file": not origin, "lenient": False, "root": str(root), "folder": str(folder), "png": str(folder / "page.png"), "width": viewport[0], "height": viewport[1], "full": full_page, "tallest": tallest,
            "patience": patience_s, "settle": settle_s, "init": init + _AWAKE, "still": _STILL, "hook": _HOOK, "measure": measure, "boxes": boxes, "script": script, "rules": _rules(origin)}
        told, png = _run(folder, job, running)
        said, played = told.get("said") or [], told.get("played")
        if not origin and any(text.startswith(_MASKED) for _, text in said):        # what went wrong, from a second look that takes the page less strictly than a browser does. The first one says what the user will see
            try:
                more, _ = _run(folder, {**job, "lenient": True, "full": False}, running)
            except (Hung, ConnectionError, RuntimeError):
                more = {}
            if (played or {}).get("error", "").startswith(_MASKED):
                played = more.get("played") or played
            if named := [row for row in more.get("said") or [] if row[0] == "error" and row not in said and not row[1].startswith(_MASKED)]:
                said = [row for row in said if not row[1].startswith(_MASKED)] + named
        nameless = "스크립트 오류가 났는데 자리를 알 수 없다(" + ("파일로 연 페이지다. 서버로 띄워 다시 그리면 나온다" if not origin else "iframe 안이거나 다른 주소에서 온 스크립트다") + ")"
        said = [[kind, nameless if text.startswith(_MASKED) else text] for kind, text in said]
        held = lambda kind, text: kind == "resource" and bool(re.match("(?:https?|wss?):", text)) and not (origin and text.startswith(origin + "/"))         # by the rules, which is no fault of the page
        errors = [text if kind == "error" else f"불러오지 못함: {text}{_why_missing(text, url)}" for kind, text in said if not held(kind, text)]
        return Shot(png, told.get("boxes") or [], errors, [text for kind, text in said if held(kind, text)], bool(told.get("capped")),
                    played=played or ({"error": f"{patience_s:.0f}초 안에 끝나지 않았거나 페이지가 다른 곳으로 넘어갔다"} if script else None))
    finally:
        shutil.rmtree(folder, ignore_errors=True)
