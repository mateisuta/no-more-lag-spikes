# No More Lag Spikes

An add-on you add to your program. It comes with an FPS counter, and every time your app freezes or has a lag spike,
that moment is logged and everything that was running then is checked to find the cause: the page's scripts, every
Python script (function) busy at that moment, the animations playing, and the other programs using the machine. Then
it tells you what to fix.

![The counter's panel over the demo page: a Python cause, the busiest programs and a layout animation per spike](docs/screenshot.png)

A small number sits in a corner: the frames drawn in the last second. When a second counts under 57 (a smooth 60 Hz
page counts 58 to 60), the number turns red and that second is kept as a **spike** (a *drop*), with:

- **the page's scripts** that ran in the long frames (file, function, milliseconds, how much was forced layout), or
  *drawing the page* when no script did;
- **the Python functions** that were busy in that second, from a sampler in your Python server (file, function, line,
  thread, milliseconds, and what they were calling: JSON, a database, HTTP, regular expressions, images, number crunching);
- **the busiest programs** of the machine at that moment (CPU and memory, the top 5);
- **the running animations** (up to 5): the element, the animated properties, the duration, and whether they change
  layout (`width`, `height`, `top`, `left`...) or only the compositor's `transform` and `opacity`;
- **where**: the view your app was showing, and whether a view was opening;
- **what the page held**: elements, canvases, WebGL contexts, the largest animated area, JS memory;
- **the graphics memory**: every canvas's backing store (width x height x 4 bytes, counted whether it is seen or not), the
  largest canvases with their size and owner and whether they are on screen, covered, off screen or hidden; and, from the
  Python server, the browser's GPU process memory (on macOS its real footprint, graphics included, read with `footprint`;
  elsewhere its resident memory).

A canvas of 8 MB or more that keeps drawing while it is not seen gets its own cause, **hidden-canvas**, with its fix:
stop its loop while it is covered, give the memory back (`canvas.width = canvas.height = 1`), cap `devicePixelRatio`.
`graphics(drops)` in the Python module tells how the GPU process memory moved over the spikes; a climb of a gigabyte or
more while the page stays open is a leak of canvases, layers or textures. A page's own JS memory stays small while this
grows, so it is the number to watch when an app gets slower the longer it stays open.

The spikes are then grouped by cause, ranked by the time they cost, and each cause gets a concrete fix.
Seconds in which the window was not in front (the browser slows those down on purpose) are set apart, so they do not
drown the real spikes.

No dependencies, no build step, no framework.

## Install

In the page:

```html
<script src="no-more-lag-spikes.js"></script>
<script src="analyze.js"></script>  <!-- optional: the "what to fix" lines in the panel -->
<script>NoMoreLagSpikes.start({ report: '/fps' });</script>
```

Or as a module: `import NoMoreLagSpikes from './src/no-more-lag-spikes.mjs'; NoMoreLagSpikes.start();`

In your Python server (standard library only), so each spike also gets the Python functions and the busiest programs:

```python
import nomorelagspikes as nmls

app.wsgi_app = nmls.WSGIMiddleware(app.wsgi_app)     # Flask, Django, Bottle, any WSGI app
app.add_middleware(nmls.ASGIMiddleware)              # FastAPI, Starlette, any ASGI app
```

