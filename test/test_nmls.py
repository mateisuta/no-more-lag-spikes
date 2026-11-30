#!/usr/bin/env python3
"""python3 -m unittest discover -s test -p 'test_nmls*.py'   - python/nomorelagspikes.py (analysis, the Python sampler,
the process snapshot, the Store, the server and the WSGI/ASGI middleware), and its agreement with src/analyze.js."""
import asyncio
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "python"))
import nomorelagspikes as F  # noqa: E402

SAMPLE = os.path.join(ROOT, "examples", "sample-history.json")


def drop(**o):
    d = {"t": 1000, "fps": 40, "worst": 120, "view": "Home", "opening": False, "causes": []}
    d.update(o)
    return d


class GraphicsMemory(unittest.TestCase):
    """A full-size canvas drawn while it is not seen, and the browser's GPU process memory."""

    def test_hidden_canvas_is_its_own_cause_with_its_fix(self):
        big = [{"el": "div.map", "w": 2880, "h": 1800, "mb": 19.8, "seen": "covered"}, {"el": "canvas#bg", "w": 1440, "h": 900, "mb": 4.9, "seen": "on screen"}]
        [s] = F.sources([drop(worst=200, canvas_mb=31.2, big_canvases=big)])
        self.assertEqual(s["kind"], "hidden-canvas")
        self.assertIn("div.map (2880x1800, 19.8 MB, covered)", s["fix"])
        self.assertIn("31 MB of canvases", s["fix"])
        [s] = F.sources([drop(causes=[{"what": "map.js draw", "ms": 90}], big_canvases=big)])
        self.assertEqual(s["kind"], "hidden-canvas")

    def test_a_seen_or_small_canvas_is_not_flagged(self):
        on = [{"el": "canvas", "w": 2880, "h": 1800, "mb": 19.8, "seen": "on screen"}, {"el": "x", "w": 1000, "h": 1000, "mb": 3.8, "seen": "hidden"}]
        self.assertEqual(F.hidden_canvas({"big_canvases": on}), "")
        [s] = F.sources([drop(big_canvases=on)])
        self.assertEqual(s["kind"], "rendering")

    def test_clean_drop_keeps_the_canvases_and_gpu_bounded(self):
        d = F.clean_drop(drop(canvas_mb=1e12, big_canvases=[{"el": "<b>x</b>" * 50, "w": -3, "h": 9e9, "mb": 5, "seen": "covered"}] * 9,
                              gpu={"pid": 12, "name": "Helper", "mb": 6739, "how": "footprint"}))
        self.assertEqual(len(d["big_canvases"]), 5)
        self.assertLessEqual(len(d["big_canvases"][0]["el"]), 80)
        self.assertEqual(d["big_canvases"][0]["w"], 0)
        self.assertEqual(d["gpu"]["mb"], 6739)
        self.assertLessEqual(d["canvas_mb"], 1e7)

    def test_parse_footprint(self):
        self.assertEqual(F.parse_footprint("Electron Helper [123]: 64-bit    Footprint: 16 GB (16384 bytes per page)"), 16384)
        self.assertEqual(F.parse_footprint("Footprint: 6739 MB"), 6739)
        self.assertEqual(F.parse_footprint("Footprint: 2048 KB"), 2)
        self.assertIsNone(F.parse_footprint("nothing here"))

    def test_graphics_trend(self):
        self.assertIsNone(F.graphics([drop()]))
        g = F.graphics([drop(t=3, gpu={"mb": 6739}), drop(t=1, gpu={"mb": 1347}), drop(t=2, gpu={"mb": 4605})])
        self.assertEqual(g, {"first": 1347, "last": 6739, "max": 6739, "climb": 5392})

    def test_gpu_memory_answers_or_says_none(self):
        g = F.gpu_memory(max_age=0)
        self.assertTrue(g is None or (g["mb"] >= 0 and g["how"] in ("footprint", "resident")))


