#!/usr/bin/env python3
"""nomorelagspikes.py - No More Lag Spikes, the Python side.

The browser counter (src/no-more-lag-spikes.js) logs every second your app froze or stuttered. This module keeps those
spikes, checks what the Python side was doing at that moment, and says what to fix:

  - watch(): a sampler thread that looks at every Python thread of this process every ~10 ms and keeps the last ~60 s
    (thread, file, function, line). When a spike arrives, the Python functions that were busy during its second are
    attached to it, ranked by time (idle waits such as accept, select, sleep and Condition.wait are left out).
  - process_snapshot(): the busiest processes of the machine (CPU, memory) when a spike arrives, attached to it.
  - the analysis: the same rules as src/analyze.js (test/test_nmls.py checks the two agree), with the kinds of cause
    `python` (a named function, with advice from what it calls: JSON, database, HTTP, regex, images, data) and
    `other-process` (another program used most of the CPU).

Standard library only (psutil is used when installed, for Windows and Linux process CPU).

Use it as a library:
    import nomorelagspikes as nmls
    app.wsgi_app = nmls.WSGIMiddleware(app.wsgi_app)        # Flask/Django/any WSGI: POST/GET /fps, Python watched
    app.add_middleware(nmls.ASGIMiddleware)                  # FastAPI/Starlette/any ASGI
    # or by hand:
    w = nmls.watch()                                         # start the Python sampler
    store = nmls.Store("fps-data", watcher=w)                # drops.jsonl and minutes.jsonl, rotated to .old at 2 MB
    store.save(request_json)                                 # what the browser POSTs; returns what was found per spike
    h = store.history(hours=24)                              # {minutes, drops, sources, kinds, summary, hours}

or from the command line:
    python3 nomorelagspikes.py history.json         # a JSON file with {drops, minutes}, or a folder kept by Store
    python3 nomorelagspikes.py history.json --json  # the analysis as JSON
    python3 nomorelagspikes.py --serve 8765         # a reference server: POST /fps, GET /fps, GET /system, the examples
"""
import io
import json
import linecache
import math
import os
import re
import sys
import sysconfig
import threading
import time

__version__ = "0.3.0"

DRAWING = "drawing the page"
BACKGROUND = "the window was not in front (slowed by the system)"
OTHER = "another program: "
DOM_BIG = 5000
ANIM_BIG = 0.5
FRAME_MS = 17
PY_MIN = 50          # ms: a Python function busy at least this long in the spike's second can be its cause
PY_SHARE = 0.6       # ... when it was busy for at least 60% of the time the page's own top script ran (the page waited on it)
OTHER_CPU = 80       # % of one core: another program this busy, the busiest of the machine, and no page script over 100 ms
BUSY_SCRIPT = 100
MAX_ROWS = 500
ROTATE = 2 * 1024 * 1024
RECENT_S = 15        # a spike reported within this many seconds gets the machine's busiest processes attached

FIX = {
    "background": "Not a stutter: the browser slows windows that are not in front. Nothing to fix; counted apart so the real sources stand out.",
    "hidden-canvas": "A canvas is kept at full size and drawn while it is not seen: {canvas}. Stop its loop while it is covered, off screen or hidden, give its memory back (canvas.width = canvas.height = 1 until it is shown again), and cap devicePixelRatio at 1.5. The page held {canvas_mb} MB of canvases.",
    "rendering": "Drawing, not a script: fewer layers, smaller blurs and shadows, no huge transformed or animated areas; content-visibility: auto on off-screen sections.",
    "large-animation": "Animations cover most of the screen: animate transform and opacity only, shrink the animated area, avoid animating filter, blur or box-shadow, pause animations that are off screen.",
    "layout-animation": "An animation on {anim} changes layout properties, so the browser lays the page out again on every frame. Animate transform (translate, scale) and opacity instead of width, height, top, left or margin; for size changes use transform: scale or the FLIP technique.",
    "dom-size": "The page holds {dom} elements: render long lists virtually (only the rows on screen), use content-visibility: auto, remove hidden nodes instead of hiding them.",
    "layout-thrash": "Layout thrash: the script reads sizes (offsetHeight, getBoundingClientRect, getComputedStyle) right after changing styles, so the browser lays the page out again each time. Read everything first, then write; keep your own numbers; use ResizeObserver for sizes.",
    "json-parse": "Parsing a large JSON on the main thread: fetch smaller pages, parse it in a Web Worker, or stream it.",
    "canvas-loop": "A drawing loop: draw only what changed, cap devicePixelRatio (2 is plenty), keep each frame under about 8 ms, stop the loop while hidden or idle, or move it to an OffscreenCanvas in a worker.",
    "loading": "Loading work on the main thread: split it into chunks, or move it to a Web Worker.",
    "opening": "Happens while a view opens: show its frame first, then fill it in chunks (requestIdleCallback or scheduler.yield).",
    "long-script": "A script that holds the page: split it into smaller steps (await scheduler.yield() or setTimeout between chunks), or do less at once.",
    "python": "Python code held the server while the page waited for it: move it off the request path (a background thread, a job queue such as RQ or Celery, asyncio.to_thread), cache its result, or make it do less per call.",
    "other-process": "Another program ({proc}) was using most of the CPU at that moment, so the page could not draw in time. Nothing to fix in the page: pause or close that program, lower its priority, or find out why it is busy.",
}

# Advice for a Python cause, from what the busy function was calling.
PY_FIX = {
    "db": "A database call held the server while the page waited: add an index for that query, fetch fewer rows and columns, cache the result, or run it in a background job.",
    "http": "Python waited on another server inside the request: call it from a background worker, cache its answer, and set a short timeout.",
    "json": "Python spent the time encoding or parsing JSON while the page waited: cache the result, send less (paginate, only the fields shown), or use a faster encoder such as orjson.",
    "re": "Regular expressions on large text held the server: compile the pattern once, anchor it, avoid nested quantifiers, or run it ahead of time and keep the result.",
    "image": "Image work held the server while the page waited: resize or convert in a background worker or job queue, and cache the output.",
    "data": "Number crunching held the server while the page waited: precompute it, cache it, or run it in a worker process (multiprocessing, a job queue).",
}

_LAYOUT_NAME = re.compile(r"layout|reflow|measure|getBoundingClientRect|offset(Height|Width|Top|Left)", re.I)
_JSON_NAME = re.compile(r"json|parse|deserial", re.I)
_CANVAS_NAME = re.compile(r"three|webgl|gl\b|canvas|draw|render|paint|pixi|babylon|particle|requestAnimationFrame", re.I)
_LOAD_NAME = re.compile(r"fetch|xhr|load|response", re.I)
_PY_NAME = re.compile(r"\.py(\s|:|$)")


def _num(v):
    if isinstance(v, bool):
        return 1 if v else 0
    try:
        x = float(v)
    except (TypeError, ValueError):
        return 0
    return x if math.isfinite(x) else 0


