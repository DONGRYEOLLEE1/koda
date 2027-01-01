"""Renders a page with the WebKit that every Mac has, for a koda without Playwright's chromium.

A page is what people ask for first, and a script that breaks as it runs shows in no syntax check. The script below runs in osascript: no browser of the user, nothing to install. For a page that nobody sees WebKit spares itself timers, frames, the focus and sound, so the page stands in a window that says it is in front of a person. That window is never shown and lies far off every screen, for whatever WebKit might open beside it.
"""
from __future__ import annotations

import json
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from contextlib import suppress
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from urllib.parse import quote, unquote, urlparse

from .dom import whole

LOCAL_HOSTS = frozenset({"127.0.0.1", "localhost"})
_OSASCRIPT = "/usr/bin/osascript"
_TIMEOUT_S = 45
_MASKED = "Script error"        # what a page opened as a file is told of the faults of its scripts
_PROMISE = "unhandled Promise error: "
_AS_FILE = "In a page that is opened as a file, import and fetch are blocked. Serve it from a server or put everything into one file"

_JXA = r"""ObjC.import('WebKit'); ObjC.import('Cocoa'); ObjC.import('Carbon');
function run(argv) {
  const job = JSON.parse($.NSString.stringWithContentsOfFileEncodingError(argv[0], $.NSUTF8StringEncoding, $()).js);
  $.NSApplication.sharedApplication.setActivationPolicy($.NSApplicationActivationPolicyProhibited);
  $.NSUserDefaults.standardUserDefaults.registerDefaults($({AppleShowScrollBars: 'WhenScrolling'}));     // for this process alone: a bar would take its width from the page
  const loop = $.NSRunLoop.currentRunLoop;
  const wait = (seconds, done) => {
    const end = Date.now() + seconds * 1000;
    while (Date.now() < end && !(done && done())) {
      loop.runModeBeforeDate($.NSDefaultRunLoopMode, $.NSDate.dateWithTimeIntervalSinceNow(0.02));
      if ($.IsSecureEventInputEnabled()) $.DisableSecureEventInput();        // on for a password field, and then for the whole Mac
    }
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

  const told = { blocked: [], apps: [], answers: {}, refused: [], broken: {}, heard: hears ? [] : null };
  const keep = (list, what) => { if (list.length < 300 && !list.includes(what)) list.push(what); };
  const address = (url) => ObjC.unwrap(url.absoluteString);
  const listener = (name, methods) => {
    for (const [heard, does] of Object.entries(methods)) methods[heard] = { types: ['void', heard.match(/:/g).map(() => 'id')], implementation: does };
    ObjC.registerSubclass({ name, methods });
    return $[name].alloc.init;
  };
  // WebKit hands an address of another app to it, as mailto: to Mail. That ends here. For any other host it first asks LSAppLink for an app that opens it, as Zoom does its links. The question is put for an address that no app has, so that WebKit gets its answer and goes on by itself: a form keeps its data, a download is one, and what lies outside is blocked.
  ObjC.bindFunction('class_getInstanceMethod', ['void *', ['id', 'SEL']]); ObjC.bindFunction('class_getClassMethod', ['void *', ['id', 'SEL']]);
  ObjC.bindFunction('method_getImplementation', ['void *', ['void *']]); ObjC.bindFunction('method_setImplementation', ['void *', ['void *', 'void *']]);
  ObjC.bindFunction('object_getClass', ['id', ['id']]); ObjC.bindFunction('class_addMethod', ['bool', ['id', 'SEL', 'void *', 'char *']]);
  const nobodys = $.NSURL.URLWithString('http://localhost/');
  for (const [owner, find, name, type] of [[$.NSWorkspace, $.class_getInstanceMethod, 'openURL:', 'bool'], [$.NSWorkspace, $.class_getInstanceMethod, 'openURL:configuration:completionHandler:', 'void'], [$.LSAppLink, $.class_getClassMethod, 'openWithURL:configuration:completionHandler:', 'void'], [$.LSAppLink, $.class_getClassMethod, 'openWithURL:completionHandler:', 'void']]) {
    const own = 'KodaKeeps' + owner.description.js + name.replace(/:/g, ''), place = find(owner, name), parts = name.match(/\w+:/g);
    if (!place) continue;
    let does = (url) => { keep(told.apps, address(url)); return false; };
    if (owner === $.LSAppLink) {
      const real = 'koda' + name, call = real.replace(/:(\w?)/g, (_, next) => next.toUpperCase());
      $.class_addMethod($.object_getClass(owner), real, $.method_getImplementation(place), 'v@:' + parts.map((part) => part === 'completionHandler:' ? '^v' : '@').join(''));
      does = (url, ...more) => {
        if (/^http/.test(address(url)) && !job.origins.some((own) => address(url).startsWith(own + '/'))) keep(told.blocked, address(url));      // as the rules will. The answer can come after the picture
        owner[call](nobodys, ...more);
      };
    }
    ObjC.registerSubclass({ name: own, methods: { [name]: { types: [type, parts.map((part) => part === 'completionHandler:' ? 'void *' : 'id')], implementation: does } } });       // a block taken for an object would be released once too often
    $.method_setImplementation(place, $.method_getImplementation($.class_getInstanceMethod($[own], name)));
  }
  const moves = listener('KodaMoves', {
    '_webView:contentRuleListWithIdentifier:performedAction:forURL:': (w, name, action, url) => { if (action.blockedLoad) keep(told.blocked, address(url)); },
    'webView:didFailProvisionalNavigation:withError:': (w, which, error) => { told.stopped = Number(error.code); },
  });
  const loads = listener('KodaLoads', {
    'webView:resourceLoad:didReceiveResponse:': (w, load, answer) => {
      const from = address(answer.URL), status = answer.respondsToSelector('statusCode') ? Number(answer.statusCode) : 0;
      if (/^(http|file)/.test(from)) told.answers[from] = [status, ObjC.unwrap(answer.MIMEType) || ''];
      if (status && Number(load.resourceType) === 3 && load.parentFrame.isNil() && /^\s*attachment/i.test(ObjC.unwrap(answer.valueForHTTPHeaderField('Content-Disposition')) || '')) told.saved = from;         // a browser keeps the page and saves the file
      if (status >= 400) keep(told.refused, `${status} ${ObjC.unwrap(load.originalHTTPMethod) || 'GET'} ${from}`);          // a GET that goes well must not hide a POST to the same address that did not
    },
    'webView:resourceLoad:didCompleteWithError:response:': (w, load, error, answer) => { if (error && !error.isNil() && Number(error.code) !== -999) told.broken[address(load.originalURL)] = ObjC.unwrap(error.localizedDescription); },
  });
  const console = listener('KodaConsole', { '_webView:didReceiveConsoleLogForTesting:': (w, line) => { if (hears && !ObjC.unwrap(line).startsWith('\u2063')) keep(told.heard, ObjC.unwrap(line).slice(0, 500)); } });
  web.setNavigationDelegate(moves); web.setUIDelegate(console); web._setResourceLoadDelegate(loads);

  const ask = (code) => {         // undefined: the page has not answered, so it hangs
    let got;
    web.evaluateJavaScriptCompletionHandler('JSON.stringify(' + code + ')', (value, error) => { got = value && !value.isNil() ? ObjC.unwrap(value) : null; });
    wait(job.patience, () => got !== undefined);
    return got ? JSON.parse(got) : got;
  };
  const url = $.NSURL.URLWithString(job.url);
  if (!job.file) web.loadRequest($.NSURLRequest.requestWithURL(url));
  else web.loadFileURLAllowingReadAccessToURL(url, $.NSURL.URLWithString(job.root));
  wait(job.patience, () => !web.isLoading);
  wait(job.settle);
  told.at = ask('location.href');
  if (told.at === undefined) return JSON.stringify({hung: 'page'});
  if (!told.at || told.at === 'about:blank') return JSON.stringify({...told, at: ''});
  wait(job.moving, () => !ask('window.__koda_moving && window.__koda_moving()'));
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
      if (gone) played = {gone: true};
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
  const missed = (what, kind = 'resource') => { try { say(kind, new URL(what && what.url || what, document.baseURI).href); } catch (e) {} };
  addEventListener('error', (e) => {
    const t = e.target;
    if (!t || t === window) return say('error', (e.error && e.error.name && !String(e.message).includes(e.error.name) ? e.error.name + ': ' : '') + e.message + (e.lineno ? ' (' + String(e.filename || '').split('/').pop() + ':' + e.lineno + ')' : ''));
    if (t.getAttribute && (t.getAttribute('src') === '' || t.getAttribute('href') === '')) return;
    const from = t.currentSrc || t.src || (t.href && t.href.baseVal !== undefined ? t.href.baseVal : t.href) || (t.srcset || '').trim().split(/\s/)[0];
    if (/^(script|style|link)$/i.test(t.tagName)) say(/^script$/i.test(t.tagName) ? 'script' : 'style', from || '');       // itself, or what it imports
    else if (from && !(t.tagName === 'SOURCE' && t.nextElementSibling && t.nextElementSibling.tagName === 'SOURCE')) missed(from, 'media');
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
  for (const name of ['Worker', 'SharedWorker']) if (window[name]) {
    const Own = window[name];
    window[name] = { [name]: class extends Own { constructor(...a) { super(...a); this.addEventListener('error', (e) => { if (!e.message) missed(a[0], 'script'); }); } } }[name];
  }
  for (const name of ['log', 'info', 'warn', 'debug']) {        // WebKit passes them on with the faults, so they get a sign nobody sees
    const own = console[name];
    console[name] = function (...a) { let first = ''; try { first = String(a[0]); } catch (e) {} return own.call(this, '\u2063' + first, ...a.slice(1)); };
  }
  const old = console.error;
  const plain = (x) => { try { return x instanceof Error ? x.name + ': ' + x.message : typeof x === 'object' ? JSON.stringify(x) : String(x); } catch (e) { return Object.prototype.toString.call(x); } };
  console.error = function (...a) { say('error', a.map(plain).join(' ')); return old.apply(this, a); };
})();""".replace("PROMISE", _PROMISE)