class Analyze(unittest.TestCase):
    def test_groups_and_ranks(self):
        ss = F.sources([drop(causes=[{"what": "app.js render", "ms": 80}, {"what": "drawing the page", "ms": 40}]),
                        drop(causes=[{"what": "app.js render", "ms": 70}]),
                        drop(causes=[{"what": "chat.js poll", "ms": 300}]),
                        drop(view="Settings", causes=[{"what": "app.js render", "ms": 50}])])
        self.assertEqual([(s["view"], s["what"], s["ms"], s["drops"]) for s in ss],
                         [("Home", "chat.js poll", 300, 1), ("Home", "app.js render", 150, 2), ("Settings", "app.js render", 50, 1)])
        self.assertEqual(ss[0]["share"], 60)

    def test_background_last(self):
        bg = drop(fps=1, worst=1000)
        self.assertTrue(F.background(bg))
        ss = F.sources([bg, drop(causes=[{"what": "a.js", "ms": 20}])])
        self.assertEqual([s["kind"] for s in ss], ["long-script", "background"])
        self.assertEqual(F.summary([bg, drop()])["background"], 1)

    def test_kinds(self):
        k = F.classify
        self.assertEqual(k("app.js thrash", {"layout": 200, "ms": 300}), "layout-thrash")
        self.assertEqual(k("app.js parseBigJson"), "json-parse")
        self.assertEqual(k("scene.js drawParticles"), "canvas-loop")
        self.assertEqual(k("api.js fetchAll"), "loading")
        self.assertEqual(k("views.js build", {"opening": 3, "drops": 4}), "opening")
        self.assertEqual(k("drawing the page", {"dom": 12000}), "dom-size")
        self.assertEqual(k("drawing the page", {"anim_area": 0.9}), "large-animation")
        self.assertEqual(k("drawing the page"), "rendering")
        self.assertEqual(k("app.js tick"), "long-script")
        self.assertIn("15,234 elements", F.advice("drawing the page", {"dom": 15234}))

    def test_report_text(self):
        with open(SAMPLE) as fh:
            h = json.load(fh)
        text = F.report(h)
        self.assertRegex(text, r"^\d+ stutters, ")
        self.assertIn("1. drawing the page", text)


class Keep(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="fpsd-")

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def test_save_cleans_and_history_reads(self):
        st = F.Store(self.dir)
        now = 1_800_000_000_000
        r = st.save({"drops": [drop(t=now - 1000, causes=[{"what": "x.js  go\n", "ms": "45", "layout": 30, "kind": "event-listener"}],
                                    dom=9e99, extra="dropped"), "junk"],
                     "minutes": [{"t": now - 2000, "avg": 58.44, "low": 50, "red": 99}]})
        self.assertEqual(r, {"ok": True, "drops": 1, "minutes": 1, "spikes": []})
        h = st.history(hours=1, now_ms=now)
        d = h["drops"][0]
        self.assertEqual(d["causes"], [{"what": "x.js go", "ms": 45, "layout": 30, "kind": "event-listener"}])
        self.assertEqual(d["dom"], 10_000_000)
        self.assertNotIn("extra", d)
        self.assertEqual(h["minutes"][0]["red"], 60)
        self.assertEqual(h["minutes"][0]["avg"], 58.4)
        self.assertEqual(h["sources"][0]["what"], "x.js go")
        self.assertEqual(st.history(hours=1, now_ms=now + 7200e3)["drops"], [])

    def test_rotates(self):
        st = F.Store(self.dir)
        old = F.ROTATE
        F.ROTATE = 100
        try:
            for i in range(3):
                st.save({"drops": [drop(t=i + 1)]})
        finally:
            F.ROTATE = old
        self.assertTrue(os.path.exists(os.path.join(self.dir, "drops.jsonl.old")))
        self.assertEqual(len(F.load(self.dir)["drops"]), 2)   # one .old is kept: the oldest row went with the second rotation

    def test_server_round_trip(self):
        import http.server
        srv = {}

        def run():
            orig = http.server.ThreadingHTTPServer.serve_forever

            def grab(self, *a, **k):
                srv["s"] = self
                return orig(self, *a, **k)
            http.server.ThreadingHTTPServer.serve_forever = grab
            try:
                F.serve(0, self.dir)
            finally:
                http.server.ThreadingHTTPServer.serve_forever = orig
        th = threading.Thread(target=run, daemon=True)  # serve() blocks: grab the server it makes
        th.start()
        for _ in range(100):
            if "s" in srv:
                break
            threading.Event().wait(0.05)
        port = srv["s"].server_address[1]
        try:
            body = json.dumps({"drops": [drop(t=time.time() * 1000, causes=[{"what": "a.js", "ms": 300}])]}).encode()
            req = urllib.request.Request("http://127.0.0.1:%d/fps" % port, body, {"Content-Type": "application/json"})
            self.assertEqual(json.load(urllib.request.urlopen(req, timeout=5))["drops"], 1)
            h = json.load(urllib.request.urlopen("http://127.0.0.1:%d/fps?hours=1" % port, timeout=5))
            self.assertEqual(h["sources"][0]["what"], "a.js")
            page = urllib.request.urlopen("http://127.0.0.1:%d/examples/demo.html" % port, timeout=5).read()
            self.assertIn(b"NoMoreLagSpikes.start", page)
            slow = json.load(urllib.request.urlopen("http://127.0.0.1:%d/demo/slow?ms=60" % port, timeout=5))
            self.assertGreater(slow["encoded"], 0)
        finally:
            srv["s"].shutdown()