def _jsround(x):
    """Math.round of JavaScript: halves go up."""
    return int(math.floor(_num(x) + 0.5))


def _view(d):
    v = d.get("view")
    if v is None or v == "":
        v = d.get("app")
    return str(v or "") or "the page"


def background(d):
    """A window not in front is slowed to about a frame a second: almost no frames, a frame of a second or more, no script."""
    if d.get("background"):
        return True
    return _num(d.get("fps")) <= 2 and _num(d.get("worst")) >= 900 and not (d.get("causes") or [])


def _busiest(procs):
    best = None
    for p in procs if isinstance(procs, list) else []:
        if isinstance(p, dict) and p.get("name") and (best is None or _num(p.get("cpu")) > _num(best.get("cpu"))):
            best = p
    return best


def _top_cause(d):
    """The cause that held the page longest: a page script or drawing; a Python function the page waited on; or another
    program that took the CPU."""
    cs = [c for c in (d.get("causes") or []) if isinstance(c, dict) and c.get("what")]
    if not cs:
        lost = max(_num(d.get("worst")), FRAME_MS)
        top = {"what": BACKGROUND if background(d) else DRAWING, "ms": lost, "layout": 0}
    else:
        top = cs[0]
        for c in cs[1:]:
            if _num(c.get("ms")) > _num(top.get("ms")):
                top = c
    if top.get("what") == BACKGROUND:
        return top
    py = None
    for p in d.get("python") if isinstance(d.get("python"), list) else []:
        if isinstance(p, dict) and p.get("what") and not p.get("steady") and (py is None or _num(p.get("ms")) > _num(py.get("ms"))):
            py = p
    if py is not None and _num(py.get("ms")) >= PY_MIN and (top.get("what") == DRAWING or _num(py.get("ms")) >= PY_SHARE * _num(top.get("ms"))):
        return {"what": str(py.get("what")), "ms": _num(py.get("ms")), "layout": 0, "python": 1, "hint": str(py.get("hint") or "")}
    b = _busiest(d.get("processes"))
    if (b is not None and not b.get("self") and not b.get("browser") and not b.get("system") and _num(b.get("cpu")) >= OTHER_CPU
            and (top.get("what") == DRAWING or _num(top.get("ms")) < BUSY_SCRIPT)):
        return {"what": OTHER + str(b.get("name")), "ms": _num(top.get("ms")), "layout": 0, "other": 1}
    return top


def _layout_anim(d):
    """'div#bar (width, left)' for the first running animation that changes layout properties, else ''."""
    for a in d.get("anims") if isinstance(d.get("anims"), list) else []:
        if isinstance(a, dict) and a.get("layout"):
            props = a.get("props") if isinstance(a.get("props"), list) else []
            return str(a.get("el") or "an element") + " (" + ", ".join(str(p) for p in props) + ")"
    return ""


HIDDEN_MB = 8


def hidden_canvas(d):
    """'div.map canvas (2880x1800, 19.8 MB, covered)' for the largest canvas of at least HIDDEN_MB that was not seen, else ''."""
    best = None
    for c in d.get("big_canvases") if isinstance(d.get("big_canvases"), list) else []:
        if (isinstance(c, dict) and c.get("seen") and c.get("seen") != "on screen" and _num(c.get("mb")) >= HIDDEN_MB
                and (best is None or _num(c.get("mb")) > _num(best.get("mb")))):
            best = c
    if best is None:
        return ""
    mb = _num(best.get("mb"))
    return "%s (%dx%d, %s MB, %s)" % (best.get("el") or "a canvas", _jsround(best.get("w")), _jsround(best.get("h")),
                                      int(mb) if mb == int(mb) else mb, best.get("seen"))


def classify(what, ctx=None):
    """What kind of cause this is, from its name and what the page held (ctx: layout, ms, dom, anim_area, anim_layout,
    opening, drops, python, other)."""
    w = str(what or "")
    c = ctx or {}
    if w == BACKGROUND:
        return "background"
    if _num(c.get("python")) > 0 or _PY_NAME.search(w):
        return "python"
    if _num(c.get("other")) > 0 or w.startswith(OTHER):
        return "other-process"
    if not w or w == DRAWING:
        if c.get("hidden_canvas"):
            return "hidden-canvas"
        if c.get("anim_layout"):
            return "layout-animation"
        if _num(c.get("anim_area")) >= ANIM_BIG:
            return "large-animation"
        if _num(c.get("dom")) >= DOM_BIG:
            return "dom-size"
        return "rendering"
    if _num(c.get("layout")) >= 20 and _num(c.get("layout")) >= 0.3 * _num(c.get("ms")):
        return "layout-thrash"
    if _LAYOUT_NAME.search(w):
        return "layout-thrash"
    if _JSON_NAME.search(w):
        return "json-parse"
    if _CANVAS_NAME.search(w):
        return "hidden-canvas" if c.get("hidden_canvas") else "canvas-loop"
    if _LOAD_NAME.search(w):
        return "loading"
    if _num(c.get("drops")) > 0 and _num(c.get("opening")) * 2 > _num(c.get("drops")):
        return "opening"
    if _num(c.get("dom")) >= DOM_BIG:
        return "dom-size"
    return "long-script"


def _fill(kind, what, ctx):
    c = ctx or {}
    text = (PY_FIX.get(str(c.get("hint") or "")) if kind == "python" else None) or FIX[kind]
    w = str(what or "")
    proc = w[len(OTHER):] if w.startswith(OTHER) else ""
    return (text.replace("{dom}", "{:,}".format(int(_num(c.get("dom")))))
            .replace("{anim}", str(c.get("anim_layout") or "an element"))
            .replace("{proc}", proc or "another program")
            .replace("{canvas}", str(c.get("hidden_canvas") or "a large canvas"))
            .replace("{canvas_mb}", str(_jsround(c.get("canvas_mb")))))


def advice(what, ctx=None):
    """What to fix for a source, in a sentence or two."""
    return _fill(classify(what, ctx), what, ctx)


