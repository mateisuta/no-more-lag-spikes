# Roadmap

The repository is private until the list at the end is done.

## Done

- [x] 0.1: the FPS counter, spikes with the page's scripts (Long Animation Frames), layout thrash, drawing, opening views
  and page context; causes ranked with advice; the same analysis in Python; Store and a reference server.
- [x] 0.2, renamed **No More Lag Spikes** (`fps-doctor` names kept as aliases):
  - [x] the Python functions busy at each spike: a sampler of the server's threads (`watch()`), idle waits left out,
    the browser's clock mapped to the server's, cause kind `python` with advice by what the function calls;
  - [x] WSGI and ASGI middleware, Flask and FastAPI examples;
  - [x] the busiest programs at each spike (psutil, /proc, ps, wmic/tasklist), cause kind `other-process`;
  - [x] the running animations at each spike (element, properties, layout or compositor), cause kind `layout-animation`;
  - [x] spikes reported within a second; the server's answer added to the drops in the panel; per-spike details in
    the panel and in report.html.

## Next

1. **Firefox and Safari.** No Long Animation Frames there. Fall back to wrapping the app's own entry points while a red
   second is running (event listeners, timers, `requestAnimationFrame` callbacks) to name the slow ones, and to
   `PerformanceObserver('event')` (Event Timing) where it exists. Measure what the wrapping costs before shipping it.
2. **Python beyond the server process.** Sample other Python processes of the app (multiprocessing workers, Celery or
   RQ workers) through a small agent that sends its busy functions to the server; and desktop Python apps with a web view
   (pywebview, Electron with a Python backend) where Python and the page share the machine.
3. **Programs per second, not per report.** A light background snapshot every few seconds while spikes happen, so the
   programs of a spike are the ones of its own second; test on Windows.
4. **Screens above 60 Hz.** Find the refresh rate (median frame gap over the first seconds) and set the target from it,
   instead of a fixed 57.
5. **Framework adapters**, each a few lines:
   - React: `<NoMoreLagSpikes />` and `useLagSpikesView(name)`, naming drops by route; mark opens from `Suspense` boundaries.
   - Vue: a plugin that names drops by `router.currentRoute` and marks opens on route changes.
   - Svelte, Angular, plain routers (`history.pushState`) after that.
   - Django: a ready app with the middleware and a page for the history.
6. **Budget mode for CI.** A Playwright script (`no-more-lag-spikes-ci`) that runs a list of user flows, collects the
   spikes and fails the build when a budget is broken (`--max-lost-ms 500 --max-drops 3 --no-kind layout-thrash`), with a
   JSON and a Markdown summary for the pull request. Compare with the main branch's last run to flag regressions.
7. **Better names.** Source maps for minified bundles (map `chunk-3f2a.js:1:48211` back to a file and function).
8. **Interaction latency.** Keep INP-like numbers (Event Timing) next to the drops: a spike on a press matters more
   than one while idle.
9. **More recognised causes.** Garbage collection pauses (heap drops between samples), image decoding (large images
   entering the viewport), style recalculation from big selectors, third-party scripts (by origin), Python's own GC
   (`gc.callbacks`).
10. **The panel.** Light theme, keyboard navigation, a copy button that puts a report in the clipboard.

## Packaging

- npm: `no-more-lag-spikes` with an ESM build, a UMD build, TypeScript types (`.d.ts`) and the analyzer as
  `no-more-lag-spikes/analyze`.
- PyPI: `no-more-lag-spikes` (module `nomorelagspikes`) with the `no-more-lag-spikes` command (report and reference
  server), `psutil` as an optional extra.
- A CDN line in the README (jsDelivr) once on npm.

## Before going public

- [ ] Check the npm and PyPI names (`no-more-lag-spikes`) are free (rename if not), reserve them.
- [ ] Firefox and Safari fallback, or the README says clearly what they get (it says what they get now; no fallback yet).
- [ ] Types (`.d.ts`) and the ESM build tested in Vite, webpack and Next.js.
- [ ] One adapter (React) done and tested.
- [ ] The middleware tested inside real Flask, Django and FastAPI apps (only the examples' FastAPI one was run, with
      its test client; Flask not run).
- [ ] Windows: the process snapshot (wmic, tasklist, psutil) run on a real Windows machine.
- [ ] CI on GitHub Actions: Node and Python tests, the Playwright test in Chromium.
- [ ] Run it for a week in a real app; look at false positives (background seconds, tab switches, sleep, steady Python
      threads, other programs blamed during rendering).
- [ ] Measure the counter's and the sampler's own cost (frames, CPU) and write it in the README.
- [ ] Sample data: check again that it holds no names, paths or anything private.
- [ ] CONTRIBUTING.md, CHANGELOG.md, issue templates, a code of conduct.
- [ ] A security note: the reference server is for local use; reports come from browsers and are bounded but untrusted;
      the report's answer and the history show process names and Python file names, so keep the endpoint private.
- [ ] Version 1.0.0 tag and release notes.
