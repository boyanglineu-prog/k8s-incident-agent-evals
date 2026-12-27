"""Load generator for the fault harness: CONCURRENCY workers call TARGET for DURATION_S.

Run as a Job by `python -m faults` (action type "load"); standard library only.
"""

import json
import os
import threading
import time
import urllib.request

TARGET = os.environ["TARGET"]
CONCURRENCY = int(os.environ.get("CONCURRENCY", "4"))
DURATION_S = int(os.environ.get("DURATION_S", "300"))
REQUESTS = {
    "sentiment-api": ("http://sentiment-api.inference.svc/predict",
                      {"text": "load test request with a sentence long enough to cost some compute " * 4}),
    "model-server": ("http://model-server.inference.svc/v1/chat/completions",
                     {"messages": [{"role": "user", "content": "Write two sentences about the sea."}],
                      "max_tokens": 64}),
}
url, body = REQUESTS[TARGET]
data = json.dumps(body).encode()
stop = time.monotonic() + DURATION_S
done = {"ok": 0, "error": 0}
lock = threading.Lock()


def worker():
    while time.monotonic() < stop:
        req = urllib.request.Request(url, data=data, headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                r.read()
            key = "ok"
        except Exception:
            key = "error"
            time.sleep(0.5)
        with lock:
            done[key] += 1


threads = [threading.Thread(target=worker, daemon=True) for _ in range(CONCURRENCY)]
for t in threads:
    t.start()
while time.monotonic() < stop:
    time.sleep(30)
    print(f"{time.strftime('%H:%M:%S')} {TARGET}: {done}", flush=True)