def sources(drops, limit=40):
    """The drops grouped by (view, the cause that held the page longest), ranked by time lost; background last."""
    by = {}
    for d in drops or []:
        if not isinstance(d, dict):
            continue
        top = _top_cause(d)
        key = (_view(d), str(top.get("what")))
        s = by.get(key)
        if s is None:
            s = by[key] = {"view": key[0], "what": key[1], "drops": 0, "ms": 0, "layout": 0, "opening": 0, "last": 0, "worst": 0,
                           "dom": 0, "webgl": 0, "anim_area": 0, "anim_layout": "", "python": 0, "hint": "", "other": 0,
                           "hidden_canvas": "", "canvas_mb": 0}
        s["drops"] += 1
        s["ms"] += _jsround(_num(top.get("ms")) or max(_num(d.get("worst")), FRAME_MS))
        s["layout"] += _jsround(top.get("layout"))
        s["opening"] += 1 if d.get("opening") else 0
        s["last"] = max(s["last"], _num(d.get("t")))
        s["worst"] = max(s["worst"], _jsround(d.get("worst")))
        s["dom"] = max(s["dom"], _jsround(d.get("dom")))
        s["webgl"] = max(s["webgl"], _jsround(d.get("webgl")))
        s["anim_area"] = max(s["anim_area"], _num(d.get("anim_area")))
        if not s["anim_layout"]:
            s["anim_layout"] = _layout_anim(d)
        if not s["hidden_canvas"]:
            s["hidden_canvas"] = hidden_canvas(d)
        s["canvas_mb"] = max(s["canvas_mb"], _num(d.get("canvas_mb")))
        if top.get("python"):
            s["python"] += 1
            if not s["hint"]:
                s["hint"] = top.get("hint") or ""
        if top.get("other"):
            s["other"] += 1
    out = list(by.values())
    total = sum(s["ms"] for s in out if s["what"] != BACKGROUND)
    for s in out:
        s["kind"] = classify(s["what"], s)
        s["fix"] = advice(s["what"], s)
        s["share"] = 0 if s["what"] == BACKGROUND or not total else s["ms"] * 100 // total
    out.sort(key=lambda s: (s["what"] == BACKGROUND, -s["ms"], s["what"]))
    return out[:limit]


def kinds(drops):
    """The same drops grouped by kind of cause (layout thrash, Python, drawing loop, ...), ranked by time lost."""
    by = {}
    for s in sources(drops, 10 ** 9):
        k = by.get(s["kind"])
        if k is None:
            k = by[s["kind"]] = {"kind": s["kind"], "drops": 0, "ms": 0, "sources": 0, "fix": _fill(s["kind"], s["what"], s)}
        k["drops"] += s["drops"]
        k["ms"] += s["ms"]
        k["sources"] += 1
    return sorted(by.values(), key=lambda k: (k["kind"] == "background", -k["ms"], k["kind"]))


def summary(drops, minutes=None):
    drops = [d for d in (drops or []) if isinstance(d, dict)]
    minutes = [m for m in (minutes or []) if isinstance(m, dict)]
    real = [d for d in drops if not background(d)]
    secs = sum(m.get("n") or 60 for m in minutes)
    avg = None
    if secs:
        avg = _jsround(sum(_num(m.get("avg")) * (m.get("n") or 60) for m in minutes) / secs * 10) / 10
    return {
        "drops": len(real),
        "background": len(drops) - len(real),
        "lost_ms": sum(s["ms"] for s in sources(real, 10 ** 9)),
        "worst_ms": max([_jsround(d.get("worst")) for d in real] or [0]),
        "opening": sum(1 for d in real if d.get("opening")),
        "red_seconds": sum(_num(m.get("red")) for m in minutes),
        "avg_fps": avg,
    }


def _fmt_ms(ms):
    if ms >= 60000:
        return "%.1f min" % (ms / 60000)
    if ms >= 1000:
        return "%.1f s" % (ms / 1000)
    return "%d ms" % ms


def report(history, limit=10):
    """A plain-text report."""
    h = history or {}
    drops = h.get("drops") or []
    s = summary(drops, h.get("minutes"))
    lines = ["%d stutters, %s lost, worst frame %s%s%s%s" % (
        s["drops"], _fmt_ms(s["lost_ms"]), _fmt_ms(s["worst_ms"]),
        ", %d while a view opened" % s["opening"] if s["opening"] else "",
        " (%d background seconds set apart)" % s["background"] if s["background"] else "",
        ", %s fps on average" % s["avg_fps"] if s["avg_fps"] is not None else "")]
    for i, x in enumerate(sources(drops, limit)):
        lines.append("")
        lines.append("%d. %s  [%s]  %s in %d %s%s - %s" % (
            i + 1, x["what"], x["kind"], _fmt_ms(x["ms"]), x["drops"], "drop" if x["drops"] == 1 else "drops", " (%d%%)" % x["share"] if x["share"] else "", x["view"]))
        lines.append("   " + x["fix"])
    return "\n".join(lines)


# ---- the Python sampler: what this process's threads were doing, the last minute ----

_IDLE_FRAMES = {
    ("threading.py", "wait"), ("threading.py", "_wait_for_tstate_lock"), ("threading.py", "join"),
    ("selectors.py", "select"), ("socket.py", "accept"), ("socketserver.py", "serve_forever"),
    ("queue.py", "get"), ("thread.py", "_worker"), ("connection.py", "wait"), ("base_events.py", "run_forever"),
    ("unix_events.py", "_do_waitpid"),
}
_IDLE_LINE = re.compile(r"\bsleep\(|\.wait\(|\.accept\(|\bselect\(|\.poll\(|serve_forever\(|run_forever\(|\binput\(|\bwaitpid\(")
_HINTS = [
    ("db", re.compile(r"sqlite3|psycopg|pymysql|mysql|sqlalchemy|django/db|pymongo|asyncpg|redis|\.execute\(|executemany|cursor|\bquery", re.I)),
    ("http", re.compile(r"requests/|urllib|http/client|httpx|aiohttp|urlopen|requests\.(get|post|put|delete|request)\(", re.I)),
    ("json", re.compile(r"json", re.I)),
    ("re", re.compile(r"/re/|/sre_|\bregex\b|\bre\.(sub|match|search|findall|finditer|split|compile)\(|\.(sub|findall|finditer)\(")),
    ("image", re.compile(r"PIL/|\bcv2\b|imageio|skimage|Image\.|\.thumbnail\(|\.resize\(", re.I)),
    ("data", re.compile(r"numpy|pandas|scipy|polars|\bnp\.|\bpd\.", re.I)),
]


def _lib_dirs():
    dirs = set()
    for k in ("stdlib", "platstdlib", "purelib", "platlib"):
        try:
            p = sysconfig.get_paths().get(k)
        except Exception:  # noqa: BLE001 - unusual installs
            p = None
        if p:
            dirs.add(os.path.realpath(p))
    return tuple(sorted(dirs, key=len, reverse=True))


_LIBS = _lib_dirs()
_HERE = os.path.realpath(__file__)


def _is_lib(path):
    if not path or path.startswith("<"):
        return path not in ("<stdin>", "<string>")
    rp = os.path.realpath(path)
    if rp == _HERE:
        return False
    return rp.startswith(_LIBS) or "site-packages" in rp or "dist-packages" in rp