def crunch_numbers_for_test(seconds):
    """Pure Python work, so the sampler sees this function."""
    end = time.time() + seconds
    x = 0
    while time.time() < end:
        for i in range(1000):
            x += i * i
    return x


def encode_for_test(seconds):
    end = time.time() + seconds
    rows = [{"id": i, "v": [i] * 5} for i in range(2000)]
    while time.time() < end:
        json.dumps(rows)


def query_for_test(seconds):
    import sqlite3
    db = sqlite3.connect(":memory:")
    end = time.time() + seconds
    while time.time() < end:
        db.execute("WITH RECURSIVE c(x) AS (SELECT 1 UNION ALL SELECT x + 1 FROM c WHERE x < 200000) SELECT sum(x) FROM c").fetchone()
    db.close()


def sleeping_for_test(seconds):
    time.sleep(seconds)


def waiting_for_test(seconds):
    cv = threading.Condition()
    with cv:
        cv.wait(seconds)


def in_thread(fn, seconds, name):
    th = threading.Thread(target=fn, args=(seconds,), name=name, daemon=True)
    th.start()
    return th


class Renamed(unittest.TestCase):
    def test_old_module_name_is_the_same_module(self):
        import fps_doctor
        self.assertIs(fps_doctor, F)
        out = subprocess.run([sys.executable, os.path.join(ROOT, "python", "fps_doctor.py"), SAMPLE], capture_output=True, text=True, timeout=30)
        self.assertRegex(out.stdout, r"^\d+ stutters, ")


