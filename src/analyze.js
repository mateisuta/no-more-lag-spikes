/* No More Lag Spikes, analyze.js - group the spikes by what caused them, rank them by time lost, and say what to fix.
 *
 * Works in the browser (window.NoMoreLagSpikesAnalyze, also window.FpsDoctorAnalyze), in Node (require('./analyze.js'))
 * and from the command line:
 *   node src/analyze.js history.json
 * The same rules live in python/nomorelagspikes.py; test/test_nmls.py checks the two agree.
 * MIT licence. No dependencies.
 */
(function (root, factory) {
  if (typeof module === 'object' && module.exports) module.exports = factory();
  else root.NoMoreLagSpikesAnalyze = root.FpsDoctorAnalyze = factory();
})(typeof self !== 'undefined' ? self : this, function () {
  'use strict';

  var DRAWING = 'drawing the page';
  var BACKGROUND = 'the window was not in front (slowed by the system)';
  var DOM_BIG = 5000;          // elements: past this, style and layout get slow on every change
  var ANIM_BIG = 0.5;          // the largest animated element covers half the viewport or more
  var FRAME_MS = 17;           // one frame at 60 Hz, the least a drop can cost
  var OTHER = 'another program: ';
  var PY_MIN = 50;             // ms: a Python function busy at least this long in the spike's second can be its cause
  var PY_SHARE = 0.6;          // ... when busy for 60% or more of the time the page's top script ran (the page waited on it)
  var OTHER_CPU = 80;          // % of one core: another program this busy, the busiest one, and no page script over 100 ms
  var BUSY_SCRIPT = 100;

  var FIX = {
    background: 'Not a stutter: the browser slows windows that are not in front. Nothing to fix; counted apart so the real sources stand out.',
    'hidden-canvas': 'A canvas is kept at full size and drawn while it is not seen: {canvas}. Stop its loop while it is covered, off screen or hidden, give its memory back (canvas.width = canvas.height = 1 until it is shown again), and cap devicePixelRatio at 1.5. The page held {canvas_mb} MB of canvases.',
    rendering: 'Drawing, not a script: fewer layers, smaller blurs and shadows, no huge transformed or animated areas; content-visibility: auto on off-screen sections.',
    'large-animation': 'Animations cover most of the screen: animate transform and opacity only, shrink the animated area, avoid animating filter, blur or box-shadow, pause animations that are off screen.',
    'layout-animation': 'An animation on {anim} changes layout properties, so the browser lays the page out again on every frame. Animate transform (translate, scale) and opacity instead of width, height, top, left or margin; for size changes use transform: scale or the FLIP technique.',
    'dom-size': 'The page holds {dom} elements: render long lists virtually (only the rows on screen), use content-visibility: auto, remove hidden nodes instead of hiding them.',
    'layout-thrash': 'Layout thrash: the script reads sizes (offsetHeight, getBoundingClientRect, getComputedStyle) right after changing styles, so the browser lays the page out again each time. Read everything first, then write; keep your own numbers; use ResizeObserver for sizes.',
    'json-parse': 'Parsing a large JSON on the main thread: fetch smaller pages, parse it in a Web Worker, or stream it.',
    'canvas-loop': 'A drawing loop: draw only what changed, cap devicePixelRatio (2 is plenty), keep each frame under about 8 ms, stop the loop while hidden or idle, or move it to an OffscreenCanvas in a worker.',
    loading: 'Loading work on the main thread: split it into chunks, or move it to a Web Worker.',
    opening: 'Happens while a view opens: show its frame first, then fill it in chunks (requestIdleCallback or scheduler.yield).',
    'long-script': 'A script that holds the page: split it into smaller steps (await scheduler.yield() or setTimeout between chunks), or do less at once.',
    python: 'Python code held the server while the page waited for it: move it off the request path (a background thread, a job queue such as RQ or Celery, asyncio.to_thread), cache its result, or make it do less per call.',
    'other-process': 'Another program ({proc}) was using most of the CPU at that moment, so the page could not draw in time. Nothing to fix in the page: pause or close that program, lower its priority, or find out why it is busy.'
  };
  // Advice for a Python cause, from what the busy function was calling (the server names it: db, http, json, re, image, data).
  var PY_FIX = {
    db: 'A database call held the server while the page waited: add an index for that query, fetch fewer rows and columns, cache the result, or run it in a background job.',
    http: 'Python waited on another server inside the request: call it from a background worker, cache its answer, and set a short timeout.',
    json: 'Python spent the time encoding or parsing JSON while the page waited: cache the result, send less (paginate, only the fields shown), or use a faster encoder such as orjson.',
    re: 'Regular expressions on large text held the server: compile the pattern once, anchor it, avoid nested quantifiers, or run it ahead of time and keep the result.',
    image: 'Image work held the server while the page waited: resize or convert in a background worker or job queue, and cache the output.',
    data: 'Number crunching held the server while the page waited: precompute it, cache it, or run it in a worker process (multiprocessing, a job queue).'
  };

  function num(v) { if (typeof v === 'string' && !v.trim()) return 0; v = Number(v); return isFinite(v) ? v : 0; }
  function viewOf(d) { return String((d && (d.view != null && d.view !== '' ? d.view : d.app)) || '') || 'the page'; }

  /** A window not in front is slowed to about one frame a second: almost no frames, one frame of a second or more,
   *  and no script behind it. Not a stutter. */
  function background(d) {
    if (d && d.background) return true;
    return num(d && d.fps) <= 2 && num(d && d.worst) >= 900 && !((d && d.causes) || []).length;
  }

  function busiest(procs) {
    var best = null;
    (Array.isArray(procs) ? procs : []).forEach(function (p) {
      if (p && typeof p === 'object' && p.name && (!best || num(p.cpu) > num(best.cpu))) best = p;
    });
    return best;
  }

  /** The cause that held the page longest: a page script or drawing; a Python function the page waited on; or another
   *  program that took the CPU. */
  function topCause(d) {
    var cs = (d.causes || []).filter(function (c) { return c && c.what; }), top;
    if (!cs.length) top = { what: background(d) ? BACKGROUND : DRAWING, ms: Math.max(num(d.worst), FRAME_MS), layout: 0 };
    else top = cs.reduce(function (a, c) { return num(c.ms) > num(a.ms) ? c : a; }, cs[0]);
    if (top.what === BACKGROUND) return top;
    var py = null;
    (Array.isArray(d.python) ? d.python : []).forEach(function (p) {
      if (p && typeof p === 'object' && p.what && !p.steady && (!py || num(p.ms) > num(py.ms))) py = p;
    });
    if (py && num(py.ms) >= PY_MIN && (top.what === DRAWING || num(py.ms) >= PY_SHARE * num(top.ms))) {
      return { what: String(py.what), ms: num(py.ms), layout: 0, python: 1, hint: String(py.hint || '') };
    }
    var b = busiest(d.processes);
    if (b && !b.self && !b.browser && !b.system && num(b.cpu) >= OTHER_CPU && (top.what === DRAWING || num(top.ms) < BUSY_SCRIPT)) {
      return { what: OTHER + String(b.name), ms: num(top.ms), layout: 0, other: 1 };
    }
    return top;
  }

  /** 'div#bar (width, left)' for the first running animation that changes layout properties, else ''. */
  function layoutAnim(d) {
    var as = Array.isArray(d.anims) ? d.anims : [];
    for (var i = 0; i < as.length; i++) {
      var a = as[i];
      if (a && typeof a === 'object' && a.layout) return String(a.el || 'an element') + ' (' + (Array.isArray(a.props) ? a.props : []).map(String).join(', ') + ')';
    }
    return '';
  }

  var HIDDEN_MB = 8;
  /** 'div.map canvas (2880x1800, 19.8 MB, covered)' for the largest canvas of at least HIDDEN_MB that was not seen, else ''. */
  function hiddenCanvas(d) {
    var list = d && Array.isArray(d.big_canvases) ? d.big_canvases : [], best = null;
    list.forEach(function (c) {
      if (c && typeof c === 'object' && c.seen && c.seen !== 'on screen' && num(c.mb) >= HIDDEN_MB && (!best || num(c.mb) > num(best.mb))) best = c;
    });
    return best ? String(best.el || 'a canvas') + ' (' + Math.round(num(best.w)) + 'x' + Math.round(num(best.h)) + ', ' + num(best.mb) + ' MB, ' + best.seen + ')' : '';
  }

  /** What kind of cause this is, from its name and what the page held (ctx: layout, ms, dom, webgl, anim_area, opening, drops). */
  function classify(what, ctx) {
    var w = String(what || ''), c = ctx || {};
    if (w === BACKGROUND) return 'background';
    if (num(c.python) > 0 || /\.py(\s|:|$)/.test(w)) return 'python';
    if (num(c.other) > 0 || w.indexOf(OTHER) === 0) return 'other-process';
    if (!w || w === DRAWING) {
      if (c.hidden_canvas) return 'hidden-canvas';
      if (c.anim_layout) return 'layout-animation';
      if (num(c.anim_area) >= ANIM_BIG) return 'large-animation';
      if (num(c.dom) >= DOM_BIG) return 'dom-size';
      return 'rendering';
    }
    if (num(c.layout) >= 20 && num(c.layout) >= 0.3 * num(c.ms)) return 'layout-thrash';
    if (/layout|reflow|measure|getBoundingClientRect|offset(Height|Width|Top|Left)/i.test(w)) return 'layout-thrash';
    if (/json|parse|deserial/i.test(w)) return 'json-parse';
    if (/three|webgl|gl\b|canvas|draw|render|paint|pixi|babylon|particle|requestAnimationFrame/i.test(w)) return c.hidden_canvas ? 'hidden-canvas' : 'canvas-loop';
    if (/fetch|xhr|load|response/i.test(w)) return 'loading';
    if (num(c.drops) > 0 && num(c.opening) * 2 > num(c.drops)) return 'opening';
    if (num(c.dom) >= DOM_BIG) return 'dom-size';
    return 'long-script';
  }

  function fill(kind, what, ctx) {
    var c = ctx || {}, hint = String(c.hint || ''), w = String(what || '');
    var text = kind === 'python' && Object.prototype.hasOwnProperty.call(PY_FIX, hint) ? PY_FIX[hint] : FIX[kind];
    var proc = w.indexOf(OTHER) === 0 ? w.slice(OTHER.length) : '';
    var dom = Math.trunc(num(c.dom)).toLocaleString('en-US'), anim = String(c.anim_layout || 'an element');
    var canvas = String(c.hidden_canvas || 'a large canvas'), cmb = String(Math.round(num(c.canvas_mb)));
    return text.replace('{dom}', function () { return dom; }).replace('{anim}', function () { return anim; })
      .replace('{canvas}', function () { return canvas; }).replace('{canvas_mb}', function () { return cmb; })
      .replace('{proc}', function () { return proc || 'another program'; });
  }

  /** What to fix for a source, in a sentence or two. */
  function advice(what, ctx) {
    return fill(classify(what, ctx), what, ctx);
  }

  /** The drops grouped by (view, the cause that held the page longest), ranked by time lost; background last. */
  function sources(drops, limit) {
    var by = {}, order = [];
    (drops || []).forEach(function (d) {
      if (!d) return;
      var top = topCause(d), view = viewOf(d), what = String(top.what);
      var key = view + '\u0000' + what;
      var s = by[key];
      if (!s) {
        s = by[key] = { view: view, what: what, drops: 0, ms: 0, layout: 0, opening: 0, last: 0, worst: 0, dom: 0, webgl: 0, anim_area: 0,
          anim_layout: '', python: 0, hint: '', other: 0, hidden_canvas: '', canvas_mb: 0 };
        order.push(key);
      }
      s.drops += 1;
      s.ms += Math.round(num(top.ms) || Math.max(num(d.worst), FRAME_MS));
      s.layout += Math.round(num(top.layout));
      s.opening += d.opening ? 1 : 0;
      s.last = Math.max(s.last, num(d.t));
      s.worst = Math.max(s.worst, Math.round(num(d.worst)));
      s.dom = Math.max(s.dom, Math.round(num(d.dom)));
      s.webgl = Math.max(s.webgl, Math.round(num(d.webgl)));
      s.anim_area = Math.max(s.anim_area, num(d.anim_area));
      if (!s.anim_layout) s.anim_layout = layoutAnim(d);
      if (!s.hidden_canvas) s.hidden_canvas = hiddenCanvas(d);
      s.canvas_mb = Math.max(s.canvas_mb, num(d.canvas_mb));
      if (top.python) { s.python += 1; if (!s.hint) s.hint = top.hint || ''; }
      if (top.other) s.other += 1;
    });
    var out = order.map(function (k) { return by[k]; });
    var total = out.reduce(function (a, s) { return a + (s.what === BACKGROUND ? 0 : s.ms); }, 0);
    out.forEach(function (s) {
      s.kind = classify(s.what, s);
      s.fix = advice(s.what, s);
      s.share = s.what === BACKGROUND || !total ? 0 : Math.floor(s.ms * 100 / total);
    });
    out.sort(function (a, b) {
      var ba = a.what === BACKGROUND ? 1 : 0, bb = b.what === BACKGROUND ? 1 : 0;
      if (ba !== bb) return ba - bb;
      if (b.ms !== a.ms) return b.ms - a.ms;
      return a.what < b.what ? -1 : a.what > b.what ? 1 : 0;
    });
    return out.slice(0, limit || 40);
  }

  /** The same drops grouped by kind of cause (layout thrash, drawing loop, ...), ranked by time lost. */
  function kinds(drops) {
    var by = {};
    sources(drops, 1e9).forEach(function (s) {
      var k = by[s.kind] || (by[s.kind] = { kind: s.kind, drops: 0, ms: 0, sources: 0, fix: fill(s.kind, s.what, s) });
      k.drops += s.drops; k.ms += s.ms; k.sources += 1;
    });
    return Object.keys(by).map(function (k) { return by[k]; }).sort(function (a, b) {
      var ba = a.kind === 'background' ? 1 : 0, bb = b.kind === 'background' ? 1 : 0;
      return ba - bb || b.ms - a.ms || (a.kind < b.kind ? -1 : 1);
    });
  }

  /** The totals: drops (real and background), time lost, the worst frame, the drops while opening, the average fps. */
  function summary(drops, minutes) {
    drops = drops || []; minutes = minutes || [];
    var real = drops.filter(function (d) { return !background(d); });
    var lost = sources(real, 1e9).reduce(function (a, s) { return a + s.ms; }, 0);
    var secs = minutes.reduce(function (a, m) { return a + (m.n || 60); }, 0);
    var avg = secs ? Math.round(minutes.reduce(function (a, m) { return a + num(m.avg) * (m.n || 60); }, 0) / secs * 10) / 10 : null;
    return {
      drops: real.length,
      background: drops.length - real.length,
      lost_ms: lost,
      worst_ms: real.reduce(function (a, d) { return Math.max(a, Math.round(num(d.worst))); }, 0),
      opening: real.filter(function (d) { return d.opening; }).length,
      red_seconds: minutes.reduce(function (a, m) { return a + num(m.red); }, 0),
      avg_fps: avg
    };
  }

  function fmtMs(ms) { return ms >= 60000 ? (ms / 60000).toFixed(1) + ' min' : ms >= 1000 ? (ms / 1000).toFixed(1) + ' s' : ms + ' ms'; }

  /** A plain-text report. */
  function report(history, limit) {
    var h = history || {}, drops = h.drops || [], s = summary(drops, h.minutes), lines = [];
    lines.push(s.drops + ' stutters, ' + fmtMs(s.lost_ms) + ' lost, worst frame ' + fmtMs(s.worst_ms) +
      (s.opening ? ', ' + s.opening + ' while a view opened' : '') + (s.background ? ' (' + s.background + ' background seconds set apart)' : '') +
      (s.avg_fps != null ? ', ' + s.avg_fps + ' fps on average' : ''));
    sources(drops, limit || 10).forEach(function (x, i) {
      lines.push('');
      lines.push((i + 1) + '. ' + x.what + '  [' + x.kind + ']  ' + fmtMs(x.ms) + ' in ' + x.drops + (x.drops === 1 ? ' drop' : ' drops') + (x.share ? ' (' + x.share + '%)' : '') + ' - ' + x.view);
      lines.push('   ' + x.fix);
    });
    return lines.join('\n');
  }

  var api = { sources: sources, kinds: kinds, summary: summary, advice: advice, classify: classify, background: background, topCause: topCause,
    report: report, DRAWING: DRAWING, BACKGROUND: BACKGROUND, OTHER: OTHER, FIX: FIX, PY_FIX: PY_FIX };

  if (typeof require === 'function' && typeof module === 'object' && require.main === module) {
    var fs = require('fs'), file = process.argv[2];
    if (!file) { console.error('usage: node analyze.js history.json'); process.exit(2); }
    console.log(report(JSON.parse(fs.readFileSync(file, 'utf8'))));
  }
  return api;
});
