/* stutters.js - one named function per kind of stutter, so the counter can name each one.
 * Each runs straight from its button's click listener, so the browser reports it by this file and the function's name. */
'use strict';
function busy(ms) { const t = performance.now(); let x = 0; while (performance.now() - t < ms) x += Math.sqrt(x + 1); return x; }

// A long script: 400 ms of arithmetic in one go.
function heavyComputation() {
  let primes = 0;
  const t = performance.now();
  for (let n = 2; performance.now() - t < 400; n++) { let p = true; for (let d = 2; d * d <= n; d++) if (n % d === 0) { p = false; break; } if (p) primes++; }
  document.getElementById('out').textContent = primes + ' primes found';
}

// Layout thrash: change a box, then read a size, so the browser lays the page out again each time.
function thrashLayout() {
  const box = document.getElementById('boxes'), kids = box.children, t = performance.now();
  let i = 0, h = 0;
  while (performance.now() - t < 300) {
    kids[i % kids.length].style.width = (40 + (i % 50)) + 'px';
    h += box.offsetHeight;                                   // forces layout
    i++;
  }
  document.getElementById('out').textContent = i + ' forced layouts';
}

// Parsing a large JSON on the main thread.
let bigJson = '';
function parseBigJson() {
  if (!bigJson) bigJson = JSON.stringify(Array.from({ length: 60000 }, (_, i) => ({ id: i, name: 'item ' + i, tags: ['a', 'b', 'c'], v: Math.random() })));
  const t = performance.now(); let n = 0;
  while (performance.now() - t < 300) { JSON.parse(bigJson); n++; }
  document.getElementById('out').textContent = n + ' parses of ' + Math.round(bigJson.length / 1024) + ' KB';
}

// A canvas loop that draws far too much every frame, for 3 seconds.
let particlesUntil = 0;
function drawParticles() {
  const c = document.getElementById('cv'), g = c.getContext('2d');
  if (!particlesUntil) particlesUntil = performance.now() + 3000;
  g.clearRect(0, 0, c.width, c.height);
  for (let i = 0; i < 60000; i++) { g.fillStyle = 'hsl(' + (i % 360) + ',80%,60%)'; g.fillRect(Math.random() * c.width, Math.random() * c.height, 2, 2); }
  if (performance.now() < particlesUntil) requestAnimationFrame(drawParticles); else particlesUntil = 0;
}
function startParticles() { if (!particlesUntil) requestAnimationFrame(drawParticles); }

// Too many elements: 12,000 rows added at once.
function addManyNodes() {
  const list = document.getElementById('list'), f = document.createDocumentFragment();
  for (let i = 0; i < 12000; i++) { const li = document.createElement('li'); li.innerHTML = '<b>Row ' + i + '</b> <span>' + 'x'.repeat(i % 30) + '</span>'; f.appendChild(li); }
  list.appendChild(f);
  document.getElementById('out').textContent = document.getElementsByTagName('*').length.toLocaleString() + ' elements on the page';
}
function clearNodes() { document.getElementById('list').replaceChildren(); document.getElementById('out').textContent = 'rows removed'; }

// A full-screen animation of blur and shadow, for 4 seconds.
function animateLargeArea() {
  const veil = document.getElementById('veil');
  veil.style.display = 'block';
  const a = veil.animate([{ filter: 'blur(0px)', boxShadow: 'inset 0 0 0 rgba(0,0,0,0)' }, { filter: 'blur(24px)', boxShadow: 'inset 0 0 300px rgba(255,80,120,.6)' }],
    { duration: 800, iterations: 5, direction: 'alternate' });
  a.onfinish = () => { veil.style.display = 'none'; };
}

// Opening a view: marked with NoMoreLagSpikes.markOpen / markShown / markReady; building it holds the page for 350 ms.
function openReportsView() {
  NoMoreLagSpikes.markOpen('Reports');
  setTimeout(function buildReportsView() {
    busy(350);
    document.getElementById('out').textContent = 'Reports view shown';
    NoMoreLagSpikes.markShown('Reports');
    setTimeout(() => { busy(120); NoMoreLagSpikes.markReady('Reports'); }, 200);
  }, 30);
}

// A slow Python call: the page waits (a synchronous request, so it freezes) while the demo server's Python spends
// 400 ms in slow_report(). The server names that function and attaches it to the spike.
function askServer() {
  const out = document.getElementById('out');
  if (!new URLSearchParams(location.search).has('server')) {
    out.textContent = 'Needs the Python server: python3 python/nomorelagspikes.py --serve 8765, then open demo.html?server';
    return;
  }
  const x = new XMLHttpRequest();
  x.open('GET', '/demo/slow?ms=400', false);
  x.send();
  out.textContent = 'the server answered: ' + x.responseText;
}

// An animation of layout properties: the width of the box grid, for 4 seconds; each frame lays the page out again.
function animateLayout() {
  const box = document.getElementById('boxes');
  box.animate([{ width: '100%' }, { width: '30%' }], { duration: 1000, iterations: 4, direction: 'alternate' });
}