class Watcher:
    """Samples every thread of this process (sys._current_frames) every `interval` seconds and keeps the last `keep`
    seconds of the busy ones: thread name and the innermost `depth` frames. Idle waits are not kept."""

    def __init__(self, interval=0.01, keep=60.0, depth=12):
        self.interval = float(interval)
        self.keep = float(keep)
        self.depth = int(depth)
        self.started = None
        self._ring = []
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread = None
        self._names = {}          # stack -> (what, file, fn, line, hint), cached

    @property
    def running(self):
        return bool(self._thread and self._thread.is_alive())

    def start(self):
        if self.running:
            return self
        self._stop.clear()
        self.started = time.time()
        self._thread = threading.Thread(target=self._run, name="nomorelagspikes-watch", daemon=True)
        self._thread.start()
        return self

    def stop(self):
        self._stop.set()
        if self._thread:
            self._thread.join(1)
        self._thread = None

    def covers(self, t):
        """True when the sampler was running at time t (seconds, time.time())."""
        return self.started is not None and t >= self.started - 0.05

    @staticmethod
    def _idle(f):
        co = f.f_code
        if (os.path.basename(co.co_filename), co.co_name) in _IDLE_FRAMES:
            return True
        return bool(_IDLE_LINE.search(linecache.getline(co.co_filename, f.f_lineno)))

    def _sample(self, me):
        names = {t.ident: t.name for t in threading.enumerate()}
        out = []
        for ident, f in sys._current_frames().items():
            if ident == me or self._idle(f):
                continue
            stack = []
            while f is not None and len(stack) < self.depth:
                stack.append((f.f_code.co_filename, f.f_code.co_name, f.f_lineno))
                f = f.f_back
            out.append((names.get(ident, str(ident)), tuple(stack)))
        return out

    def _run(self):
        me = threading.get_ident()
        last = time.time()
        while not self._stop.is_set():
            t = time.time()
            dt = min(t - last, 0.2)       # a sample held back (the GIL, a long C call) is credited the gap, up to 200 ms
            last = t
            try:
                busy = self._sample(me)
            except Exception:  # noqa: BLE001 - never let the sampler break the host
                busy = []
            with self._lock:
                if busy:
                    self._ring.append((t, dt, busy))
                cut = t - self.keep
                if self._ring and self._ring[0][0] < cut:
                    i = 0
                    while i < len(self._ring) and self._ring[i][0] < cut:
                        i += 1
                    del self._ring[:i]
            self._stop.wait(self.interval)

    def _name(self, stack):
        got = self._names.get(stack)
        if got is not None:
            return got
        app = next((i for i, fr in enumerate(stack) if not _is_lib(fr[0])), 0)
        file, fn, line = stack[app]
        text = " ".join("%s %s" % (fr[0].replace(os.sep, "/"), fr[1]) for fr in stack[:app + 1])
        text += " " + linecache.getline(file, line).strip()
        hint = next((h for h, rx in _HINTS if rx.search(text)), "")
        got = ("%s %s" % (os.path.basename(file), fn), file, fn, line, hint)
        if len(self._names) > 20000:
            self._names.clear()
        self._names[stack] = got
        return got

    def busy(self, start, end, limit=5):
        """The Python functions busy between start and end (time.time() seconds), the busiest first:
        [{what, ms, samples, thread, file, fn, line, hint, steady, stack}]. A function busy nearly all of the 10 s
        before as well is marked steady: background work, not this spike's cause."""
        with self._lock:
            rows = [r for r in self._ring if start - 10 <= r[0] <= end]
        by, before = {}, {}
        for t, dt, threads in rows:
            for thread, stack in threads:
                what, file, fn, line, hint = self._name(stack)
                if t < start:
                    before[what] = before.get(what, 0) + dt
                    continue
                e = by.get(what)
                if e is None:
                    e = by[what] = {"what": what, "ms": 0.0, "samples": 0, "thread": thread, "file": file, "fn": fn, "line": line,
                                    "hints": {}, "stack": ["%s:%d %s" % (os.path.basename(a), c, b) for a, b, c in stack[:6]]}
                e["ms"] += dt * 1000
                e["samples"] += 1
                e["hints"][hint] = e["hints"].get(hint, 0) + 1
        window = max(0.001, end - start) * 1000
        prior = min(10.0, max(0.0, start - (self.started or start)))
        out = []
        for e in by.values():
            hs = {h: n for h, n in e.pop("hints").items() if h}
            order = [h for h, _ in _HINTS]
            e["hint"] = max(hs, key=lambda h: (hs[h], -order.index(h))) if hs else ""
            e["ms"] = int(min(e["ms"], window) + 0.5)
            e["steady"] = prior >= 5 and before.get(e["what"], 0) >= 0.8 * prior
            out.append(e)
        out.sort(key=lambda e: (-e["ms"], e["what"]))
        return out[:limit]


_WATCHER = None
_WATCH_LOCK = threading.Lock()


def watch(interval=0.01, keep=60.0):
    """Start (once) and return the process-wide Python sampler."""
    global _WATCHER
    with _WATCH_LOCK:
        if _WATCHER is None or not _WATCHER.running:
            _WATCHER = Watcher(interval, keep).start()
        return _WATCHER


# ---- the machine's busiest processes, at the moment of a spike ----

_BROWSER = re.compile(r"chrom|safari|firefox|msedge|\bedge\b|electron|webkit|opera|brave|vivaldi|headless_shell", re.I)
_SYSTEM = re.compile(r"^(kernel_task|WindowServer|dwm\.exe|csrss\.exe|Xorg|Xwayland|gnome-shell|kwin\w*|System|Registry|"
                     r"Memory Compression|launchd|systemd|kworker.*)$", re.I)
_IDLE_PROC = re.compile(r"^(idle|System Idle Process|_Total|swapper.*)$", re.I)
_SNAP = {"at": 0.0, "rows": None}


def _procs_psutil():
    import psutil  # optional
    ps = list(psutil.process_iter(["pid", "name"]))
    for p in ps:
        try:
            p.cpu_percent(None)
        except Exception:  # noqa: BLE001
            pass
    time.sleep(0.25)
    out = []
    for p in ps:
        try:
            out.append((p.info["pid"], p.info["name"] or "", p.cpu_percent(None), p.memory_info().rss))
        except Exception:  # noqa: BLE001 - gone or not ours to read
            continue
    return out


def _procs_linux():
    tck = os.sysconf("SC_CLK_TCK")
    page = os.sysconf("SC_PAGE_SIZE")

    def read():
        r = {}
        for pid in os.listdir("/proc"):
            if not pid.isdigit():
                continue
            try:
                with open("/proc/%s/stat" % pid) as fh:
                    st = fh.read()
                name = st[st.index("(") + 1:st.rindex(")")]
                f = st[st.rindex(")") + 2:].split()
                r[int(pid)] = (name, int(f[11]) + int(f[12]), int(f[21]) * page)
            except (OSError, ValueError, IndexError):
                continue
        return r
    a, t0 = read(), time.time()
    time.sleep(0.25)
    b, t1 = read(), time.time()
    out = []
    for pid, (name, ticks, rss) in b.items():
        if pid in a:
            out.append((pid, name, 100.0 * (ticks - a[pid][1]) / tck / max(0.01, t1 - t0), rss))
    return out