Both answer `POST /fps` (the browser's reports) and `GET /fps?hours=24` (the analysis) and start the Python sampler.
Full examples: [examples/flask_app.py](examples/flask_app.py), [examples/fastapi_app.py](examples/fastapi_app.py).

Try it: `python3 python/nomorelagspikes.py --serve 8765`, then open http://127.0.0.1:8765/examples/demo.html?server
and press the buttons. *Slow Python call* makes the server's Python spend 400 ms in `slow_report()` while the page
waits: the spike names that function and says what to do about it.

The old names still work: `FpsDoctor` (browser), `src/fps-doctor.js`, `src/fps-doctor.mjs` and `import fps_doctor`.

## The browser API

```js
NoMoreLagSpikes.start({
  target: 57,                 // a second under this many frames is a spike
  position: 'top-right',      // top-left, bottom-right, bottom-left
  panel: true,                // pressing the number opens the panel
  show: true,                 // false: measure and report, show nothing
  appName: () => router.current,          // the view your app shows now
  report: '/fps',             // POSTs {drops, minutes, page, now, origin, perf} every 30 s, or a function(batch) that may return a Promise
  reportEvery: 30000,
  reportOnDrop: true,         // also report a spike within about a second, so the server sees the machine as it was
  onUpdate: (drop) => {},     // the report's answer added Python functions and programs to a drop
  system: () => fetch('/system').then((r) => r.json()),  // optional: {cpu, mem, memTotal, processes:[{name, cpu, mem, count}]}
  onDrop: (drop) => {},       // every spike, at once
  raf: null,                  // your own requestAnimationFrame, if the app throttles the window's
  storageKey: 'no-more-lag-spikes.queue', // unsent rows wait in localStorage; '' keeps them in memory only
});

NoMoreLagSpikes.markOpen('Reports');    // a view starts opening (on the press)
NoMoreLagSpikes.markShown('Reports');   // its first content is on screen  -> ms since markOpen
NoMoreLagSpikes.markReady('Reports');   // it is fully usable              -> ms since markOpen

NoMoreLagSpikes.state();      // {fps, seconds, red, background, api, running}
NoMoreLagSpikes.drops;        // the latest first
NoMoreLagSpikes.opens;        // {name, shown, ready, at}
NoMoreLagSpikes.flush();      // send what is queued now
NoMoreLagSpikes.openPanel(); NoMoreLagSpikes.closePanel(); NoMoreLagSpikes.stop();
```

A spike looks like this (`python`, `processes` and `ps_after` are added by the Python server):

```json
{ "t": 1796045373536, "pt": 81234.5, "span": 1016, "fps": 31, "worst": 412, "view": "Reports", "opening": false, "page": "/app",
  "causes": [{ "what": "reports.js loadReport", "ms": 420, "kind": "event-listener" }],
  "python": [{ "what": "views.py build_report", "ms": 402, "samples": 38, "thread": "Thread-7 (process_request_thread)",
               "fn": "build_report", "line": 88, "hint": "json", "steady": false,
               "stack": ["encoder.py:263 iterencode", "__init__.py:235 dumps", "views.py:88 build_report"] }],
  "processes": [{ "name": "python3.13", "pid": 4120, "cpu": 98.5, "mem": 61440000, "self": true, "browser": false, "system": false },
                { "name": "Google Chrome Helper (Renderer)", "pid": 811, "cpu": 41.0, "mem": 310000000, "self": false, "browser": true, "system": false }],
  "ps_after": 640,
  "anims": [{ "el": "div#sidebar.open", "props": ["width"], "ms": 300, "layout": true, "cost": "layout" }],
  "dom": 8412, "canvases": 1, "webgl": 0, "animations": 3, "anim_area": 0.12, "heap_mb": 84, "resizing": false }
```

One row a minute is kept as well: `{t, avg, low, red}` (red = seconds under the target).

## The Python side

```python
import nomorelagspikes as nmls

w = nmls.watch()                       # the sampler: every thread, every 10 ms, the last 60 s (a daemon thread)
store = nmls.Store("fps-data", watcher=w)
answer = store.save(request_json)      # keeps the report; returns {ok, drops, minutes, spikes: [{t, python, processes, ps_after}]}
store.history(hours=24)                # {drops, minutes, sources, kinds, summary}

w.busy(start, end)                     # the Python functions busy between two time.time() values, busiest first
nmls.process_snapshot(top=5)           # the busiest programs now
nmls.system_stats()                    # the machine for the panel's "The machine" (ps: macOS, Linux)
```

**How the Python functions are found.** `watch()` starts one daemon thread that reads `sys._current_frames()` every
10 ms and keeps, for each busy thread, its name and innermost frames, for the last 60 s. Threads that are only waiting
are not kept: a socket `accept`, `select`, `sleep`, `Condition.wait`, a queue `get`, a thread pool's idle worker.
When a report arrives, the browser's clock is mapped onto the server's (the report carries `performance.timeOrigin`
and `performance.now()`, or `Date.now()`, at the moment it was sent; the server compares with the moment it arrived),
and each spike's second is looked up. The functions busy in it are ranked by time; each is named by its innermost frame
in your code (not the standard library or site-packages), and the library frames it was in give the hint (`json`, `db`,
`http`, `re`, `image`, `data`). A function that was busy nearly all of the 10 s before as well is marked `steady`
(background work) and is not taken as the cause. One sample took about 0.12 ms with ten threads on an M-series Mac, so about 1% of a core at 10 ms.

**How the programs are found.** When a report holds a spike from the last 15 s, the server takes one snapshot of the
busiest processes: `psutil` when installed; else `/proc` (Linux, CPU measured over 250 ms), `ps` (macOS: its %CPU is
averaged over the last seconds), `wmic` or `tasklist` (Windows; `tasklist` gives memory only). Each is marked `self`
(the server), `browser` or `system` (the window server and kernel). `ps_after` says how long after the spike it was
taken. Spikes report themselves about a second after they happen (`reportOnDrop`), so the snapshot is close.

## Analysis: in the browser, in Node, in Python

`src/analyze.js` and `python/nomorelagspikes.py` apply the same rules; a test checks they agree.

```js
const A = require('./src/analyze.js');      // or window.NoMoreLagSpikesAnalyze
A.sources(drops);   // [{view, what, kind, drops, ms, share, worst, fix, ...}] ranked by time lost, background last
A.kinds(drops);     // the same, summed by kind
A.summary(drops, minutes);
A.topCause(drop);   // the cause a spike is filed under
A.report(history);  // plain text
```

```sh
node src/analyze.js history.json
python3 python/nomorelagspikes.py history.json [--json]
python3 python/nomorelagspikes.py --serve 8765     # reference server: POST /fps, GET /fps?hours=24, GET /system, GET /demo/slow
```

`examples/report.html` draws a history: the spikes on a time line and the causes ranked with their fixes; open a cause
to see its spikes with the Python functions, the busiest programs and the animations of each. It opens
`examples/sample-history.json` (412 real drops from a large single-page app), `?src=/fps` on the reference server, or
any file you pick.

## How the advice works

Each spike is filed under one cause:

1. the page's script or *drawing the page* that held it longest;
2. unless a **Python function** was busy at least 50 ms in that second, and at least 60% as long as that script (the page
   was waiting on it), or the page was only drawing: then that function;
3. else, if **another program** was the busiest of the machine (80% of a core or more; not the server, the browser or
   the window server) and no page script ran 100 ms or more: that program.

A cause is then classified, first match wins:

| kind | recognised by | the fix, in short |
|---|---|---|
| background | under 3 fps, a frame of 900 ms or more, no script | nothing: the window was not in front |
| python | a Python function (`file.py function`) | off the request path, cache it, a worker or job queue; by hint: an index (db), a timeout (http), orjson or less data (json), compile once (re), a worker (image, data) |
| other-process | another program had the CPU | nothing in the page: pause or close that program |
| layout-animation | *drawing the page* while an animation changes `width`, `height`, `top`, `left`, margins... | animate transform and opacity, FLIP |
| large-animation | *drawing the page*, an animation covering half the viewport or more | animate transform and opacity only, smaller areas |
| dom-size | *drawing the page* (or a plain script) with 5,000 elements or more | virtual lists, `content-visibility: auto` |
| rendering | *drawing the page* otherwise | fewer layers, smaller blurs and shadows |
| layout-thrash | forced layout is at least 30% of the script's time (from the browser), or a name like *measure*, *layout*, *offsetHeight* | read all sizes first, then write |
| json-parse | a name with *json*, *parse* | smaller pages, parse in a worker |
| canvas-loop | a name with *draw*, *render*, *canvas*, *webgl*, *three*... | draw only what changed, cap the pixel ratio, stop when hidden |
| loading | a name with *fetch*, *load*, *xhr*... | chunks or a worker |
| opening | most of its spikes happened while a view opened | show the frame first, fill it in chunks |
| long-script | anything else | split it (`scheduler.yield()`), do less at once |

Names come from the browser and from Python's frames, so the name rules only work as well as your function names do.

## Limitations

- **Page scripts are named only in Chromium** (Chrome, Edge, Opera, Electron: the Long Animation Frames API, Chrome 123+).
  Where only Long Tasks exist the cause is the frame or file at best; in Firefox and Safari a spike has its frame times,
  animations and page context, and the Python functions and programs, but no page script names.
- **Python**: only the process the middleware or `watch()` runs in is sampled (not other Python processes, not
  multiprocessing workers). Time inside one long C call that holds the GIL is credited to the function that made it, up
  to 200 ms a sample. Waiting on the network inside a request (`recv`) counts as busy, on purpose. A wait the idle list
  does not know is counted as busy. The clock mapping assumes the report reaches the server within a few ms
  (the same machine or a near one).
- **Programs**: one snapshot per report, up to about a second after the spike; on macOS `ps` %CPU is a recent average,
  not that exact second. Windows is untested.
- It counts on `requestAnimationFrame`. If your app throttles it on purpose, pass your untouched one as `raf`.
- 57 assumes a 60 Hz screen. On 120 Hz screens set `target` to about 115 if you want to see drops below 120.
- `heap_mb` needs `performance.memory` (Chromium only).
- Cross-origin iframes are not seen: their scripts show up as *drawing the page* or not at all.
- It patches `HTMLCanvasElement.prototype.getContext` to count WebGL contexts.
- The counter itself costs one `requestAnimationFrame` callback a frame and a little work once a second.

## Tests

```sh
node --test test/analyze.test.js                              # analyze.js
python3 -m unittest discover -s test -p 'test_nmls*.py'       # nomorelagspikes.py: analysis, sampler, programs, Store, server,
                                                              # WSGI/ASGI middleware, and that it agrees with analyze.js
python3 test/test_browser.py                                  # the demo in Chromium (Playwright) on the reference server,
                                                              # end to end; writes docs/screenshot.png
```

## Licence

MIT, see [LICENSE](LICENSE).