class NewCauses(unittest.TestCase):
    """The Python function the page waited on, another program on the CPU, an animation of layout properties."""

    def test_python_function_the_page_waited_on(self):
        d = drop(causes=[{"what": "stutters.js askServer", "ms": 420}],
                 python=[{"what": "app.py helper", "ms": 60}, {"what": "app.py slow_report", "ms": 400, "hint": "json", "thread": "Thread-3"}])
        [s] = F.sources([d])
        self.assertEqual((s["what"], s["kind"], s["ms"], s["python"], s["hint"]), ("app.py slow_report", "python", 400, 1, "json"))
        self.assertIn("orjson", s["fix"])
        self.assertIn("off the request path", F.kinds([dict(d, python=[{"what": "app.py slow_report", "ms": 400}])])[0]["fix"])

    def test_python_advice_by_what_it_calls(self):
        for hint, words in [("db", "index"), ("http", "timeout"), ("re", "compile the pattern"), ("image", "resize"), ("data", "precompute")]:
            [s] = F.sources([drop(python=[{"what": "app.py work", "ms": 300, "hint": hint}])])
            self.assertEqual(s["kind"], "python")
            self.assertIn(words, s["fix"], hint)

    def test_python_too_short_or_steady_is_not_the_cause(self):
        [s] = F.sources([drop(causes=[{"what": "a.js go", "ms": 400}], python=[{"what": "app.py tick", "ms": 100}])])
        self.assertEqual(s["what"], "a.js go")
        [s] = F.sources([drop(python=[{"what": "app.py loop", "ms": 900, "steady": True}])])
        self.assertEqual(s["what"], "drawing the page")
        [s] = F.sources([drop(python=[{"what": "app.py tiny", "ms": 30}])])
        self.assertEqual(s["what"], "drawing the page")

    def test_another_program_on_the_cpu(self):
        procs = [{"name": "Chrome Helper", "cpu": 40, "browser": True}, {"name": "ffmpeg", "cpu": 180}, {"name": "python3", "cpu": 20, "self": True}]
        [s] = F.sources([drop(worst=90, processes=procs)])
        self.assertEqual((s["what"], s["kind"], s["other"]), ("another program: ffmpeg", "other-process", 1))
        self.assertIn("(ffmpeg)", s["fix"])
        # a long page script, the browser being the busiest, or the system's window server: not another program
        self.assertEqual(F.sources([drop(causes=[{"what": "a.js go", "ms": 300}], processes=procs)])[0]["kind"], "long-script")
        self.assertEqual(F.sources([drop(processes=[{"name": "Chromium", "cpu": 300, "browser": True}, procs[1]])])[0]["kind"], "rendering")
        self.assertEqual(F.sources([drop(processes=[{"name": "WindowServer", "cpu": 120, "system": True}])])[0]["kind"], "rendering")

    def test_layout_animation(self):
        anims = [{"el": "div#veil", "props": ["filter"], "layout": False, "cost": "paint"},
                 {"el": "div#bar.wide", "props": ["width", "left"], "layout": True, "cost": "layout"}]
        [s] = F.sources([drop(anims=anims)])
        self.assertEqual((s["kind"], s["anim_layout"]), ("layout-animation", "div#bar.wide (width, left)"))
        self.assertIn("An animation on div#bar.wide (width, left) changes layout", s["fix"])
        self.assertEqual(F.sources([drop(anims=anims[:1])])[0]["kind"], "rendering")