def _procs_ps():
    import subprocess
    txt = subprocess.run(["ps", "-axo", "pid=,rss=,%cpu=,comm="], capture_output=True, text=True, timeout=5).stdout
    out = []
    for line in txt.splitlines():
        parts = line.split(None, 3)
        if len(parts) < 4:
            continue
        try:
            out.append((int(parts[0]), os.path.basename(parts[3].strip()) or parts[3].strip(), float(parts[2]), int(parts[1]) * 1024))
        except ValueError:
            continue
    return out


def _procs_windows():
    import csv
    import io
    import subprocess
    try:
        txt = subprocess.run(["wmic", "path", "Win32_PerfFormattedData_PerfProc_Process", "get",
                              "IDProcess,Name,PercentProcessorTime,WorkingSet", "/format:csv"],
                             capture_output=True, text=True, timeout=8).stdout
        rows = [r for r in csv.DictReader(io.StringIO(txt.strip())) if r.get("Name")]
        if rows:
            return [(int(r["IDProcess"]), re.sub(r"#\d+$", "", r["Name"]), float(r["PercentProcessorTime"] or 0), int(r["WorkingSet"] or 0))
                    for r in rows]
    except (OSError, ValueError, KeyError, subprocess.SubprocessError):
        pass
    txt = subprocess.run(["tasklist", "/fo", "csv", "/nh"], capture_output=True, text=True, timeout=8).stdout   # memory only
    out = []
    for r in csv.reader(io.StringIO(txt)):
        try:
            out.append((int(r[1]), r[0], 0.0, int(re.sub(r"\D", "", r[4]) or 0) * 1024))
        except (IndexError, ValueError):
            continue
    return out


def process_snapshot(top=5, max_age=1.0):
    """The busiest processes of the machine now: [{name, pid, cpu, mem, self, browser, system}], cpu in % of one core
    (can pass 100 on several cores), mem in bytes. psutil when installed; else /proc (Linux), ps (macOS, BSD),
    wmic or tasklist (Windows, tasklist has no CPU). [] when none of these answer."""
    now = time.time()
    if _SNAP["rows"] is not None and now - _SNAP["at"] < max_age:
        return [dict(p) for p in _SNAP["rows"][:top]]
    raw = []
    try:
        try:
            raw = _procs_psutil()
        except ImportError:
            if sys.platform.startswith("linux") and os.path.isdir("/proc"):
                raw = _procs_linux()
            elif os.name == "nt":
                raw = _procs_windows()
            else:
                raw = _procs_ps()
    except Exception:  # noqa: BLE001 - best effort
        raw = []
    me = os.getpid()
    rows = []
    for pid, name, cpu, mem in raw:
        name = str(name or "")[:80]
        if not name or _IDLE_PROC.match(name):
            continue
        rows.append({"name": name, "pid": int(pid), "cpu": round(float(cpu), 1), "mem": int(mem), "self": pid == me,
                     "browser": bool(_BROWSER.search(name)), "system": bool(_SYSTEM.match(name))})
    rows.sort(key=lambda p: (-p["cpu"], -p["mem"]))
    _SNAP["at"], _SNAP["rows"] = time.time(), rows[:20]
    return [dict(p) for p in rows[:top]]


# ---- the browser's graphics memory ----
# A page's canvases, layers and video frames live in the browser's GPU process, not in the page: the page's own JS memory
# stays small while that process grows. On macOS `footprint` reads what it really holds (its "owned physical footprint",
# graphics included); elsewhere the process's resident memory is the closest number.
_GPU_CMD = re.compile(r"--type=gpu-process|\bGPU Process\b|Helper \(GPU\)|\bgpu-process\b", re.I)
_FOOTPRINT = re.compile(r"Footprint:\s*([\d.]+)\s*(KB|MB|GB)", re.I)
_GPU = {"at": 0.0, "row": None}


def parse_footprint(text):
    """MB from the text of macOS `footprint -p <pid>` ("Footprint: 6739 MB", "16 GB"), or None."""
    m = _FOOTPRINT.search(str(text or ""))
    if not m:
        return None
    v, unit = float(m.group(1)), m.group(2).upper()
    return int(round(v * 1024 if unit == "GB" else v / 1024 if unit == "KB" else v))


def _gpu_procs():
    """[(pid, name, rss bytes)] of the browsers' GPU processes (Chrome, Edge, Brave, Electron apps), from ps or tasklist."""
    import subprocess
    out = []
    try:
        if os.name == "nt":
            txt = subprocess.run(["wmic", "process", "where", "CommandLine like '%--type=gpu-process%'", "get",
                                  "ProcessId,Name,WorkingSetSize", "/format:csv"], capture_output=True, text=True, timeout=8).stdout
            for line in txt.splitlines()[1:]:
                parts = [x.strip() for x in line.split(",")]
                if len(parts) >= 4 and parts[2].isdigit():
                    out.append((int(parts[2]), parts[1], int(parts[3] or 0)))
        else:
            txt = subprocess.run(["ps", "-axo", "pid=,rss=,command="], capture_output=True, text=True, timeout=5).stdout
            for line in txt.splitlines():
                parts = line.split(None, 2)
                if len(parts) == 3 and _GPU_CMD.search(parts[2]):
                    name = os.path.basename(parts[2].split(" --", 1)[0].strip()) or "GPU process"
                    out.append((int(parts[0]), name[:80], int(parts[1]) * 1024))
    except (OSError, ValueError, subprocess.SubprocessError):
        return []
    return out


def gpu_memory(max_age=5.0):
    """The largest browser GPU process now: {pid, name, mb, how: "footprint" | "resident"}, or None when none is found.
    Read at most every max_age seconds."""
    now = time.time()
    if now - _GPU["at"] < max_age:
        return dict(_GPU["row"]) if _GPU["row"] else None
    _GPU["at"] = now
    rows = _gpu_procs()
    if not rows:
        _GPU["row"] = None
        return None
    pid, name, rss = max(rows, key=lambda r: r[2])
    row = {"pid": pid, "name": name, "mb": int(rss / 1048576), "how": "resident"}
    if sys.platform == "darwin" and os.path.exists("/usr/bin/footprint"):
        import subprocess
        try:
            mb = parse_footprint(subprocess.run(["/usr/bin/footprint", "-p", str(pid)], capture_output=True, text=True,
                                                timeout=20).stdout)
            if mb is not None:
                row.update(mb=mb, how="footprint")
        except (OSError, subprocess.SubprocessError):
            pass
    _GPU["row"] = row
    return dict(row)


