"""Renders a page with the WebKit that every Mac has, for a koda without Playwright's chromium.

A page is what people ask for first, and a script that breaks as it runs shows in no syntax check. The script below runs in osascript: no window, no browser of the user, nothing to install.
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

_OSASCRIPT = "/usr/bin/osascript"
_TIMEOUT_S = 45
_MASKED = "Script error"        # what a page opened as a file is told of the faults of its scripts

_JXA = r"""ObjC.import('WebKit'); ObjC.import('Cocoa');
function run(argv) {
  const job = JSON.parse($.NSString.stringWithContentsOfFileEncodingError(argv[0], $.NSUTF8StringEncoding, $()).js);
  $.NSApplication.sharedApplication.setActivationPolicy($.NSApplicationActivationPolicyProhibited);
  const loop = $.NSRunLoop.currentRunLoop;
  const wait = (seconds, done) => {
    const end = Date.now() + seconds * 1000;
    while (Date.now() < end && !(done && done())) loop.runModeBeforeDate($.NSDefaultRunLoopMode, $.NSDate.dateWithTimeIntervalSinceNow(0.02));
  };
  const conf = $.WKWebViewConfiguration.alloc.init;
  conf.websiteDataStore = $.WKWebsiteDataStore.nonPersistentDataStore;
  if (job.lenient) conf.preferences.setValueForKey(true, 'allowFileAccessFromFileURLs');
  let ready = false, rules = null;
  $.WKContentRuleListStore.storeWithURL($.NSURL.fileURLWithPath(job.folder)).compileContentRuleListForIdentifierEncodedContentRuleListCompletionHandler('koda', job.rules, (list, error) => { rules = list; ready = true; });
  wait(10, () => ready);
  if (!rules || rules.isNil()) return JSON.stringify({failed: 'no rules'});
  conf.userContentController.addContentRuleList(rules);
  for (const source of [job.hook, job.init])
    conf.userContentController.addUserScript($.WKUserScript.alloc.initWithSourceInjectionTimeForMainFrameOnly(source, $.WKUserScriptInjectionTimeAtDocumentStart, false));
  const web = $.WKWebView.alloc.initWithFrameConfiguration($.NSMakeRect(0, 0, job.width, job.height), conf);
  const ask = (code) => {
    let got;
    web.evaluateJavaScriptCompletionHandler('JSON.stringify(' + code + ')', (value, error) => { got = value && !value.isNil() ? ObjC.unwrap(value) : null; });
    wait(job.patience, () => got !== undefined);
    return got ? JSON.parse(got) : null;
  };
  const url = $.NSURL.URLWithString(job.url);
  if (!job.file) web.loadRequest($.NSURLRequest.requestWithURL(url));
  else web.loadFileURLAllowingReadAccessToURL(url, $.NSURL.fileURLWithPathIsDirectory(job.root, true));
  wait(job.patience, () => !web.isLoading);
  wait(job.settle);
  const at = web.URL && !web.URL.isNil() ? ObjC.unwrap(web.URL.absoluteString) : '';
  let height = job.height, capped = false;
  if (job.full) {
    const all = ask(job.measure) || height;
    height = Math.max(1, Math.min(all, job.tallest)); capped = all > job.tallest;
    web.setFrame($.NSMakeRect(0, 0, job.width, height));
    wait(job.settle);
  }
  let played = null;
  if (job.script) {
    try { new Function('return ' + job.script); } catch (e) { played = {error: 'SyntaxError: ' + e.message}; }
    if (!played) ask('(' + job.script + ', 1)');
    wait(job.patience, () => (played = played || ask('window.__koda_played || null')) !== null);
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

# What a page says of its own faults. Resources that do not load tell their address.
_HOOK = r"""(() => {
  const said = window.__koda_said = [];
  const say = (kind, text, from) => { if (said.length < 200) said.push([kind, String(text), String(from || '')]); };
  addEventListener('error', (e) => {
    const t = e.target;
    if (t && t !== window && (t.src || t.href)) say('resource', t.src || t.href);
    else if (t && t !== window) say('error', '스크립트가 import 하는 것을 불러오지 못했다' + (location.protocol === 'file:' ? '. 파일로 연 페이지에서는 import 와 fetch 가 막힌다. 서버로 띄우거나 한 파일에 담아라' : ''));
    else say('error', (e.error && e.error.name && !String(e.message).includes(e.error.name) ? e.error.name + ': ' : '') + e.message + (e.lineno ? ' (' + String(e.filename || '').split('/').pop() + ':' + e.lineno + ')' : ''));
  }, true);
  addEventListener('unhandledrejection', (e) => say('error', '처리하지 않은 Promise 오류: ' + (e.reason && e.reason.message || e.reason)));
  const old = console.error;
  console.error = function (...a) { say('error', a.map((x) => x instanceof Error ? x.name + ': ' + x.message : typeof x === 'object' ? JSON.stringify(x) : x).join(' ')); return old.apply(this, a); };
})();"""


# Nobody sees this page, so WebKit stands still for it: a game would never draw its first picture, and a card that fades in would stay away.
_AWAKE = r"""(() => {
  const due = new Map();
  let last = 0;
  window.requestAnimationFrame = (f) => { const id = ++last; due.set(id, setTimeout(() => { due.delete(id); f(performance.now()); }, 16)); return id; };
  window.cancelAnimationFrame = (id) => { clearTimeout(due.get(id)); due.delete(id); };
  Object.defineProperty(document, 'hidden', { get: () => false });
  Object.defineProperty(document, 'visibilityState', { get: () => 'visible' });
})();"""
# As Playwright does for a picture: what comes to an end is at its end, what goes on for ever is at its beginning.
_STILL = """(() => { for (const a of document.getAnimations()) try { a.effect.getComputedTiming().iterations === Infinity ? a.cancel() : a.finish(); } catch (e) {} return 1; })()"""


@dataclass
class Shot:
    """A rendered page, whatever has rendered it."""

    png: bytes
    boxes: list             # of dom.DomBox. From shoot(): as the page gave them
    errors: list[str] = field(default_factory=list)
    blocked: int = 0
    capped: bool = False
    content_type: str = ""
    overridden: bool = False
    played: dict | None = None      # what a script came to that was run in the page: {"value": json} or {"error": text}, and what dialogs said


def available() -> bool:
    return sys.platform == "darwin" and Path(_OSASCRIPT).is_file()


def _rules(origin: str) -> str:
    """Nothing but the files of the workspace, or the one server that is looked at."""
    allowed = [r"^data:", r"^blob:", r"^about:", "^" + re.escape(origin).replace(r"\:", ":").replace(r"\-", "-") + r"[/?#]" if origin else r"^file:"]
    return json.dumps([{"trigger": {"url-filter": ".*"}, "action": {"type": "block"}}, *({"trigger": {"url-filter": a}, "action": {"type": "ignore-previous-rules"}} for a in allowed)])


def _run(folder: Path, job: dict) -> tuple[dict, bytes]:
    """(what the page says, its picture)."""
    png = Path(job["png"])
    png.unlink(missing_ok=True)
    (folder / "job.json").write_text(json.dumps(job), encoding="utf-8")
    try:
        ran = subprocess.run([_OSASCRIPT, "-l", "JavaScript", "-", str(folder / "job.json")], input=_JXA, capture_output=True, text=True, timeout=_TIMEOUT_S)
        told = json.loads(ran.stdout)
    except (OSError, subprocess.SubprocessError) as e:
        raise RuntimeError(type(e).__name__) from e
    except ValueError:
        told = {"failed": (ran.stderr.strip().splitlines() or ["no answer"])[-1][:200]}
    if told.get("failed") or not png.is_file():
        raise RuntimeError(told.get("failed") or "no picture")
    return told, png.read_bytes()


def shoot(url: str, root: Path, viewport: tuple[int, int], full_page: bool, script: str = "", *, origin: str, init: str, measure: str, boxes: str, tallest: int, patience_s: float, settle_s: float) -> Shot:
    """origin: of a page that a server sends, "" for a file. ConnectionError when the page did not open, RuntimeError when there was nothing to open it with."""
    folder = Path(tempfile.mkdtemp(prefix="koda-page-"))
    try:
        job = {
            "url": url, "file": not origin, "lenient": False, "root": str(root), "folder": str(folder), "png": str(folder / "page.png"), "width": viewport[0], "height": viewport[1], "full": full_page, "tallest": tallest,
            "patience": patience_s, "settle": settle_s, "init": init + _AWAKE, "still": _STILL, "hook": _HOOK, "measure": measure, "boxes": boxes, "script": script, "rules": _rules(origin)}
        told, png = _run(folder, job)
        if not told.get("at"):
            raise ConnectionError
        said = told.get("said") or []
        if any(text.startswith(_MASKED) for _, text, _ in said):        # what went wrong, from a second look that takes the page less strictly than a browser does. The first one says what the user will see
            more, _ = _run(folder, {**job, "lenient": True, "full": False})
            told["played"] = told.get("played") and more.get("played") if (told.get("played") or {}).get("error", "").startswith(_MASKED) else told.get("played")
            said = [row for row in said if not row[1].startswith(_MASKED)] + [row for row in more.get("said") or [] if row[0] == "error" and row not in said]
        # What the rules hold back is no fault of the page, and what is missing from its own files is one.
        outside = [text for kind, text, _ in said if kind == "resource" and (not text.startswith("file:") if not origin else not text.startswith(origin))]
        errors = [text if kind == "error" else f"불러오지 못함: {text}" for kind, text, _ in said if not (kind == "resource" and text in outside)]
        return Shot(png, told.get("boxes") or [], errors, len(outside), bool(told.get("capped")),
                    played=told.get("played") or ({"error": f"{patience_s:.0f}초 안에 끝나지 않았거나 페이지가 다른 곳으로 넘어갔다"} if script else None))
    finally:
        shutil.rmtree(folder, ignore_errors=True)
