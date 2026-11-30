"""A FastAPI app with No More Lag Spikes (example only; FastAPI and uvicorn are not dependencies).

    pip install fastapi uvicorn && python3 examples/fastapi_app.py      then open http://127.0.0.1:8000/

The middleware answers POST /fps and GET /fps?hours=24 and starts the Python sampler. Code that blocks the event loop
(like the sync function below) shows up as a Python cause on the spikes it caused.
"""
import os
import sys

from fastapi import FastAPI
from fastapi.responses import HTMLResponse
from fastapi.staticfiles import StaticFiles

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "python"))
import nomorelagspikes as nmls  # noqa: E402

app = FastAPI()
app.add_middleware(nmls.ASGIMiddleware, path="/fps", folder="fps-data", system_path="/system")
app.mount("/src", StaticFiles(directory=os.path.join(ROOT, "src")), name="src")

PAGE = """<!doctype html><meta charset="utf-8"><title>FastAPI + No More Lag Spikes</title>
<script src="/src/no-more-lag-spikes.js"></script><script src="/src/analyze.js"></script>
<button onclick="var x = new XMLHttpRequest(); x.open('GET', '/report', false); x.send();">Slow report</button>
<script>NoMoreLagSpikes.start({ report: '/fps', system: () => fetch('/system').then((r) => r.json()) });</script>"""


@app.get("/", response_class=HTMLResponse)
async def index():
    return PAGE


@app.get("/report")
async def build_report():
    return nmls.slow_report(400)          # blocks the event loop: the spike will name slow_report


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, port=8000)