# What the page must not have of the person at this Mac: the clipboard, the ears, the screen, and the pickers and menus WebKit would open. A camera is refused, as by a person who says no.
_GUARD = r"""(() => {
  let copied = '';
  if (navigator.clipboard)
    for (const [name, value] of Object.entries({ writeText: async (t) => { copied = String(t); }, readText: async () => copied, write: async () => {}, read: async () => [] }))
      Object.defineProperty(navigator.clipboard, name, { value, writable: true, configurable: true });
  if (window.speechSynthesis) {
    const speak = SpeechSynthesis.prototype.speak;
    Object.defineProperty(SpeechSynthesis.prototype, 'speak', { value: function (words) { words.volume = 0; return speak.call(this, words); }, writable: true, configurable: true });
  }
  if (!Element.prototype.requestFullscreen) {
    let full = null;
    const change = (to) => { full = to; (to || document).dispatchEvent(new Event('fullscreenchange', { bubbles: true })); };
    Element.prototype.requestFullscreen = async function () { change(this); };
    document.exitFullscreen = async () => change(null);
    Object.defineProperties(document, { fullscreenElement: { get: () => full, configurable: true }, fullscreenEnabled: { value: true, configurable: true } });
  }
  // A WebKit build can expose the native devices even in a hidden view. The renderer never needs access to them.
  {
    const refuse = async () => { throw new DOMException('Permission denied', 'NotAllowedError'); };
    Object.defineProperty(navigator, 'mediaDevices', { value: Object.assign(new EventTarget(), { getUserMedia: refuse, getDisplayMedia: refuse, enumerateDevices: async () => [], getSupportedConstraints: () => ({}) }), configurable: true });
  }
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
STILL = """(() => { for (const a of document.getAnimations()) try { a.effect.getComputedTiming().iterations === Infinity ? a.cancel() : a.finish(); } catch (e) {} return 1; })()"""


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
    played: dict | None = None      # what a script came to that was run in the page: {"value": json}, {"error": text} or {"gone": True} when the page was loaded anew under it, and what "dialogs" said
    at: str = ""            # the address of what is shown, when it is not the one that was asked for
    apps: list[str] = field(default_factory=list)       # addresses that another app would have opened
    saved: str = ""         # the address of a file that a browser would have saved. When the page is gone, here it has taken its place


class Hung(Exception):
    """The page does not answer any more. The message: "page" for one that hangs by itself, "script" when it was played with."""


def available() -> bool:
    return sys.platform == "darwin" and Path(_OSASCRIPT).is_file()


def unheard(urls: list[str], late: set[str] = frozenset()) -> list[str]:
    """The addresses among them that are on this machine and at which no server took connections. late: the ports of servers that have come up since."""
    @lru_cache(None)
    def nobody(host: str, port: int) -> bool:
        try:
            socket.create_connection((host, port), 0.5).close()
        except OSError as e:
            return isinstance(e, ConnectionRefusedError)
        return str(port) in late

    asked = [(url, urlparse(url)) for url in dict.fromkeys(urls)]
    return [url for url, u in asked if u.hostname in LOCAL_HOSTS and nobody(u.hostname, u.port or (443 if u.scheme in ("https", "wss") else 80))]


def _origin(url: str) -> str:
    """Where a page comes from, as WebKit writes it. "" for a file."""
    u = urlparse(url)
    return "" if u.scheme == "file" else f"{u.scheme}://{u.hostname}" + (f":{u.port}" if u.port and u.port != 80 else "")


def _same(one: str, other: str) -> bool:
    """Whether two addresses show the same page. What stands behind a # is a place in it, and some apps have their pages there."""
    parts = [tuple(map(unquote, u._replace(path=u.path or "/"))) for u in map(urlparse, (one, other))]
    return parts[0] == parts[1]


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
        with subprocess.Popen([_OSASCRIPT, "-l", "JavaScript", "-", str(folder / "job.json")], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, encoding="utf-8", errors="replace") as p:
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
    if elsewhere := [*(told.get("blocked") or []), *(told.get("apps") or [])]:
        return f"it redirects to {elsewhere[0]}, but no server listens at that port. See whether it is up and whether the port is right" if unheard(elsewhere[:1]) else f"it redirects to another place: {elsewhere[0]}. koda opens only the address it was given and servers that you have started"
    late = f"the server did not answer within {seconds:.0f} seconds"
    if told.get("saved"):
        return "the server sends it as an attachment, so a browser downloads it"
    if told.get("answers"):
        status, kind = next(iter(told["answers"].values()))
        return f"the server answered {status} without content" if status in (204, 205) else late if told.get("stopped") is None else f"the server sends it as content-type {kind or '(none)'}, so a browser downloads it"
    known = {None: late, -1001: late, -1004: "there is no connection to the server. See whether it is up", -1005: "the server closed the connection without an answer. Look for the error in the output of the server", -1007: "the redirects do not end", 103: "browsers block this port. Start the server at another port"}
    return known.get(told.get("stopped")) or next(iter((told.get("broken") or {}).values()), "")


