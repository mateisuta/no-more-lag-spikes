/* no-more-lag-spikes.js - No More Lag Spikes: an add-on for your app that comes with an FPS counter. Every time the app
 * freezes or has a lag spike, that moment is logged with what was running then, to find the cause.
 *
 * A small number in a corner: the frames drawn in the last second. A second under the target (57 by default: a smooth
 * 60 Hz page counts 58-60, the count jitters) turns it red and is kept as a "drop" with what held the page:
 *   - the scripts that ran in the long frames (Long Animation Frames API: file, function, ms, forced layout ms),
 *     or "drawing the page" when no script did;
 *   - the view the app was showing (options.appName) and whether a view was opening (markOpen / markShown);
 *   - the page: elements, canvases, WebGL contexts, JS memory, and the running animations (up to 5: the element, the
 *     animated properties, and whether they change layout or only the compositor's transform and opacity);
 *   - with a Python server (python/nomorelagspikes.py): the Python functions that were busy in that second and the
 *     machine's busiest processes, sent back in the report's answer and added to the drop.
 * Seconds in which the window was not in front (the browser slows it to about a frame a second) are set apart.
 * A press on the number opens a panel: the last minute, what held the page, the last drops, opening times, this page,
 * and the machine (options.system). Drops and one row a minute are sent to options.report (a URL or a function).
 *
 *   <script src="no-more-lag-spikes.js"></script>
 *   <script>NoMoreLagSpikes.start({ report: '/fps' });</script>     (FpsDoctor is the same object, the old name)
 *
 * Load src/analyze.js as well to get a "what to fix" line per source in the panel.
 * MIT licence. No dependencies.
 */