def graphics(drops):
    """How the browser's graphics memory moved over the drops that carry it: {first, last, max, climb} in MB, or None.
    A climb of a gigabyte or more while the page stays open is a leak of canvases, layers or textures."""
    xs = [(_num(d.get("t")), _num((d.get("gpu") or {}).get("mb"))) for d in drops or []
          if isinstance(d, dict) and isinstance(d.get("gpu"), dict) and _num(d["gpu"].get("mb")) > 0]
    if not xs:
        return None
    xs.sort()
    first, last, top = xs[0][1], xs[-1][1], max(v for _, v in xs)
    return {"first": int(first), "last": int(last), "max": int(top), "climb": int(last - first)}


def attach(drops, body=None, received_ms=None, watcher=None, processes=True):
    """Add to each drop what the server saw at that moment: `python` (the busy Python functions of its second, from the
    watcher) and, for spikes reported within RECENT_S seconds, `processes` (the busiest processes now) and `ps_after`
    (ms between the spike and the snapshot). The browser's clock is mapped onto this one with the report's
    `origin` + `perf` (performance.timeOrigin + performance.now() when sent) or `now` (Date.now()), and the time the
    report arrived. Returns [{t, python, processes, ps_after}] for the drops that got something."""
    b = body if isinstance(body, dict) else {}
    received_ms = received_ms or time.time() * 1000
    origin, perf, now = _num(b.get("origin")), _num(b.get("perf")), _num(b.get("now"))
    sent = origin + perf if origin > 0 and perf > 0 else now if now > 0 else 0
    offset = received_ms - sent if sent else 0
    spikes, recent = [], []
    for d in drops:
        bt = origin + _num(d.get("pt")) if origin > 0 and _num(d.get("pt")) > 0 else _num(d.get("t"))
        end = (bt + offset) / 1000.0
        span = (_num(d.get("span")) or 1000) / 1000.0
        got = {}
        if watcher is not None and watcher.covers(end - span):
            d["python"] = got["python"] = watcher.busy(end - span - 0.15, end + 0.15)
        if processes and abs(received_ms / 1000.0 - end) < RECENT_S:
            recent.append((d, got, end))
        if got:
            spikes.append((d, got))
    if recent:
        snap = process_snapshot(5)
        gpu = gpu_memory()
        taken = time.time()
        for d, got, end in recent:
            if gpu:
                d["gpu"] = got["gpu"] = dict(gpu)
            d["processes"] = got["processes"] = [dict(p) for p in snap]
            d["ps_after"] = got["ps_after"] = int(max(0, taken - end) * 1000)
            if not any(x is got for _, x in spikes):
                spikes.append((d, got))
    return [dict({"t": d.get("t")}, **got) for d, got in spikes]


# ---- keeping what the browser reports ----

def _txt(v, n=200):
    return " ".join(str(v or "").split())[:n]


def _clamp(v, lo, hi):
    return max(lo, min(hi, _num(v)))


def _clean_list(v, n):
    return [x for x in v[:n] if isinstance(x, dict)] if isinstance(v, list) else []


def clean_drop(d):
    """A drop as sent by no-more-lag-spikes.js, with every field checked and bounded (the body comes from a browser)."""
    if not isinstance(d, dict):
        return None
    causes = []
    for c in (d.get("causes") or [])[:6]:
        if isinstance(c, dict) and c.get("what"):
            x = {"what": _txt(c.get("what"), 160), "ms": int(_clamp(c.get("ms"), 0, 600000))}
            if c.get("layout"):
                x["layout"] = int(_clamp(c.get("layout"), 0, 600000))
            if c.get("kind"):
                x["kind"] = _txt(c.get("kind"), 40)
            causes.append(x)
    out = {"t": _clamp(d.get("t"), 0, 4e12), "fps": int(_clamp(d.get("fps"), 0, 999)), "worst": int(_clamp(d.get("worst"), 0, 600000)),
           "view": _txt(d.get("view") if d.get("view") is not None else d.get("app"), 80), "page": _txt(d.get("page"), 200),
           "opening": bool(d.get("opening")), "causes": causes, "dom": int(_clamp(d.get("dom"), 0, 1e7)),
           "frames": int(_clamp(d.get("frames"), 0, 1e4)), "canvases": int(_clamp(d.get("canvases"), 0, 1e4)),
           "webgl": int(_clamp(d.get("webgl"), 0, 1e4)), "animations": int(_clamp(d.get("animations"), 0, 1e6)),
           "anim_area": round(_clamp(d.get("anim_area"), 0, 1), 2), "heap_mb": int(_clamp(d.get("heap_mb"), 0, 1e6)),
           "resizing": bool(d.get("resizing"))}
    if d.get("pt") is not None:
        out["pt"] = round(_clamp(d.get("pt"), 0, 1e12), 1)
    if d.get("span") is not None:
        out["span"] = int(_clamp(d.get("span"), 0, 60000))
    anims = [{"el": _txt(a.get("el"), 80), "props": [_txt(p, 40) for p in (a.get("props") if isinstance(a.get("props"), list) else [])[:8]],
              "ms": int(_clamp(a.get("ms"), -1, 1e7)), "layout": bool(a.get("layout")), "cost": _txt(a.get("cost"), 12)}
             for a in _clean_list(d.get("anims"), 5)]
    if anims or "anims" in d:
        out["anims"] = anims
    py = [{"what": _txt(p.get("what"), 160), "ms": int(_clamp(p.get("ms"), 0, 600000)), "samples": int(_clamp(p.get("samples"), 0, 1e6)),
           "thread": _txt(p.get("thread"), 80), "fn": _txt(p.get("fn"), 80), "line": int(_clamp(p.get("line"), 0, 1e7)),
           "hint": _txt(p.get("hint"), 12), "steady": bool(p.get("steady")),
           "stack": [_txt(s, 160) for s in (p.get("stack") if isinstance(p.get("stack"), list) else [])[:6]]}
          for p in _clean_list(d.get("python"), 5) if p.get("what")]
    if py or "python" in d:
        out["python"] = py
    procs = [{"name": _txt(p.get("name"), 80), "pid": int(_clamp(p.get("pid"), 0, 1e9)), "cpu": round(_clamp(p.get("cpu"), 0, 1e5), 1),
              "mem": int(_clamp(p.get("mem"), 0, 1e15)), "self": bool(p.get("self")), "browser": bool(p.get("browser")),
              "system": bool(p.get("system"))}
             for p in _clean_list(d.get("processes"), 5) if p.get("name")]
    if procs or "processes" in d:
        out["processes"] = procs
    if d.get("canvas_mb") is not None:
        out["canvas_mb"] = round(_clamp(d.get("canvas_mb"), 0, 1e7), 1)
    big = [{"el": _txt(c.get("el"), 80), "w": int(_clamp(c.get("w"), 0, 1e6)), "h": int(_clamp(c.get("h"), 0, 1e6)),
            "mb": round(_clamp(c.get("mb"), 0, 1e7), 1), "seen": _txt(c.get("seen"), 12), "webgl": bool(c.get("webgl"))}
           for c in _clean_list(d.get("big_canvases"), 5)]
    if big or "big_canvases" in d:
        out["big_canvases"] = big
    g = d.get("gpu")
    if isinstance(g, dict) and g.get("mb") is not None:
        out["gpu"] = {"pid": int(_clamp(g.get("pid"), 0, 1e9)), "name": _txt(g.get("name"), 80), "mb": int(_clamp(g.get("mb"), 0, 1e8)),
                      "how": _txt(g.get("how"), 12)}
    return out


