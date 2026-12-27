"""Control runs for load-based faults on sentiment-api (hpa-maxed-001, benign-traffic-burst-001).

    caffeinate -i .venv/bin/python -m faults.control 4:1 4:2    # CONCURRENCY:HPA_MAX ...

For each pair: wait for a clean baseline, set the HPA's maxReplicas, run the
load for RUN_S, report peak p90 (the PatientServiceSlow 5m expression) and
whether any PatientService* alert went pending or firing. The HPA is set back
to 2 afterwards. Admin kubeconfig, kind-agent-dev only (like the harness).
"""

import sys
import time
from datetime import UTC, datetime
from types import SimpleNamespace

from faults.cluster import ClusterError, Kubectl
from faults.runner import _load_job, wait_for_baseline

RUN_S = 600
P90 = ('histogram_quantile(0.9, sum by (le) (rate(probe_request_duration_seconds_bucket'
       '{target="sentiment-api"}[5m])))')


def log(msg):
    print(f"{time.strftime('%H:%M:%S')} {msg}", flush=True)


def set_cap(k, n):
    k.run("-n", "inference", "patch", "hpa", "sentiment-api", "--type=merge",
          "-p", f'{{"spec":{{"maxReplicas":{n}}}}}')


def range_values(k, promql, start, end):
    for _ in range(30):
        try:
            return _range(k, promql, start, end)
        except ClusterError as e:
            log(f"prometheus unavailable, retrying: {str(e)[-80:]}")
            time.sleep(20)
    return []


def _range(k, promql, start, end):
    r = k.prom("/api/v1/query_range", {"query": promql, "start": start.timestamp(),
                                        "end": end.timestamp(), "step": "15"})
    return r["result"]


def trial(k, conc, cap):
    wait_for_baseline(k)
    set_cap(k, cap)
    name = f"control-c{conc}-max{cap}"
    a = SimpleNamespace(service="sentiment-api", concurrency=conc, duration=f"{RUN_S}s")
    job = _load_job(name, "control", a)
    start = datetime.now(UTC)
    log(f"{name}: start")
    k.apply_json(job, "create")
    try:
        time.sleep(RUN_S)
    finally:
        k.run("-n", "probe", "delete", "job", name, "--wait=false")
        set_cap(k, 2)
    end = datetime.now(UTC)
    p90 = [float(v) for s in range_values(k, P90, start, end) for _, v in s["values"] if v != "NaN"]
    alerts = sorted({f"{s['metric']['alertname']}:{s['metric']['alertstate']}"
                     for s in range_values(k, 'ALERTS{alertname=~"PatientService.*",service="sentiment-api"}',
                                           start, end)})
    reps = [float(v) for s in range_values(
        k, 'kube_horizontalpodautoscaler_status_current_replicas{horizontalpodautoscaler="sentiment-api"}',
        start, end) for _, v in s["values"]]
    log(f"RESULT {name}: peak p90 {max(p90, default=0):.2f}s, final p90 {p90[-1] if p90 else 0:.2f}s, "
        f"max replicas {max(reps, default=0):.0f}, alerts {alerts or 'none'}")


def main():
    k = Kubectl()
    for arg in sys.argv[1:]:
        conc, cap = (int(x) for x in arg.split(":"))
        trial(k, conc, cap)


if __name__ == "__main__":
    main()