_ABSENT = "Not allowed to load local resource: "        # so WebKit calls a file that is not there
_REJECTED = "Unhandled Promise Rejection: "
_THROWN = re.compile(rf"(?:{_REJECTED})?\w*(?:Error|Exception)\b|{_REJECTED}|Refused to |Did not parse ")


def _faults(told: dict, page: str, root: Path, origins: list[str]) -> tuple[list[str], list[str]]:
    """(what is wrong with the page, the addresses koda has kept it from, which is no fault of the page), from what the page, the network and WebKit's console say. A console that is not passed on is None. origins: see _rules()."""
    said, heard, answers = told.get("said") or [], told.get("heard"), told.get("answers") or {}
    blocked, missing, thrown = dict.fromkeys(told.get("blocked") or []), {}, []
    refusals = [row.split(" ", 2) for row in told.get("refused") or [] if not row.endswith("/favicon.ico")]         # WebKit asks for it, for a page that plays a sound
    refused, answered = {address for *_, address in refusals}, [f"the server answered {status}: {'' if how == 'GET' else how + ' '}{address}" for status, how, address in refusals]

    def absent(address: str, why: str = "", media: bool = False) -> None:
        status, kind = answers.get(address) or (0, "")
        if address in blocked or address in refused:       # is named as such
            return
        if address.startswith("file:"):
            path = Path(unquote(urlparse(address).path))
            if path.is_file():
                if not path.resolve().is_relative_to(root):
                    blocked[address] = None
                    return
                why = "the file is there, but it cannot be read as a picture or a sound. Look at its content" if media else f"the file is there. {_AS_FILE}"         # a page that is a file may load the one kind and not the other
        elif status:
            came = f"the server sent it as content-type {kind or '(none)'}"
            why = f"{came}. It cannot be read as a picture or a sound" if media else why or came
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
        if kind in ("resource", "media"):
            absent(text, media=kind == "media")
        elif kind in ("script", "style"):
            own = Path(unquote(urlparse(text).path)) if text.startswith("file:") else None
            if own and (kind == "script" or not own.is_file()) or text in blocked or text in refused:
                absent(text)
            elif heard is None or not (blocked or missing or thrown or refused):       # else the reason is among them
                imports.append(f"{text or 'the page'}: what its {'script imports' if kind == 'script' else 'style takes in with @import'} was not loaded" + (". A blocked address may be the reason" if blocked else f". {_AS_FILE}" if page.startswith("file:") and kind == "script" else ""))
    nameless = "a script error came up, but its place cannot be known (" + ("the page is opened as a file. Serve it from a server and render it again, and the place shows" if page.startswith("file:") else "it is in an iframe, or the script comes from another address") + ")"
    errors = [nameless if text.startswith(_MASKED) else text for kind, text in said if kind == "error" and not (thrown and text.startswith(_MASKED))]
    errors = [text + (" (a blocked address may be the reason)" if blocked and "module script failed" in text else "") for text in errors + thrown]
    first = int(bool(refusals) and refusals[0][2] == next(iter(answers), ""))         # the page itself
    return [*answered[:first], *errors, *answered[first:], *(f"not loaded: {address}" + (f" ({why})" if why else "") for address, why in missing.items()), *imports], list(blocked)


