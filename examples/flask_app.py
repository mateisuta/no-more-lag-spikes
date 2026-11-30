"""A Flask app with No More Lag Spikes (example only; Flask is not a dependency).

    pip install flask && python3 examples/flask_app.py      then open http://127.0.0.1:5000/

The middleware answers POST /fps (the browser's reports: each spike gets the Python functions that were busy and the
machine's busiest processes) and GET /fps?hours=24 (the analysis). It starts the Python sampler.
"""
import os
import sys

from flask import Flask, send_from_directory

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "python"))
import nomorelagspikes as nmls  # noqa: E402

app = Flask(__name__)
app.wsgi_app = nmls.WSGIMiddleware(app.wsgi_app, path="/fps", folder="fps-data", system_path="/system")

PAGE = """<!doctype html><meta charset="utf-8"><title>Flask + No More Lag Spikes</title>
<script src="/src/no-more-lag-spikes.js"></script><script src="/src/analyze.js"></script>
<button onclick="var x = new XMLHttpRequest(); x.open('GET', '/report', false); x.send();">Slow report</button>
<script>NoMoreLagSpikes.start({ report: '/fps', system: () => fetch('/system').then((r) => r.json()) });</script>"""


@app.route("/")
def index():
    return PAGE


@app.route("/src/<path:name>")
def src(name):
    return send_from_directory(os.path.join(ROOT, "src"), name)


@app.route("/report")
def build_report():
    return nmls.slow_report(400)          # your slow view: the spike will name it


if __name__ == "__main__":
    app.run(port=5000, threaded=True)
