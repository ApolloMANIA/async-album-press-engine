"""One album, 1 vs 3 Celery workers (2 processes each). Run from backend/: PYTHONPATH=. python tests/benchmark.py"""
import io
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

import conftest  # noqa: F401  starts Postgres and Redis
import httpx
import uvicorn
from PIL import Image

from app.main import app

PHOTOS = 30
URL = "http://127.0.0.1:8123"
logs = Path(tempfile.mkdtemp())
os.environ["FORKED_BY_MULTIPROCESSING"] = "1"  # Celery needs this on macOS, where workers spawn


def camera_photo() -> bytes:
    """12 MP with camera-like detail, about 2 MB."""
    noise = Image.frombytes("RGB", (1000, 750), os.urandom(1000 * 750 * 3))
    buf = io.BytesIO()
    noise.resize((4000, 3000), Image.Resampling.BICUBIC).save(buf, "JPEG", quality=60)
    return buf.getvalue()


def run_album(files) -> tuple[float, float, list[float]]:
    start = time.perf_counter()
    res = httpx.post(f"{URL}/api/jobs", files=files, timeout=60)
    accepted = time.perf_counter()
    assert res.status_code == 202, res.text
    updates = []
    with httpx.stream("GET", f"{URL}/api/jobs/{res.json()['id']}/events", timeout=120) as stream:
        for line in stream.iter_lines():
            if line.startswith("data: "):
                event = json.loads(line[6:])
                updates.append(time.perf_counter())
    assert event["status"] == "completed", event
    return (accepted - start) * 1000, updates[-1] - accepted, updates


threading.Thread(target=uvicorn.Server(uvicorn.Config(app, port=8123, log_level="error")).run, daemon=True).start()
data = camera_photo()
big = [("files", (f"{i}.jpg", data, "image/jpeg")) for i in range(PHOTOS)]
small = [("files", (f"{i}.jpg", conftest.photo(), "image/jpeg")) for i in range(3)]
print(f"{PHOTOS} photos, {len(data) * PHOTOS / 1e6:.0f} MB")

for count in (1, 3):
    workers = [
        subprocess.Popen(
            [sys.executable, "-m", "celery", "-A", "app.celery_app.celery", "worker",
             "--loglevel=info", "--concurrency=2", "-n", f"w{n}@bench", "--without-mingle", "--without-gossip"],
            stdout=subprocess.DEVNULL, stderr=(logs / f"{count}-{n}.log").open("w"),
        )
        for n in range(count)
    ]
    try:
        deadline = time.time() + 20
        while not all(" ready." in (logs / f"{count}-{n}.log").read_text() for n in range(count)):
            assert time.time() < deadline, f"workers did not start, see {logs}"
            time.sleep(0.2)
        run_album(small)  # warm up
        runs = [run_album(big) for _ in range(2)]
        accept, seconds, updates = min(runs, key=lambda r: r[1])
        gaps = sorted(b - a for a, b in zip(updates, updates[1:]))
        print(f"{count} worker(s): {seconds:5.1f} s, {PHOTOS / seconds:5.1f} photos/s | "
              f"upload accepted in {accept:.0f} ms | median gap between updates {gaps[len(gaps) // 2] * 1000:.0f} ms")
        if count == 3:
            times = sorted(run_album(small)[0] for _ in range(5))
            print(f"3 small photos accepted in {times[2]:.0f} ms (median)")
    finally:
        for w in workers:
            w.terminate()
        for w in workers:
            w.wait(timeout=15)
sys.stdout.flush()
os._exit(0)  # the server thread and fake Redis have nothing to clean up