def clean_minute(m):
    if not isinstance(m, dict):
        return None
    return {"t": _clamp(m.get("t"), 0, 4e12), "avg": round(_clamp(m.get("avg"), 0, 999), 1), "low": int(_clamp(m.get("low"), 0, 999)),
            "red": int(_clamp(m.get("red"), 0, 60))}


class Store:
    """drops.jsonl and minutes.jsonl in one folder; each moved to .old past 2 MB.
    watcher: a Watcher (see watch()) to attach the busy Python functions to each spike; processes: attach the busiest
    processes to spikes reported within RECENT_S seconds."""

    def __init__(self, folder, watcher=None, processes=True):
        self.folder = folder
        self.watcher = watcher
        self.processes = processes
        self._lock = threading.Lock()

    def _append(self, name, rows):
        if not rows:
            return
        os.makedirs(self.folder, exist_ok=True)
        p = os.path.join(self.folder, name)
        with self._lock:
            try:
                if os.path.getsize(p) > ROTATE:
                    os.replace(p, p + ".old")
            except OSError:
                pass
            with open(p, "a", encoding="utf-8") as fh:
                for r in rows:
                    fh.write(json.dumps(r, ensure_ascii=False) + "\n")

    def save(self, body, received_ms=None):
        """Keep a report from the browser: {drops: [...], minutes: [...], now, origin, perf}, at most 500 of each.
        Returns {ok, drops, minutes, spikes}: spikes is what was attached per drop (see attach())."""
        received_ms = received_ms or time.time() * 1000
        b = body if isinstance(body, dict) else {}
        drops = [x for x in (clean_drop(d) for d in (b.get("drops") or [])[:MAX_ROWS]) if x]
        mins = [x for x in (clean_minute(m) for m in (b.get("minutes") or [])[:MAX_ROWS]) if x]
        spikes = attach(drops, b, received_ms, self.watcher, self.processes) if drops else []
        self._append("drops.jsonl", drops)
        self._append("minutes.jsonl", mins)
        return {"ok": True, "drops": len(drops), "minutes": len(mins), "spikes": spikes}

    def _read(self, name, since_ms):
        out = []
        p = os.path.join(self.folder, name)
        for path in (p + ".old", p):
            try:
                with open(path, encoding="utf-8") as fh:
                    for line in fh:
                        try:
                            r = json.loads(line)
                        except ValueError:
                            continue
                        if isinstance(r, dict) and _num(r.get("t")) >= since_ms:
                            out.append(r)
            except OSError:
                continue
        out.sort(key=lambda r: _num(r.get("t")))
        return out

    def history(self, hours=24, now_ms=None):
        now_ms = now_ms or time.time() * 1000
        since = now_ms - float(hours) * 3600 * 1000
        return analyze({"drops": self._read("drops.jsonl", since)[-3000:], "minutes": self._read("minutes.jsonl", since)[-5000:],
                        "hours": hours})


def analyze(history):
    """{drops, minutes} -> the same with sources, kinds and summary added."""
    h = dict(history or {})
    drops = h.get("drops") or []
    h["sources"] = sources(drops)
    h["kinds"] = kinds(drops)
    h["summary"] = summary(drops, h.get("minutes"))
    return h


def load(path):
    """A JSON file with {drops, minutes}, or a folder kept by Store (everything in it)."""
    if os.path.isdir(path):
        st = Store(path)
        return {"drops": st._read("drops.jsonl", 0), "minutes": st._read("minutes.jsonl", 0)}
    with open(path, encoding="utf-8") as fh:
        return json.load(fh)


# ---- the machine now (for the panel's "The machine"), POSIX only ----

def system_stats(top=8):
    """{cpu, mem, memTotal, processes: [{name, cpu, mem, count}]} from `ps`, or None where there is no `ps` (Windows).
    cpu is the sum of the processes' %CPU divided by the cores (0-100); mem is the resident memory in use (0-100)."""
    import subprocess
    try:
        out = subprocess.run(["ps", "-axo", "rss=,%cpu=,comm="], capture_output=True, text=True, timeout=5).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    by = {}
    total_cpu = 0.0
    total_rss = 0
    for line in out.splitlines():
        parts = line.split(None, 2)
        if len(parts) < 3:
            continue
        try:
            rss, cpu = int(parts[0]) * 1024, float(parts[1])
        except ValueError:
            continue
        name = os.path.basename(parts[2].strip()) or parts[2].strip()
        p = by.setdefault(name, {"name": name, "cpu": 0.0, "mem": 0, "count": 0})
        p["cpu"] += cpu
        p["mem"] += rss
        p["count"] += 1
        total_cpu += cpu
        total_rss += rss
    cores = os.cpu_count() or 1
    mem_total = 0
    try:
        mem_total = os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES")
    except (ValueError, OSError, AttributeError):
        pass
    procs = sorted(by.values(), key=lambda p: (-p["cpu"], -p["mem"]))[:top]
    for p in procs:
        p["cpu"] = round(p["cpu"], 1)
    return {"cpu": round(min(100.0, total_cpu / cores), 1), "mem": round(100.0 * total_rss / mem_total, 1) if mem_total else None,
            "memTotal": mem_total or None, "processes": procs}


# ---- middleware: the report endpoint inside your own Python web app ----

def _hours(query):
    import urllib.parse
    q = urllib.parse.parse_qs(query or "")
    try:
        return max(0.1, min(24 * 30, float((q.get("hours") or ["24"])[0])))
    except ValueError:
        return 24