def shoot(url: str, root: Path, viewport: tuple[int, int], full_page: bool, script: str = "", *, init: str, measure: str, boxes: str, tallest: int, patience_s: float, settle_s: float, moving_s: float, running: list | None = None, servers: tuple[str, ...] = ()) -> Shot:
    """servers: origins the page may ask beside its own. ConnectionError when the page did not open, Hung when it stands still in a loop, RuntimeError when there was nothing to open it with."""
    folder, running, origin = Path(tempfile.mkdtemp(prefix="koda-page-")), running if running is not None else [], _origin(url)
    origins = [origin, *servers]
    try:
        job = {
            "url": quote(url, safe="%:/?#[]@!$&'()*+,;=~"), "file": not origin, "lenient": False, "root": root.as_uri() + "/", "folder": str(folder), "png": str(folder / "page.png"), "width": viewport[0], "height": viewport[1], "full": full_page, "tallest": tallest,
            "patience": patience_s, "settle": settle_s, "moving": moving_s, "origins": [o for o in origins if o], "init": init + _GUARD, "still": STILL, "hook": _HOOK, "measure": measure, "boxes": boxes, "script": script, "rules": _rules(origins)}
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
        at = (played or {}).pop("at", "") or told["at"]
        return Shot(png, told.get("boxes") or [], errors, blocked, bool(told.get("capped")), kind, played=played or ({"error": f"did not end within {patience_s:.0f} seconds"} if script else None),
                    at="" if _same(at, job["url"]) else at, apps=told.get("apps") or [], saved=told.get("saved") or "")
    finally:
        shutil.rmtree(folder, ignore_errors=True)
        for old in folder.parent.glob("koda-page-*"):       # a process of WebKit can write on for a moment after a render that was stopped
            with suppress(OSError):
                if old.stat().st_mtime < time.time() - 600:
                    shutil.rmtree(old, ignore_errors=True)