class Sampler(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.w = F.Watcher(interval=0.005, keep=30).start()
        time.sleep(0.05)

    @classmethod
    def tearDownClass(cls):
        cls.w.stop()

    def test_names_the_busy_function_not_the_waits(self):
        sl = in_thread(sleeping_for_test, 0.6, "sleeper")
        wt = in_thread(waiting_for_test, 0.6, "waiter")
        t0 = time.time()
        in_thread(crunch_numbers_for_test, 0.3, "cruncher").join()
        t1 = time.time()
        sl.join()
        wt.join()
        busy = self.w.busy(t0 - 0.05, t1 + 0.05)
        top = busy[0]
        self.assertEqual(top["what"], "test_nmls.py crunch_numbers_for_test")
        self.assertEqual(top["thread"], "cruncher")
        self.assertGreaterEqual(top["ms"], 200)
        self.assertLessEqual(top["ms"], 450)
        self.assertGreater(top["samples"], 10)
        self.assertFalse(top["steady"])
        names = " ".join(b["what"] for b in busy)
        self.assertNotIn("sleeping_for_test", names)
        self.assertNotIn("waiting_for_test", names)
        self.assertNotIn("wait", names)

    def test_hints_from_what_the_function_calls(self):
        t0 = time.time()
        in_thread(encode_for_test, 0.25, "enc").join()
        t1 = time.time()
        in_thread(query_for_test, 0.25, "q").join()
        t2 = time.time()
        a = self.w.busy(t0, t1)[0]
        b = self.w.busy(t1, t2)[0]
        self.assertEqual((a["what"], a["hint"]), ("test_nmls.py encode_for_test", "json"))
        self.assertEqual((b["what"], b["hint"]), ("test_nmls.py query_for_test", "db"))
        self.assertGreaterEqual(b["ms"], 150)

    def test_nothing_outside_the_window(self):
        t0 = time.time()
        in_thread(crunch_numbers_for_test, 0.2, "c2").join()
        self.assertEqual([b for b in self.w.busy(t0 - 5, t0 - 4) if "crunch" in b["what"]], [])

    def test_store_attaches_python_and_processes_across_clock_offset(self):
        d = tempfile.mkdtemp(prefix="nmls-")
        try:
            st = F.Store(d, watcher=self.w)
            t0 = time.time()
            in_thread(crunch_numbers_for_test, 0.4, "request").join()
            end_ms = time.time() * 1000
            skew = -7000.0                                   # the browser's clock is 7 s behind this one
            body = {"now": time.time() * 1000 + skew, "origin": 0,
                    "drops": [drop(t=end_ms + skew, span=int((time.time() - t0) * 1000) + 50, causes=[{"what": "page.js waitForServer", "ms": 420}])]}
            r = st.save(body)
            self.assertEqual(len(r["spikes"]), 1)
            sp = r["spikes"][0]
            self.assertEqual(sp["t"], end_ms + skew)
            self.assertEqual(sp["python"][0]["what"], "test_nmls.py crunch_numbers_for_test")
            self.assertTrue(sp["processes"], "no process snapshot")
            self.assertTrue(all({"name", "pid", "cpu", "mem", "self", "browser", "system"} <= set(p) for p in sp["processes"]))
            self.assertLess(sp["ps_after"], 5000)
            h = st.history(hours=1)
            self.assertEqual(h["sources"][0]["what"], "test_nmls.py crunch_numbers_for_test")
            self.assertEqual(h["sources"][0]["kind"], "python")
            # an old report (spike long ago) gets no processes; one before the watcher started gets no python
            old = st.save({"now": time.time() * 1000, "drops": [drop(t=time.time() * 1000 - 120000)]})
            self.assertEqual(old["spikes"], [])
        finally:
            shutil.rmtree(d, ignore_errors=True)


@unittest.skipIf(os.name == "nt", "the hog is found by pid via ps or /proc here; Windows is not tested")
class Processes(unittest.TestCase):
    def test_snapshot_finds_a_busy_program(self):
        hog = subprocess.Popen([sys.executable, "-c", "while True: pass"])
        try:
            time.sleep(2.0)                                  # ps on macOS averages %CPU over the last seconds
            snap = F.process_snapshot(top=20, max_age=0)
            me = [p for p in snap if p["pid"] == hog.pid]
            self.assertTrue(me, [p["name"] for p in snap])
            self.assertGreater(me[0]["cpu"], 40)
            self.assertFalse(me[0]["self"])
            self.assertTrue(any(p["self"] for p in F.process_snapshot(top=500, max_age=0)))
        finally:
            hog.kill()
            hog.wait()


class Middleware(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="nmls-mw-")
        self.body = json.dumps({"now": time.time() * 1000, "drops": [drop(t=time.time() * 1000, causes=[{"what": "a.js", "ms": 99}])]}).encode()

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def test_wsgi(self):
        def app(environ, start_response):
            start_response("200 OK", [("Content-Type", "text/plain")])
            return [b"the app"]
        mw = F.WSGIMiddleware(app, folder=self.dir, processes=False)
        self.assertTrue(mw.watcher.running)
        time.sleep(1.2)                                      # a spike's second must start after the watcher did
        self.body = json.dumps({"now": time.time() * 1000, "drops": [drop(t=time.time() * 1000, causes=[{"what": "a.js", "ms": 99}])]}).encode()
        got = {}

        def sr(status, headers):
            got["status"] = status
        env = {"PATH_INFO": "/fps", "REQUEST_METHOD": "POST", "CONTENT_LENGTH": str(len(self.body)), "wsgi.input": io.BytesIO(self.body)}
        r = json.loads(b"".join(mw(env, sr)))
        self.assertEqual((got["status"], r["drops"]), ("200 OK", 1))
        self.assertIn("python", F.load(self.dir)["drops"][0])
        h = json.loads(b"".join(mw({"PATH_INFO": "/fps", "REQUEST_METHOD": "GET", "QUERY_STRING": "hours=1"}, sr)))
        self.assertEqual(h["sources"][0]["what"], "a.js")
        self.assertEqual(b"".join(mw({"PATH_INFO": "/", "REQUEST_METHOD": "GET"}, sr)), b"the app")

    def test_asgi(self):
        async def app(scope, receive, send):
            await send({"type": "http.response.start", "status": 200, "headers": []})
            await send({"type": "http.response.body", "body": b"the app"})
        mw = F.ASGIMiddleware(app, folder=self.dir, processes=False)

        async def call(method, path, body=b"", qs=b""):
            sent, chunks = [], [{"type": "http.request", "body": body[:10], "more_body": True}, {"type": "http.request", "body": body[10:]}]

            async def receive():
                return chunks.pop(0)

            async def send(m):
                sent.append(m)
            await mw({"type": "http", "method": method, "path": path, "query_string": qs}, receive, send)
            return sent[0]["status"], b"".join(m.get("body", b"") for m in sent[1:])
        st, b = asyncio.run(call("POST", "/fps", self.body))
        self.assertEqual((st, json.loads(b)["drops"]), (200, 1))
        st, b = asyncio.run(call("GET", "/fps", qs=b"hours=1"))
        self.assertEqual(json.loads(b)["summary"]["drops"], 1)
        self.assertEqual(asyncio.run(call("GET", "/other")), (200, b"the app"))
        self.assertEqual(asyncio.run(call("POST", "/fps", b"{nope"))[0], 400)


@unittest.skipUnless(shutil.which("node"), "node is not installed")
class SameAsJavaScript(unittest.TestCase):
    """python/nomorelagspikes.py and src/analyze.js give the same sources, kinds, summary and report for the same drops."""

    def js(self, history):
        code = ("const A=require(process.argv[1]);const h=JSON.parse(require('fs').readFileSync(0,'utf8'));"
                "process.stdout.write(JSON.stringify({sources:A.sources(h.drops),kinds:A.kinds(h.drops),summary:A.summary(h.drops,h.minutes),report:A.report(h)}))")
        out = subprocess.run(["node", "-e", code, os.path.join(ROOT, "src", "analyze.js")], input=json.dumps(history),
                             capture_output=True, text=True, timeout=30, check=True).stdout
        return json.loads(out)

    def check(self, h):
        j = self.js(h)
        py = {"sources": F.sources(h["drops"]), "kinds": F.kinds(h["drops"]), "summary": F.summary(h["drops"], h.get("minutes")),
              "report": F.report(h)}
        self.assertEqual(json.loads(json.dumps(py)), j)

    def test_sample(self):
        with open(SAMPLE) as fh:
            self.check(json.load(fh))

    def test_mixed(self):
        self.check({"drops": [drop(causes=[{"what": "g.js update", "ms": 200, "layout": 150}]), drop(dom=12000), drop(anim_area=0.75),
                              drop(view="", app="Shop", opening=True, causes=[{"what": "v.js build", "ms": 33.5}]),
                              drop(fps=1, worst=1000), {"fps": "x"},
                              drop(causes=[{"what": "s.js ask", "ms": 410}], python=[{"what": "app.py slow_report", "ms": 380, "hint": "json"}]),
                              drop(python=[{"what": "app.py q", "ms": 200, "hint": "db"}, {"what": "app.py loop", "ms": 900, "steady": True}]),
                              drop(python=[{"what": "app.py x", "ms": 99, "hint": "nope"}], causes=[{"what": "b.js", "ms": 300}]),
                              drop(view="V", worst=80, processes=[{"name": "ffmpeg", "cpu": 150}, {"name": "Chrome", "cpu": 90, "browser": True}]),
                              drop(view="V", processes=[{"name": "kernel_task", "cpu": 150, "system": True}]),
                              drop(view="W", anims=[{"el": "div#a", "props": ["width"], "layout": True}], dom=7000),
                              drop(view="W", anims=[{"el": "p", "props": ["opacity"], "layout": False}], anim_area=0.8),
                              drop(view="X", python="junk", processes=[None, {"cpu": 99}], anims=[None, 3])],
                    "minutes": [{"t": 1, "avg": 59.25, "low": 40, "red": 3}, {"t": 2, "avg": 47, "low": 9, "red": 20}]})


if __name__ == "__main__":
    unittest.main()