class WSGIMiddleware:
    """Wrap any WSGI app (Flask, Django, Bottle...): POST <path> keeps a report from the browser (with the Python
    functions and processes busy at each spike), GET <path>?hours=24 gives the analysis, GET <system_path> the machine.
    Starts the Python sampler unless watch_python=False.

        app.wsgi_app = nomorelagspikes.WSGIMiddleware(app.wsgi_app, path="/fps", folder="fps-data")
    """

    def __init__(self, app, path="/fps", folder="fps-data", store=None, watch_python=True, processes=True, system_path=None):
        self.app = app
        self.path = path
        self.system_path = system_path
        self.watcher = watch() if watch_python else None
        self.store = store or Store(folder, watcher=self.watcher, processes=processes)

    def _json(self, start_response, code, obj):
        b = json.dumps(obj).encode()
        start_response({200: "200 OK", 400: "400 Bad Request", 405: "405 Method Not Allowed"}.get(code, str(code)),
                       [("Content-Type", "application/json"), ("Content-Length", str(len(b))), ("Cache-Control", "no-store")])
        return [b]

    def __call__(self, environ, start_response):
        p = environ.get("PATH_INFO") or ""
        method = environ.get("REQUEST_METHOD", "GET")
        if p == self.path:
            received = time.time() * 1000
            if method == "POST":
                try:
                    n = min(int(environ.get("CONTENT_LENGTH") or 0), 4 * 1024 * 1024)
                    body = json.loads(environ["wsgi.input"].read(n) or b"{}")
                except (ValueError, KeyError):
                    return self._json(start_response, 400, {"error": "not JSON"})
                return self._json(start_response, 200, self.store.save(body, received))
            if method == "GET":
                return self._json(start_response, 200, self.store.history(_hours(environ.get("QUERY_STRING"))))
            return self._json(start_response, 405, {"error": "POST or GET"})
        if self.system_path and p == self.system_path:
            return self._json(start_response, 200, system_stats() or {})
        return self.app(environ, start_response)


class ASGIMiddleware:
    """Wrap any ASGI app (FastAPI, Starlette, Quart...): the same routes as WSGIMiddleware. The report is kept in a
    worker thread, off the event loop.

        app.add_middleware(nomorelagspikes.ASGIMiddleware, path="/fps", folder="fps-data")
    """

    def __init__(self, app, path="/fps", folder="fps-data", store=None, watch_python=True, processes=True, system_path=None):
        self.app = app
        self.path = path
        self.system_path = system_path
        self.watcher = watch() if watch_python else None
        self.store = store or Store(folder, watcher=self.watcher, processes=processes)

    async def __call__(self, scope, receive, send):
        p = scope.get("path") if scope.get("type") == "http" else None
        if p is None or (p != self.path and not (self.system_path and p == self.system_path)):
            return await self.app(scope, receive, send)
        import asyncio
        received = time.time() * 1000
        method = scope.get("method", "GET")
        code = 200
        if p != self.path:
            obj = await asyncio.to_thread(system_stats) or {}
        elif method == "POST":
            body = b""
            while True:
                msg = await receive()
                body += msg.get("body", b"")
                if not msg.get("more_body") or len(body) > 4 * 1024 * 1024:
                    break
            try:
                parsed = json.loads(body or b"{}")
            except ValueError:
                parsed, code, obj = None, 400, {"error": "not JSON"}
            if code == 200:
                obj = await asyncio.to_thread(self.store.save, parsed, received)
        elif method == "GET":
            obj = await asyncio.to_thread(self.store.history, _hours(scope.get("query_string", b"").decode("latin-1")))
        else:
            code, obj = 405, {"error": "POST or GET"}
        b = json.dumps(obj).encode()
        await send({"type": "http.response.start", "status": code,
                    "headers": [(b"content-type", b"application/json"), (b"content-length", str(len(b)).encode()), (b"cache-control", b"no-store")]})
        await send({"type": "http.response.body", "body": b})


# ---- the demo's slow request ----

def slow_report(ms=400):
    """Demo only: what a slow request handler looks like. Builds a report and encodes it as JSON again and again for
    `ms` milliseconds, so the page that waits on it stutters and the sampler names this function."""
    end = time.perf_counter() + min(max(float(ms), 0), 3000) / 1000
    rows = [{"id": i, "name": "row %d" % i, "tags": ["a", "b", "c"], "v": i * 0.5} for i in range(2000)]
    n = 0
    while time.perf_counter() < end:
        json.dumps(rows)
        n += 1
    return {"encoded": n, "ms": ms}


# ---- a small reference server: the routes no-more-lag-spikes.js reports to, and the examples ----

def make_server(port=8765, folder="fps-data", root=None, watch_python=True, demo=True):
    """POST /fps (keep a report), GET /fps?hours=24 (the analysis), GET /system (the machine), GET /demo/slow?ms=400
    (demo: Python busy in slow_report), and the files under root. Listens on 127.0.0.1 only. Returns the server."""
    import functools
    import http.server
    import urllib.parse
    store = Store(folder, watcher=watch() if watch_python else None)
    root = root or os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

    class Handler(http.server.SimpleHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def _json(self, code, obj):
            b = json.dumps(obj).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(b)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(b)

        def do_POST(self):
            received = time.time() * 1000
            if self.path.split("?")[0] != "/fps":
                return self._json(404, {"error": "not found"})
            n = min(int(self.headers.get("Content-Length") or 0), 4 * 1024 * 1024)
            try:
                body = json.loads(self.rfile.read(n) or b"{}")
            except ValueError:
                return self._json(400, {"error": "not JSON"})
            return self._json(200, store.save(body, received))

        def do_GET(self):
            u = urllib.parse.urlsplit(self.path)
            if u.path == "/fps":
                return self._json(200, store.history(_hours(u.query)))
            if u.path == "/system":
                return self._json(200, system_stats() or {})
            if demo and u.path == "/demo/slow":
                q = urllib.parse.parse_qs(u.query)
                try:
                    ms = float((q.get("ms") or ["400"])[0])
                except ValueError:
                    ms = 400
                return self._json(200, slow_report(ms))
            return super().do_GET()

    httpd = http.server.ThreadingHTTPServer(("127.0.0.1", port), functools.partial(Handler, directory=root))
    httpd.daemon_threads = True
    httpd.store = store
    return httpd


def serve(port=8765, folder="fps-data", root=None):
    """Run the reference server until Ctrl-C (see make_server)."""
    httpd = make_server(port, folder, root)
    print("No More Lag Spikes: http://127.0.0.1:%d/examples/demo.html?server  (reports kept in %s)" % (httpd.server_address[1], os.path.abspath(folder)))
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()


def main(argv=None):
    import argparse
    ap = argparse.ArgumentParser(description="No More Lag Spikes: what froze the app, and what to fix.")
    ap.add_argument("path", nargs="?", help="a JSON file with {drops, minutes}, or a folder kept by Store")
    ap.add_argument("--serve", type=int, metavar="PORT", help="run the reference server on 127.0.0.1:PORT (0 = any free port)")
    ap.add_argument("--dir", default="fps-data", help="with --serve: the folder to keep reports in")
    ap.add_argument("--json", action="store_true", help="print the analysis as JSON")
    ap.add_argument("--top", type=int, default=10, help="how many sources to list")
    a = ap.parse_args(argv)
    if a.serve is not None:
        serve(a.serve, a.dir)
        return 0
    if not a.path:
        ap.error("give a history file or folder, or --serve PORT")
    h = load(a.path)
    if a.json:
        out = analyze(h)
        out["sources"] = out["sources"][:a.top]
        print(json.dumps({k: out[k] for k in ("summary", "sources", "kinds")}, indent=2))
    else:
        print(report(h, a.top))
    return 0


if __name__ == "__main__":
    sys.exit(main())
