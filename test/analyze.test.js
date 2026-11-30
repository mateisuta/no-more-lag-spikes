// node --test test/
'use strict';
const test = require('node:test');
const assert = require('node:assert');
const path = require('path');
const fs = require('fs');
const A = require('../src/analyze.js');

const drop = (o) => Object.assign({ t: 1000, fps: 40, worst: 120, view: 'Home', opening: false, causes: [] }, o);

test('groups drops by view and the cause that held the page longest, ranked by time lost', () => {
  const ss = A.sources([
    drop({ causes: [{ what: 'app.js render', ms: 80 }, { what: 'drawing the page', ms: 40 }] }),
    drop({ causes: [{ what: 'app.js render', ms: 70 }] }),
    drop({ causes: [{ what: 'chat.js poll', ms: 300 }] }),
    drop({ view: 'Settings', causes: [{ what: 'app.js render', ms: 50 }] }),
  ]);
  assert.deepStrictEqual(ss.map((s) => [s.view, s.what, s.ms, s.drops]), [
    ['Home', 'chat.js poll', 300, 1], ['Home', 'app.js render', 150, 2], ['Settings', 'app.js render', 50, 1]]);
  assert.strictEqual(ss[0].share, 60);
});

test('a drop with no named cause is "drawing the page", costing its worst frame', () => {
  const [s] = A.sources([drop({ worst: 90 })]);
  assert.strictEqual(s.what, 'drawing the page');
  assert.strictEqual(s.ms, 90);
  assert.strictEqual(s.kind, 'rendering');
});

test('background seconds are set apart and ranked last', () => {
  const bg = drop({ fps: 1, worst: 1000, causes: [] });
  assert.ok(A.background(bg));
  assert.ok(!A.background(drop({ fps: 1, worst: 1000, causes: [{ what: 'x.js', ms: 900 }] })));
  const ss = A.sources([bg, bg, drop({ causes: [{ what: 'a.js', ms: 20 }] })]);
  assert.strictEqual(ss[0].what, 'a.js');
  assert.strictEqual(ss[1].kind, 'background');
  assert.strictEqual(ss[1].share, 0);
  const s = A.summary([bg, drop({ causes: [{ what: 'a.js', ms: 20 }] })]);
  assert.strictEqual(s.drops, 1); assert.strictEqual(s.background, 1);
});

test('recognises the kinds of cause', () => {
  const k = (what, ctx) => A.classify(what, ctx);
  assert.strictEqual(k('app.js thrash', { layout: 200, ms: 300 }), 'layout-thrash');
  assert.strictEqual(k('app.js measureRows', {}), 'layout-thrash');
  assert.strictEqual(k('app.js parseBigJson', {}), 'json-parse');
  assert.strictEqual(k('scene.js drawParticles', {}), 'canvas-loop');
  assert.strictEqual(k('three.module.js', {}), 'canvas-loop');
  assert.strictEqual(k('api.js fetchAll', {}), 'loading');
  assert.strictEqual(k('views.js build', { opening: 3, drops: 4 }), 'opening');
  assert.strictEqual(k('list.js addRows', { dom: 12000 }), 'dom-size');
  assert.strictEqual(k('drawing the page', { dom: 12000 }), 'dom-size');
  assert.strictEqual(k('drawing the page', { anim_area: 0.9 }), 'large-animation');
  assert.strictEqual(k('drawing the page', {}), 'rendering');
  assert.strictEqual(k('app.js tick', {}), 'long-script');
  assert.strictEqual(k(A.BACKGROUND, {}), 'background');
});

test('forced layout carried by the cause makes it layout thrash', () => {
  const [s] = A.sources([drop({ causes: [{ what: 'grid.js update', ms: 200, layout: 150 }] })]);
  assert.strictEqual(s.kind, 'layout-thrash');
  assert.match(s.fix, /Read everything first, then write/);
});

test('the advice names the element count', () => {
  assert.match(A.advice('drawing the page', { dom: 15234 }), /15,234 elements/);
});

test('the old field name "app" is read as the view', () => {
  const [s] = A.sources([{ t: 1, fps: 30, worst: 50, app: 'Shop', causes: [{ what: 'x.js', ms: 40 }] }]);
  assert.strictEqual(s.view, 'Shop');
});

test('kinds() sums the sources by kind', () => {
  const ks = A.kinds([drop({ causes: [{ what: 'a.js draw', ms: 50 }] }), drop({ causes: [{ what: 'b.js render', ms: 30 }] }), drop({ causes: [{ what: 'c.js', ms: 10 }] })]);
  assert.deepStrictEqual(ks.map((k) => [k.kind, k.ms, k.sources]), [['canvas-loop', 80, 2], ['long-script', 10, 1]]);
});

test('summary averages the minutes', () => {
  const s = A.summary([], [{ t: 1, avg: 60, low: 58, red: 0 }, { t: 2, avg: 50, low: 20, red: 6 }]);
  assert.strictEqual(s.avg_fps, 55); assert.strictEqual(s.red_seconds, 6); assert.strictEqual(s.drops, 0);
});

test('the sample history: drawing the page leads, background set apart, report text', () => {
  const h = JSON.parse(fs.readFileSync(path.join(__dirname, '..', 'examples', 'sample-history.json'), 'utf8'));
  const ss = A.sources(h.drops);
  assert.strictEqual(ss[0].what, 'drawing the page');
  assert.ok(ss[0].share > 50);
  const s = A.summary(h.drops, h.minutes);
  assert.strictEqual(s.drops + s.background, h.drops.length);
  assert.ok(s.background > 0);
  const text = A.report(h);
  assert.match(text, /^\d+ stutters, /);
  assert.match(text, /1\. drawing the page/);
});

test('ignores junk', () => {
  assert.deepStrictEqual(A.sources([null, undefined]), []);
  const [s] = A.sources([{ fps: 'x', worst: 'y', causes: [{ ms: 5 }] }]);
  assert.strictEqual(s.what, 'drawing the page');
});

test('a full-size canvas drawn while not seen is its own cause, with its fix', () => {
  const big = [{ el: 'div.map', w: 2880, h: 1800, mb: 19.8, seen: 'covered' }, { el: 'canvas#bg', w: 1440, h: 900, mb: 4.9, seen: 'on screen' }];
  const [s] = A.sources([drop({ worst: 200, canvas_mb: 31.2, big_canvases: big })]);
  assert.strictEqual(s.kind, 'hidden-canvas');
  assert.ok(s.fix.includes('div.map (2880x1800, 19.8 MB, covered)'));
  assert.ok(s.fix.includes('31 MB of canvases'));
  const [t] = A.sources([drop({ big_canvases: [{ el: 'c', w: 2880, h: 1800, mb: 19.8, seen: 'on screen' }] })]);
  assert.strictEqual(t.kind, 'rendering');
});