(function (root, factory) {
  var api = factory(root);
  if (typeof module === 'object' && module.exports) module.exports = api;
  if (root) { root.NoMoreLagSpikes = api; root.FpsDoctor = api; }
})(typeof window !== 'undefined' ? window : (typeof self !== 'undefined' ? self : this), function (W) {
  'use strict';
  var D = W && W.document;
  var POS = {
    'top-right': 'right:8px;top:8px', 'top-left': 'left:8px;top:8px',
    'bottom-right': 'right:8px;bottom:8px', 'bottom-left': 'left:8px;bottom:8px'
  };
  var DEFAULTS = {
    target: 57,                // a second under this many frames is a stutter
    position: 'top-right',
    panel: true,               // the number opens a panel when pressed
    show: true,                // false: measure and report without showing anything
    report: null,              // URL (POST JSON {drops, minutes, page, now, origin, perf}) or function(batch) -> maybe a Promise
    reportEvery: 30000,        // ms between two reports
    reportOnDrop: true,        // also report a drop within about a second, so the server sees the machine as it was
    onUpdate: null,            // (drop) => called when the report's answer added to a drop (Python functions, processes)
    appName: null,             // () => the name of the view the app shows now
    system: null,              // () => {cpu, mem, memTotal, processes:[{name, cpu, mem, count}]} or a Promise of it
    systemEvery: 5000,         // ms between two system reads while the panel is open
    onDrop: null,              // (drop) => called for every drop, at once
    storageKey: 'no-more-lag-spikes.queue',  // drops and minutes waiting to be reported, kept in localStorage; '' to keep none
    raf: null,                 // a requestAnimationFrame to count on (when the app throttles window.requestAnimationFrame)
    openingMs: 3000,           // a drop this soon after markOpen() counts as "while opening"
    keepDrops: 60,             // in memory
    keepQueue: 200             // in storage, waiting for the report
  };

  var o = null, running = false;
  var secs = [], drops = [], opens = [], loafs = [], pending = {};
  var n = 0, t0 = 0, last = 0, worst = 0, raf = 0, skip = 0, lastOpenAt = 0, bgSecs = 0;
  var pill = null, panel = null, style = null, sysTimer = 0, sys = null, reportTimer = 0, sending = false;
  var observer = null, gl = 0, lastResize = 0, mins = null, listeners = [], soonTimer = 0;

  function now() { return W.performance.now(); }
  function on(target, type, fn, opt) { target.addEventListener(type, fn, opt); listeners.push([target, type, fn, opt]); }
  function viewName() { try { return o && o.appName ? String(o.appName() || '') : ''; } catch (e) { return ''; } }
  function base(u) { u = String(u || ''); var q = u.search(/[?#]/); if (q > 0) u = u.slice(0, q); return u.slice(u.lastIndexOf('/') + 1) || u; }

  // ---- the scripts that held the page: long animation frames, else long tasks ----
  function supported() {
    var t = (W.PerformanceObserver && W.PerformanceObserver.supportedEntryTypes) || [];
    return t.indexOf('long-animation-frame') >= 0 ? 'long-animation-frame' : t.indexOf('longtask') >= 0 ? 'longtask' : '';
  }
  function observe() {
    var type = supported();
    if (!type) return;
    try {
      observer = new W.PerformanceObserver(function (list) {
        list.getEntries().forEach(function (e) {
          if (type === 'longtask') {
            var a = (e.attribution || [])[0] || {};
            loafs.push({ t: e.startTime + e.duration, dur: Math.round(e.duration), render: 0,
              scripts: [{ src: base(a.containerSrc) || 'a script', fn: a.containerName || '', ms: Math.round(e.duration), layout: 0, kind: '' }] });
            return;
          }
          var sc = (e.scripts || []).map(function (s) {
            var src = base(s.sourceURL) || String(s.invoker || '') || 'a script', fn = String(s.sourceFunctionName || '').slice(0, 60);
            return { src: src, fn: fn && fn !== src ? fn : '', ms: Math.round(s.duration),
              layout: Math.round(s.forcedStyleAndLayoutDuration || 0), kind: String(s.invokerType || '') };
          }).filter(function (s) { return s.ms >= 5; });
          var sum = sc.reduce(function (a, s) { return a + s.ms; }, 0);
          loafs.push({ t: e.startTime + e.duration, dur: Math.round(e.duration), render: Math.max(0, Math.round(e.duration - sum)), scripts: sc });
        });
      });
      observer.observe({ type: type, buffered: false });
    } catch (err) { observer = null; }
  }
  /** What held the page between two times (performance.now): the scripts by total ms, and drawing the page. */
  function causes(from, to) {
    var by = {}, render = 0;
    loafs.forEach(function (f) {
      if (f.t < from || f.t > to + 50) return;
      render += f.render;
      f.scripts.forEach(function (s) {
        var k = s.src + (s.fn ? ' ' + s.fn : ''), c = by[k] || (by[k] = { what: k, ms: 0, layout: 0, kind: s.kind });
        c.ms += s.ms; c.layout += s.layout;
      });
    });
    var out = Object.keys(by).map(function (k) { var c = by[k]; if (!c.layout) delete c.layout; if (!c.kind) delete c.kind; return c; });
    if (render >= 30) out.push({ what: 'drawing the page', ms: render });
    return out.sort(function (a, b) { return b.ms - a.ms; }).slice(0, 4);
  }

  // ---- the frames ----
  function tick(cb) { return o.raf ? o.raf(cb) : W.requestAnimationFrame(cb); }
  function frame(ts) {
    if (!running) return;
    raf = tick(frame);
    var t = typeof ts === 'number' ? ts : now();
    if (last) { var d = t - last; if (d > worst) worst = d; }
    last = t; n++;
    if (!t0) t0 = t;
    if (t - t0 >= 1000) {
      var fps = Math.round(n * 1000 / (t - t0));
      if (skip > 0) skip--; else second(fps, Math.round(worst), t0, t);
      n = 0; t0 = t; worst = 0;
    }
  }
  function second(fps, w, from, to) {
    secs.push({ t: Date.now(), fps: fps, worst: w });
    if (secs.length > 300) secs.shift();
    minute(fps);
    if (pill) { pill.textContent = String(Math.min(fps, 999)); pill.classList.toggle('fpsd-red', fps < o.target); }
    if (fps < o.target) {
      var at = Date.now(), opening = lastOpenAt > 0 && to - lastOpenAt < o.openingMs + 1000, view = viewName(), focused = D.hasFocus();
      // The long-animation-frame entries of this second reach the observer a little after the frame: wait for them.
      setTimeout(function () { finishDrop(at, fps, w, from, to, opening, view, focused); }, 250);
    }
    if (panel && panel.classList.contains('fpsd-on')) draw();
  }
  function finishDrop(at, fps, w, from, to, opening, view, focused) {
    var cut = now() - 30000; while (loafs.length && loafs[0].t < cut) loafs.shift();
    var cs = causes(from, to);
    var scripts = cs.filter(function (c) { return c.what !== 'drawing the page'; }).reduce(function (a, c) { return a + c.ms; }, 0);
    if (!focused && w >= 700 && scripts < 100) {         // the window is not in front: slowed by the system
      bgSecs++;
      if (pill && secs.length && secs[secs.length - 1].fps === fps) pill.classList.remove('fpsd-red');
      return;
    }
    var d = { t: at, pt: Math.round(to * 10) / 10, span: Math.round(to - from), fps: fps, worst: w, view: view, opening: opening, causes: cs };
    context(d);
    drops.unshift(d); if (drops.length > o.keepDrops) drops.length = o.keepDrops;
    if (o.onDrop) { try { o.onDrop(d); } catch (e) { /* the app's own callback */ } }
    keep('drops', d);
    soon();
    if (panel && panel.classList.contains('fpsd-on')) draw();
  }
  function largestAnimatedArea() {
    if (!D.getAnimations) return 0;
    var vw = W.innerWidth || 1, vh = W.innerHeight || 1, best = 0;
    try {
      D.getAnimations().forEach(function (a) {
        if (a.playState !== 'running' || !a.effect || !a.effect.target || !a.effect.target.getBoundingClientRect) return;
        var r = a.effect.target.getBoundingClientRect();
        var w = Math.max(0, Math.min(r.right, vw) - Math.max(r.left, 0)), h = Math.max(0, Math.min(r.bottom, vh) - Math.max(r.top, 0));
        best = Math.max(best, (w * h) / (vw * vh));
      });
    } catch (e) { /* not measurable */ }
    return Math.round(best * 100) / 100;
  }
  // The running animations: which element, which properties, and whether they change layout (each frame lays the page
  // out again) or only the compositor's transform and opacity.
  var LAYOUT_PROPS = /^(width|height|top|left|right|bottom|inset.*|margin.*|padding.*|border(-\w+)?-width|font-size|line-height|letter-spacing|(min|max)-(width|height)|flex(-basis|-grow|-shrink)?|gap|row-gap|column-gap|grid-template-\w+)$/;
  var COMPOSITOR_PROPS = /^(transform|opacity|translate|scale|rotate|offset-\w+)$/;
  function kebab(k) { return String(k).replace(/[A-Z]/g, function (c) { return '-' + c.toLowerCase(); }); }
  function describe(el, pseudo) {
    if (!el || !el.tagName) return 'an element';
    var s = el.tagName.toLowerCase() + (el.id ? '#' + el.id : '');
    var cls = typeof el.className === 'string' ? el.className.trim().split(/\s+/).filter(Boolean).slice(0, 2) : [];
    return (s + (cls.length ? '.' + cls.join('.') : '') + (pseudo || '')).slice(0, 80);
  }
  /* The canvases that hold graphics memory: every canvas's backing store is width x height x 4 bytes, whether or not it
     is seen. The largest ones (1 million pixels or more) are listed with where they are and whether they are seen: on
     screen, covered (another element is on top of their middle), off screen, or hidden (no size). A full-size canvas that
     keeps drawing while covered or hidden fills the graphics memory and makes every frame slower. */
  function seenState(c, r) {
    if (!r.width || !r.height) return 'hidden';
    var vw = W.innerWidth || 0, vh = W.innerHeight || 0;
    if (r.right <= 0 || r.bottom <= 0 || r.left >= vw || r.top >= vh) return 'off screen';
    var x = Math.min(vw - 1, Math.max(0, r.left + r.width / 2)), y = Math.min(vh - 1, Math.max(0, r.top + r.height / 2));
    var top = D.elementFromPoint ? D.elementFromPoint(x, y) : null;
    if (!top || top === c || c.contains(top)) return 'on screen';
    var p = c.parentElement;
    if (p && p.contains(top) && top.tagName !== 'IFRAME') return 'on screen';
    return 'covered';
  }
  function bigCanvases() {
    var all = D.getElementsByTagName('canvas'), list = [], bytes = 0;
    for (var i = 0; i < all.length; i++) {
      var c = all[i], px = (c.width || 0) * (c.height || 0);
      bytes += px * 4;
      if (px < 1000000) continue;
      var r = c.getBoundingClientRect();
      list.push({ el: describe(c.id || (typeof c.className === 'string' && c.className.trim()) ? c : c.parentElement || c),
        w: c.width, h: c.height, mb: Math.round(px * 4 / 104857.6) / 10, seen: seenState(c, r), webgl: !!c.__fpsdGl });
    }
    list.sort(function (a, b) { return b.mb - a.mb; });
    return { mb: Math.round(bytes / 104857.6) / 10, list: list.slice(0, 5) };
  }
  function runningAnimations() {
    if (!D.getAnimations) return [];
    var out = [];
    try {
      D.getAnimations().forEach(function (a) {
        if (out.length >= 5 || a.playState !== 'running' || !a.effect) return;
        var props = {}, e = a.effect;
        if (a.transitionProperty) props[a.transitionProperty] = 1;
        (e.getKeyframes ? e.getKeyframes() : []).forEach(function (k) {
          Object.keys(k).forEach(function (p) { if (!/^(offset|computedOffset|easing|composite)$/.test(p)) props[kebab(p)] = 1; });
        });
        var list = Object.keys(props).slice(0, 8), t = e.getComputedTiming ? e.getComputedTiming() : {};
        var layout = list.some(function (p) { return LAYOUT_PROPS.test(p); });
        out.push({ el: describe(e.target, e.pseudoElement), props: list, ms: isFinite(t.duration) ? Math.round(t.duration) : -1,
          layout: layout, cost: layout ? 'layout' : list.length && list.every(function (p) { return COMPOSITOR_PROPS.test(p); }) ? 'compositor' : 'paint' });
      });
    } catch (err) { /* not readable */ }
    return out;
  }
  function context(d) {
    try {
      d.page = String(W.location.pathname || '').slice(0, 160);
      d.dom = D.getElementsByTagName('*').length;
      d.canvases = D.getElementsByTagName('canvas').length;
      d.frames = D.getElementsByTagName('iframe').length;
      d.webgl = gl;
      d.animations = D.getAnimations ? D.getAnimations().length : 0;
      d.anim_area = largestAnimatedArea();
      d.anims = runningAnimations();
      d.heap_mb = W.performance.memory ? Math.round(W.performance.memory.usedJSHeapSize / 1048576) : 0;
      var bc = bigCanvases();
      d.canvas_mb = bc.mb;
      d.big_canvases = bc.list;
      d.resizing = Date.now() - lastResize < 1500;
    } catch (e) { /* context is a bonus */ }
  }
  function minute(fps) {
    if (!mins) mins = { t: Date.now(), n: 0, sum: 0, low: 999, red: 0 };
    mins.n++; mins.sum += fps; if (fps < mins.low) mins.low = fps; if (fps < o.target) mins.red++;
    if (mins.n >= 60) {
      keep('minutes', { t: mins.t, avg: Math.round(mins.sum / mins.n * 10) / 10, low: mins.low, red: mins.red });
      mins = null;
    }
  }

  // ---- WebGL contexts, resizes ----
  var origGetContext = null;
  function countWebgl() {
    try {
      var P = W.HTMLCanvasElement && W.HTMLCanvasElement.prototype;
      if (!P || origGetContext) return;
      origGetContext = P.getContext;
      P.getContext = function (k) {
        var c = origGetContext.apply(this, arguments);
        if (c && /webgl/.test(String(k)) && !this.__fpsdGl) { this.__fpsdGl = 1; gl++; }
        return c;
      };
    } catch (e) { /* not countable */ }
  }

  // ---- the queue and the report ----
  var memQueue = { drops: [], minutes: [] };
  function queue() {
    if (!o.storageKey) return memQueue;
    try { var v = JSON.parse(W.localStorage.getItem(o.storageKey) || '{}'); return { drops: v.drops || [], minutes: v.minutes || [] }; }
    catch (e) { return memQueue; }
  }
  function store(v) {
    if (v.drops.length > o.keepQueue) v.drops = v.drops.slice(-o.keepQueue);
    if (v.minutes.length > 1440) v.minutes = v.minutes.slice(-1440);
    memQueue = v;
    if (o.storageKey) { try { W.localStorage.setItem(o.storageKey, JSON.stringify(v)); } catch (e) { /* full or private */ } }
  }
  function keep(kind, row) { var v = queue(); v[kind].push(row); store(v); }
  function flush() {
    if (!o || !o.report || sending) return Promise.resolve(false);
    var v = queue(); if (!v.drops.length && !v.minutes.length) return Promise.resolve(false);
    var perf = W.performance || {};
    var batch = { drops: v.drops.slice(0, 500), minutes: v.minutes.slice(0, 500), page: String(W.location && W.location.pathname || ''),
      now: Date.now(), origin: perf.timeOrigin || 0, perf: perf.now ? Math.round(perf.now() * 10) / 10 : 0 };  // to map the clocks
    sending = true;
    var p;
    try {
      p = typeof o.report === 'function' ? Promise.resolve(o.report(batch)).then(function (r) { merge(r); return r !== false; })
        : W.fetch(String(o.report), { method: 'POST', headers: { 'Content-Type': 'application/json' }, keepalive: true, body: JSON.stringify(batch) })
          .then(function (r) { return r.ok ? r.json().then(merge, function () { /* not JSON */ }).then(function () { return true; }) : false; });
    } catch (e) { p = Promise.resolve(false); }
    return p.then(function (ok) {
      if (ok) { var w = queue(); w.drops = w.drops.slice(batch.drops.length); w.minutes = w.minutes.slice(batch.minutes.length); store(w); }
      return ok;
    }, function () { return false; }).then(function (ok) { sending = false; if (ok && o && queue().drops.length) soon(); return ok; });
  }
  /** Report a drop soon after it happened (options.reportOnDrop), so the server reads the machine as it was. */
  function soon() {
    if (!o || !o.report || !o.reportOnDrop || soonTimer) return;
    soonTimer = setTimeout(function () { soonTimer = 0; flush(); }, 300);
  }
  /** The report's answer {spikes: [{t, python, processes, ps_after}]}: add what the server saw to those drops. */
  function merge(answer) {
    var sp = answer && typeof answer === 'object' && Array.isArray(answer.spikes) ? answer.spikes : [];
    sp.forEach(function (s) {
      if (!s) return;
      for (var i = 0; i < drops.length; i++) {
        if (drops[i].t !== s.t) continue;
        ['python', 'processes', 'ps_after'].forEach(function (k) { if (s[k] !== undefined) drops[i][k] = s[k]; });
        if (o && o.onUpdate) { try { o.onUpdate(drops[i]); } catch (e) { /* the app's own callback */ } }
        break;
      }
    });
    if (sp.length && panel && panel.classList.contains('fpsd-on')) draw();
  }

  // ---- opening times ----
  function markOpen(name) {
    var t = now();
    pending[String(name || '')] = t; lastOpenAt = t;
  }
  function record(name, field) {
    name = String(name || '');
    var t0o = pending[name]; if (t0o == null) return null;
    var ms = Math.round(now() - t0o), rec = null;
    for (var i = 0; i < opens.length; i++) if (opens[i].name === name && opens[i].open === t0o) { rec = opens[i]; break; }
    if (!rec) { rec = { name: name, open: t0o, shown: null, ready: null, at: Date.now() }; opens.unshift(rec); if (opens.length > 12) opens.length = 12; }
    rec[field] = ms;
    if (field === 'ready') delete pending[name];
    if (panel && panel.classList.contains('fpsd-on')) draw();
    return ms;
  }

  // ---- the counter and the panel ----
  function css() {
    style = D.createElement('style');
    style.textContent =
      '#fpsd{position:fixed;' + (POS[o.position] || POS['top-right']) + ';z-index:2147483600;font:600 11px/1 ui-monospace,Menlo,Consolas,monospace;color:#8fdca4;' +
      'padding:4px 6px;border:1px solid rgba(143,220,164,.45);border-radius:7px;background:rgba(0,0,0,.45);cursor:pointer;' +
      'user-select:none;min-width:16px;text-align:center;transition:color .2s,border-color .2s}' +
      '#fpsd.fpsd-red{color:#ff5468;border-color:rgba(255,84,104,.85)}' +
      '#fpsdp{position:fixed;' + (POS[o.position] || POS['top-right']).replace(/(top|bottom):8px/, '$1:34px') + ';z-index:2147483601;width:360px;max-height:calc(100vh - 56px);overflow:auto;' +
      'padding:14px 16px;border-radius:12px;border:1px solid rgba(255,255,255,.16);background:rgba(14,15,20,.96);color:#e8e8ee;' +
      'font:12px/1.5 -apple-system,"Segoe UI",Roboto,sans-serif;box-shadow:0 10px 40px rgba(0,0,0,.5);display:none;text-align:left}' +
      '#fpsdp.fpsd-on{display:block}#fpsdp h4{margin:12px 0 3px;font-size:11px;font-weight:600;color:#9a9aa8}' +
      '#fpsdp h4:first-child{margin-top:0}#fpsdp .fpsd-big{font:700 26px/1 ui-monospace,Menlo,monospace;color:#8fdca4}' +
      '#fpsdp .fpsd-red,#fpsdp .fpsd-big.fpsd-red{color:#ff5468}' +
      '#fpsdp .fpsd-row{display:flex;justify-content:space-between;gap:10px}' +
      '#fpsdp .fpsd-row span:first-child{overflow:hidden;text-overflow:ellipsis;white-space:nowrap}#fpsdp .fpsd-row span:last-child{white-space:nowrap}' +
      '#fpsdp .fpsd-dim{color:#8a8a98}#fpsdp .fpsd-fix{color:#b9b9c6;font-size:11px;margin:0 0 6px}#fpsdp .fpsd-det{margin:0 0 2px 10px;color:#9a9aa8}#fpsdp canvas{width:100%;height:46px;display:block;margin-top:6px}';
    D.head.appendChild(style);
  }
  function ui() {
    if (pill || !o.show) return;
    css();
    pill = D.createElement('div'); pill.id = 'fpsd'; pill.setAttribute('role', 'button'); pill.tabIndex = 0;
    pill.setAttribute('aria-label', 'Frames a second'); pill.textContent = '--';
    var host = D.body || D.documentElement;
    host.appendChild(pill);
    if (!o.panel) return;
    panel = D.createElement('div'); panel.id = 'fpsdp'; panel.setAttribute('role', 'dialog'); panel.setAttribute('aria-label', 'Frame rate');
    host.appendChild(panel);
    on(pill, 'click', function (e) { e.stopPropagation(); if (panel.classList.contains('fpsd-on')) closePanel(); else openPanel(); });
    on(pill, 'keydown', function (e) { if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); pill.click(); } });
    on(panel, 'click', function (e) { e.stopPropagation(); });
    on(D, 'click', function () { if (panel.classList.contains('fpsd-on')) closePanel(); });
    on(D, 'keydown', function (e) { if (e.key === 'Escape' && panel.classList.contains('fpsd-on')) closePanel(); });
  }
  function esc(s) { return String(s).replace(/[&<>"]/g, function (c) { return { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;' }[c]; }); }
  function mb(b) { return b >= 1073741824 ? (b / 1073741824).toFixed(1) + ' GB' : Math.round(b / 1048576) + ' MB'; }
  function row(a, b, cls) { return '<div class="fpsd-row' + (cls ? ' ' + cls : '') + '"><span>' + esc(a) + '</span><span>' + esc(b) + '</span></div>'; }
  /** What else was running in a drop: the Python functions, the busiest processes, the animations. */
  function details(d) {
    var lines = [];
    var py = (d.python || []).filter(function (p) { return p && p.what && !p.steady; });
    if (py.length) lines.push('Python: ' + py.slice(0, 2).map(function (p) { return p.what + ' ' + p.ms + ' ms' + (p.hint ? ' (' + p.hint + ')' : ''); }).join(', '));
    if (d.processes && d.processes.length) lines.push('Busiest: ' + d.processes.slice(0, 3).map(function (p) { return p.name + (p.self ? ' (the server)' : '') + ' ' + Math.round(p.cpu || 0) + '%'; }).join(', '));
    if (d.anims && d.anims.length) lines.push('Animating: ' + d.anims.slice(0, 2).map(function (a) { return a.el + ' ' + a.props.join(', ') + (a.layout ? ' (layout)' : ''); }).join('; '));
    return lines.map(function (l) { return '<div class="fpsd-fix fpsd-det">' + esc(l) + '</div>'; }).join('');
  }
  function draw() {
    if (!panel) return;
    var A = W.NoMoreLagSpikesAnalyze || W.FpsDoctorAnalyze;
    var cur = secs.length ? secs[secs.length - 1].fps : 0;
    var redN = secs.slice(-60).filter(function (s) { return s.fps < o.target; }).length;
    var h = '<h4>Frames a second</h4><div class="fpsd-big' + (cur < o.target ? ' fpsd-red' : '') + '">' + (secs.length ? cur : '--') + '</div><canvas width="656" height="92"></canvas>';
    h += row('Stutters, last minute', redN ? redN + ' s under ' + o.target : 'none', redN ? 'fpsd-red' : 'fpsd-dim');
    if (bgSecs) h += row('Window not in front', bgSecs + ' s set apart', 'fpsd-dim');
    h += '<h4>What held the page</h4>';
    if (A && drops.length) {
      h += A.sources(drops, 5).map(function (s) {
        return row(s.what, s.ms + ' ms · ' + s.drops + '×') + '<div class="fpsd-fix">' + esc(s.fix) + '</div>';
      }).join('');
    } else {
      var by = {};
      drops.forEach(function (d) { d.causes.forEach(function (c) { by[c.what] = (by[c.what] || 0) + c.ms; }); });
      var top = Object.keys(by).sort(function (a, b) { return by[b] - by[a]; }).slice(0, 6);
      h += top.length ? top.map(function (k) { return row(k, by[k] + ' ms'); }).join('')
        : '<div class="fpsd-dim">' + (drops.length ? 'not named by this browser' : 'nothing yet') + '</div>';
    }
    if (drops.length) {
      h += '<h4>Last drops</h4>' + drops.slice(0, 5).map(function (d) {
        return row(new Date(d.t).toTimeString().slice(0, 8) + '  ' + (d.view || '') + (d.opening ? ' (opening)' : ''), d.fps + ' fps · ' + d.worst + ' ms') + details(d);
      }).join('');
    }
    if (opens.length) {
      h += '<h4>Opening</h4>' + opens.slice(0, 6).map(function (x) {
        return row(x.name || 'a view', (x.shown != null ? 'shown ' + x.shown + ' ms' : '') + (x.ready != null ? (x.shown != null ? ' · ' : '') + 'ready ' + x.ready + ' ms' : ''));
      }).join('');
    }
    var mem = W.performance.memory ? W.performance.memory.usedJSHeapSize : 0;
    h += '<h4>This page</h4>' + row('Elements', D.getElementsByTagName('*').length.toLocaleString()) +
      row('Animations', D.getAnimations ? D.getAnimations().length : '-') + (mem ? row('JS memory', mb(mem)) : '');
    if (o.system) {
      h += '<h4>The machine</h4>';
      if (sys && typeof sys === 'object') {
        if (sys.cpu != null) h += row('CPU', Math.round(sys.cpu) + ' %', sys.cpu > 70 ? 'fpsd-red' : '');
        if (sys.mem != null) h += row('Memory', Math.round(sys.mem) + ' %' + (sys.memTotal ? ' of ' + mb(sys.memTotal) : ''), sys.mem > 85 ? 'fpsd-red' : '');
        h += (sys.processes || []).slice().sort(function (a, b) { return (b.cpu || 0) - (a.cpu || 0) || (b.mem || 0) - (a.mem || 0); }).slice(0, 6)
          .map(function (p) { return row(p.name + (p.count > 1 ? ' ×' + p.count : ''), Math.round(p.cpu || 0) + ' % · ' + mb(p.mem || 0), 'fpsd-dim'); }).join('');
      } else h += '<div class="fpsd-dim">' + (sys === false ? 'not answered' : 'reading') + '</div>';
    }
    panel.innerHTML = h;
    graph(panel.querySelector('canvas'));
  }
  function graph(c) {
    if (!c) return;
    var g = c.getContext('2d'), w = c.width, hh = c.height, s = secs.slice(-60), top = 70;
    g.clearRect(0, 0, w, hh);
    var y60 = hh - (60 / top) * hh;
    g.strokeStyle = 'rgba(255,255,255,.2)'; g.setLineDash([4, 4]); g.beginPath(); g.moveTo(0, y60); g.lineTo(w, y60); g.stroke(); g.setLineDash([]);
    var bw = Math.max(2, w / 60 - 2);
    s.forEach(function (p, i) {
      var x = (i / 60) * w, y = hh - (Math.min(p.fps, top) / top) * hh;
      g.fillStyle = p.fps < o.target ? '#ff5468' : 'rgba(143,220,164,.7)';
      g.fillRect(x, y, bw, hh - y);
    });
  }
  function readSystem() {
    if (!o.system) return;
    var p;
    try { p = Promise.resolve(o.system()); } catch (e) { p = Promise.reject(e); }
    p.then(function (v) { sys = v && typeof v === 'object' ? v : false; }, function () { sys = false; })
      .then(function () { if (panel && panel.classList.contains('fpsd-on')) draw(); });
  }
  function openPanel() {
    if (!o) return;
    ui(); if (!panel) return;
    panel.classList.add('fpsd-on'); draw();
    if (o.system) { readSystem(); clearInterval(sysTimer); sysTimer = setInterval(readSystem, o.systemEvery); }
  }
  function closePanel() { if (panel) panel.classList.remove('fpsd-on'); clearInterval(sysTimer); sysTimer = 0; }

  // ---- start and stop ----
  function startFrames() { if (running && !raf && !D.hidden) { last = 0; t0 = 0; n = 0; worst = 0; skip = 1; raf = tick(frame); } }
  function stopFrames() { if (raf && !o.raf) W.cancelAnimationFrame(raf); raf = 0; }

  function start(options) {
    if (running) return api;
    if (!D) throw new Error('NoMoreLagSpikes runs in a browser page');
    o = {};
    for (var k in DEFAULTS) o[k] = DEFAULTS[k];
    for (var k2 in (options || {})) if (options[k2] !== undefined) o[k2] = options[k2];
    running = true;
    observe(); countWebgl();
    on(W, 'resize', function () { lastResize = Date.now(); }, true);
    on(D, 'visibilitychange', function () { if (D.hidden) { stopFrames(); flush(); } else startFrames(); });
    on(W, 'pagehide', function () { flush(); });
    if (o.report) reportTimer = setInterval(flush, o.reportEvery);
    var boot = function () { if (!running) return; ui(); startFrames(); };
    if (D.body) boot(); else on(D, 'DOMContentLoaded', boot);
    return api;
  }
  function stop() {
    if (!running) return;
    running = false;
    stopFrames(); closePanel(); clearInterval(reportTimer); reportTimer = 0; clearTimeout(soonTimer); soonTimer = 0;
    if (observer) { try { observer.disconnect(); } catch (e) { /* gone */ } observer = null; }
    listeners.forEach(function (l) { l[0].removeEventListener(l[1], l[2], l[3]); }); listeners = [];
    [pill, panel, style].forEach(function (el) { if (el && el.parentNode) el.parentNode.removeChild(el); });
    pill = panel = style = null;
  }

  var api = {
    start: start,
    stop: stop,
    /** {fps, seconds, red, background, api} - the last second's count, the seconds counted, whether it is red,
     *  the background seconds set apart, and which browser API names the causes ('long-animation-frame', 'longtask' or ''). */
    state: function () {
      return { fps: secs.length ? secs[secs.length - 1].fps : null, seconds: secs.length,
        red: !!(secs.length && o && secs[secs.length - 1].fps < o.target), background: bgSecs, api: supported(), running: running };
    },
    drops: drops,               // the latest first
    opens: opens,               // {name, shown, ready, at}, the latest first
    seconds: function () { return secs.slice(); },
    /** The drops and minutes not reported yet (kept in localStorage). */
    queued: function () { return o ? queue() : { drops: [], minutes: [] }; },
    flush: function () { return o ? flush() : Promise.resolve(false); },
    markOpen: markOpen,                                           // a view starts opening (on the press)
    markShown: function (name) { return record(name, 'shown'); }, // its first content is on screen: returns ms since markOpen
    markReady: function (name) { return record(name, 'ready'); }, // it is fully usable: returns ms since markOpen
    openPanel: openPanel,
    closePanel: closePanel,
    version: '0.2.0'
  };
  return api;
});
