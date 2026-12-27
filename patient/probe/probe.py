"""Synthetic client for the patient: calls each service on a schedule and
exports what a user would see (success, failure kind, latency) as Prometheus
metrics on :9100/metrics.

Without it, a fault that breaks traffic but not pods (Service selector
mismatch, wrong targetPort, NetworkPolicy, DNS) would raise no alert at all.

Standard library only, so it runs on a stock python image with this file
mounted from a ConfigMap: nothing to build.
"""

import http.client
import json
import os
import socket
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

TARGETS = [
    # name, url, body, interval seconds, timeout seconds
    (
        "sentiment-api",
        os.environ.get("SENTIMENT_URL", "http://sentiment-api.inference.svc/predict"),
        {"text": "the service is responding normally"},
        5,
        5,
    ),
    (
        "model-server",
        os.environ.get("MODEL_URL", "http://model-server.inference.svc/v1/chat/completions"),
        {"messages": [{"role": "user", "content": "Say ok."}], "max_tokens": 4, "temperature": 0},
        10,
        30,
    ),
]
BUCKETS = [0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10, 30]
OUTCOMES = ["ok", "http_error", "timeout", "connection_refused", "dns_error", "connection_error"]

lock = threading.Lock()
counts = {(t[0], o): 0 for t in TARGETS for o in OUTCOMES}
hist = {t[0]: [0] * len(BUCKETS) for t in TARGETS}
hist_sum = {t[0]: 0.0 for t in TARGETS}
hist_count = {t[0]: 0 for t in TARGETS}
last_ok = {t[0]: 0.0 for t in TARGETS}


def classify(exc: BaseException) -> str:
    reason = getattr(exc, "reason", exc)
    if isinstance(exc, urllib.error.HTTPError):
        return "http_error"
    if isinstance(reason, socket.gaierror):
        return "dns_error"
    if isinstance(reason, (TimeoutError, socket.timeout)) or isinstance(exc, TimeoutError):
        return "timeout"
    if isinstance(reason, ConnectionRefusedError):
        return "connection_refused"
    return "connection_error"


def call(name, url, body, timeout):
    req = urllib.request.Request(
        url, data=json.dumps(body).encode(), headers={"Content-Type": "application/json"}
    )
    start = time.monotonic()
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            resp.read()
        outcome = "ok"
    except (urllib.error.URLError, OSError, http.client.HTTPException) as e:
        outcome = classify(e)
        print(f"{time.strftime('%H:%M:%S')} {name} {outcome}: {e}", flush=True)
    elapsed = time.monotonic() - start
    with lock:
        counts[(name, outcome)] += 1
        if outcome == "ok":
            last_ok[name] = time.time()
            hist_sum[name] += elapsed
            hist_count[name] += 1
            for i, b in enumerate(BUCKETS):
                if elapsed <= b:
                    hist[name][i] += 1


def loop(name, url, body, interval, timeout):
    while True:
        started = time.monotonic()
        call(name, url, body, timeout)
        time.sleep(max(0.0, interval - (time.monotonic() - started)))


def render() -> str:
    out = [
        "# HELP probe_requests_total Synthetic requests by target and outcome.",
        "# TYPE probe_requests_total counter",
    ]
    with lock:
        for (name, outcome), n in sorted(counts.items()):
            out.append(f'probe_requests_total{{target="{name}",outcome="{outcome}"}} {n}')
        out += [
            "# HELP probe_request_duration_seconds Latency of successful requests.",
            "# TYPE probe_request_duration_seconds histogram",
        ]
        for name in hist:
            for b, n in zip(BUCKETS, hist[name]):
                out.append(f'probe_request_duration_seconds_bucket{{target="{name}",le="{b}"}} {n}')
            out.append(f'probe_request_duration_seconds_bucket{{target="{name}",le="+Inf"}} {hist_count[name]}')
            out.append(f'probe_request_duration_seconds_sum{{target="{name}"}} {hist_sum[name]}')
            out.append(f'probe_request_duration_seconds_count{{target="{name}"}} {hist_count[name]}')
        out += [
            "# HELP probe_last_success_timestamp_seconds Unix time of the last successful request.",
            "# TYPE probe_last_success_timestamp_seconds gauge",
        ]
        for name, t in last_ok.items():
            out.append(f'probe_last_success_timestamp_seconds{{target="{name}"}} {t}')
    return "\n".join(out) + "\n"


class Metrics(BaseHTTPRequestHandler):
    def do_GET(self):
        body = render().encode() if self.path == "/metrics" else b"ok\n"
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; version=0.0.4")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


if __name__ == "__main__":
    for t in TARGETS:
        threading.Thread(target=loop, args=(t[0], t[1], t[2], t[3], t[4]), daemon=True).start()
    ThreadingHTTPServer(("0.0.0.0", 9100), Metrics).serve_forever()
