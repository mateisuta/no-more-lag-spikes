#!/usr/bin/env python3
"""python3 test/test_browser.py   - examples/demo.html in Chromium (Playwright), served by the Python reference server
(python/nomorelagspikes.py, with its Python sampler): the counter counts, each button's spike is kept as a drop naming
its function and kind, opening times are measured, the slow Python call is named as a Python cause (slow_report) with a
process snapshot, a running layout animation is recorded, another busy program is named, the reports reach the server,
the panel opens with the advice, examples/report.html ranks the sample history. Also writes docs/screenshot.png.
Needs: pip install playwright && playwright install chromium."""
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.request
import json

from playwright.sync_api import sync_playwright

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "python"))
import nomorelagspikes as N  # noqa: E402

SHOT = os.path.join(ROOT, "docs", "screenshot.png")


class Demo(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.dir = tempfile.mkdtemp(prefix="nmls-browser-")
        cls.httpd = N.make_server(0, cls.dir, ROOT)
        threading.Thread(target=cls.httpd.serve_forever, daemon=True).start()
        cls.base = "http://127.0.0.1:%d" % cls.httpd.server_address[1]
        cls.pw = sync_playwright().start()
        cls.browser = cls.pw.chromium.launch()
        cls.page = cls.browser.new_page(viewport={"width": 1280, "height": 900})
        cls.errors = []
        cls.page.on("pageerror", lambda e: cls.errors.append(str(e)))
        cls.page.goto(cls.base + "/examples/demo.html?server")
        cls.page.wait_for_function("NoMoreLagSpikes.state().seconds >= 3", timeout=15000)

    @classmethod
    def tearDownClass(cls):
        cls.browser.close()
        cls.pw.stop()
        cls.httpd.shutdown()
        cls.httpd.server_close()
        shutil.rmtree(cls.dir, ignore_errors=True)

    def trigger(self, button, fn, timeout=8000):
        """Press a button and wait for a drop naming fn. Returns that drop."""
        p = self.page
        time.sleep(1.2)                                    # let the counter go back to green, so seconds do not merge
        since = p.evaluate("Date.now()")
        p.click(button)
        find = "([fn, t]) => NoMoreLagSpikes.drops.find((d) => d.t >= t && d.causes.some((c) => c.what.includes(fn)))"
        p.wait_for_function(find, arg=[fn, since], timeout=timeout)
        return p.evaluate(find, [fn, since])

    def kind_of(self, fn):
        return self.page.evaluate("(fn) => (NoMoreLagSpikesAnalyze.sources(NoMoreLagSpikes.drops, 99).find((s) => s.what.includes(fn)) || {}).kind", fn)

    def test_01_counts_while_idle(self):
        st = self.page.evaluate("NoMoreLagSpikes.state()")
        self.assertEqual(st["api"], "long-animation-frame")
        self.assertGreaterEqual(st["fps"], 30)
        self.assertTrue(self.page.is_visible("#fpsd"))
        self.assertTrue(self.page.evaluate("window.FpsDoctor === window.NoMoreLagSpikes"))   # the old name still works
        box = self.page.locator("#fpsd").bounding_box()
        self.assertGreater(box["x"], 1280 - 120)           # top right
        self.assertLess(box["y"], 40)

    def test_02_long_script(self):
        d = self.trigger("#b-script", "heavyComputation")
        self.assertLess(d["fps"], 57)
        self.assertGreaterEqual(d["worst"], 300)
        top = max(d["causes"], key=lambda c: c["ms"])
        self.assertEqual(top["what"], "stutters.js heavyComputation")
        self.assertGreaterEqual(top["ms"], 350)
        self.assertEqual(d["view"], "demo")
        self.assertGreater(d["dom"], 600)
        self.assertGreater(d["span"], 900)
        self.assertGreater(d["pt"], 0)
        self.assertEqual(self.kind_of("heavyComputation"), "long-script")

    def test_03_layout_thrash(self):
        d = self.trigger("#b-layout", "thrashLayout")
        c = next(c for c in d["causes"] if "thrashLayout" in c["what"])
        self.assertGreater(c.get("layout", 0), 20, c)
        self.assertEqual(self.kind_of("thrashLayout"), "layout-thrash")

    def test_04_json(self):
        self.trigger("#b-json", "parseBigJson")
        self.assertEqual(self.kind_of("parseBigJson"), "json-parse")

    def test_05_canvas_loop(self):
        self.trigger("#b-canvas", "drawParticles")
        self.assertEqual(self.kind_of("drawParticles"), "canvas-loop")
        time.sleep(3)

    def test_06_opening(self):
        d = self.trigger("#b-open", "buildReportsView")
        self.assertTrue(d["opening"])
        self.page.wait_for_function("NoMoreLagSpikes.opens.length && NoMoreLagSpikes.opens[0].ready != null", timeout=5000)
        o = self.page.evaluate("NoMoreLagSpikes.opens[0]")
        self.assertEqual(o["name"], "Reports")
        self.assertGreaterEqual(o["shown"], 350)
        self.assertGreaterEqual(o["ready"], o["shown"] + 200)

    def test_07_python_cause_and_processes(self):
        """The page waits on the server; the server's sampler names slow_report and the server adds the busiest processes."""
        p = self.page
        self.trigger("#b-python", "askServer")
        p.wait_for_function("NoMoreLagSpikes.drops.some((d) => d.python && d.python.some((x) => x.what.includes('slow_report')))", timeout=8000)
        d = p.evaluate("NoMoreLagSpikes.drops.find((d) => d.python && d.python.some((x) => x.what.includes('slow_report')))")
        py = [x for x in d["python"] if not x["steady"]][0]      # steady: busy all along (the test's own Playwright threads)
        self.assertEqual(py["what"], "nomorelagspikes.py slow_report")
        self.assertGreaterEqual(py["ms"], 250)
        self.assertEqual(py["hint"], "json")
        self.assertIn("process_request_thread", py["thread"])
        self.assertTrue(d["processes"], "no process snapshot")
        self.assertTrue(all(x["name"] and "cpu" in x for x in d["processes"]))
        self.assertLess(d["ps_after"], 5000)
        s = p.evaluate("NoMoreLagSpikesAnalyze.sources(NoMoreLagSpikes.drops, 99).find((s) => s.what.includes('slow_report'))")
        self.assertEqual(s["kind"], "python")
        self.assertIn("orjson", s["fix"])
        self.assertIn("slow_report", p.inner_text("#srcs"))           # the demo's list redrew with the server's answer

    def test_08_layout_animation(self):
        p = self.page
        p.click("#b-lanim")
        time.sleep(0.3)
        d = self.trigger("#b-script", "heavyComputation")
        a = next((a for a in d["anims"] if a["el"] == "div#boxes"), None)
        self.assertIsNotNone(a, d["anims"])
        self.assertEqual((a["props"], a["layout"], a["cost"], a["ms"]), (["width"], True, "layout", 1000))
        self.assertEqual(p.evaluate("NoMoreLagSpikesAnalyze.classify('drawing the page', {anim_layout: 'div#boxes (width)'})"), "layout-animation")
        time.sleep(3)

    def test_09_other_program(self):
        """Another program uses a core; a short page script stutters: the spike names the other program."""
        p = self.page
        hog = subprocess.Popen([sys.executable, "-c", "while True: pass"])
        try:
            time.sleep(2.5)                                # ps on macOS averages %CPU over the last seconds
            since = p.evaluate("Date.now()")
            find = "(t) => NoMoreLagSpikes.drops.find((d) => d.t > t && d.processes)"
            for attempt in range(4):                       # a 90 ms burst split over two seconds may not turn one red
                time.sleep(1.2)
                p.evaluate("requestAnimationFrame(function shortBurstForTest() { busy(90); })")
                try:
                    p.wait_for_function(find, arg=since, timeout=4000)
                    break
                except Exception:  # noqa: BLE001 - try again
                    if attempt == 3:
                        raise
            d = p.evaluate(find, since)
        finally:
            hog.kill()
            hog.wait()
        self.assertIn(hog.pid, [x["pid"] for x in d["processes"]], d["processes"])
        top = p.evaluate("(d) => NoMoreLagSpikesAnalyze.topCause(d)", d)
        self.assertTrue(top["what"].startswith("another program: "), (top, d["processes"], d["causes"]))
        self.assertEqual(p.evaluate("(d) => NoMoreLagSpikesAnalyze.sources([d])[0].kind", d), "other-process")

    def test_10_reports_reach_the_server(self):
        p = self.page
        p.evaluate("NoMoreLagSpikes.flush()")
        p.wait_for_function("NoMoreLagSpikes.queued().drops.length === 0", timeout=8000)
        h = json.load(urllib.request.urlopen(self.base + "/fps?hours=1", timeout=10))
        self.assertGreaterEqual(h["summary"]["drops"], 6)
        self.assertIn("python", [s["kind"] for s in h["sources"]])
        self.assertTrue(any(d.get("anims") for d in h["drops"]))

    def test_11_panel_and_screenshot(self):
        p = self.page
        time.sleep(1.5)
        p.click("#fpsd")
        self.assertTrue(p.is_visible("#fpsdp"))
        txt = p.inner_text("#fpsdp")
        self.assertIn("What held the page", txt)
        self.assertIn("heavyComputation", txt)
        self.assertIn("Python: nomorelagspikes.py slow_report", txt)
        self.assertIn("Busiest: ", txt)
        self.assertIn("Animating: div#boxes width (layout)", txt)
        self.assertIn("Reports", txt)
        os.makedirs(os.path.dirname(SHOT), exist_ok=True)
        p.screenshot(path=SHOT)
        p.keyboard.press("Escape")
        self.assertFalse(p.is_visible("#fpsdp"))

    def test_12_no_page_errors(self):
        self.assertEqual(self.errors, [])

    def test_report_page(self):
        p = self.browser.new_page(viewport={"width": 1100, "height": 900})
        p.goto(self.base + "/examples/report.html")
        p.wait_for_selector(".src")
        self.assertEqual(p.inner_text(".src b"), "drawing the page")
        self.assertGreater(p.locator(".src").count(), 10)
        self.assertGreater(p.locator("#ch line").count(), 300)
        p.click(".src")
        self.assertIn("fps", p.inner_text(".src.open .drops"))
        p.screenshot(path=os.path.join(ROOT, "docs", "report.png"))
        # the server's own history: a Python cause with its function, programs and animations per spike
        p.goto(self.base + "/examples/report.html?src=/fps%3Fhours%3D1")
        p.wait_for_selector(".src")
        row = p.locator(".src", has_text="slow_report").first
        row.click()
        txt = row.inner_text()
        self.assertIn("python", txt)
        self.assertIn("Python: nomorelagspikes.py slow_report", txt)
        self.assertIn("Busiest programs: ", txt)
        p.close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
