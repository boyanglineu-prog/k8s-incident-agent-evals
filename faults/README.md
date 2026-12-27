# faults/

The fault library: 30 known breakages of the patient cluster, each with ground truth. The harness injects a fault, waits for the real Prometheus alert, optionally runs the agent's spine on it, cleans up and saves a record.

```bash
.venv/bin/python -m faults list | check | baseline
caffeinate -i .venv/bin/python -m faults run <id>... [--spine]
caffeinate -i .venv/bin/python -m faults run --all [--spine]
```

## Data

- `library.yaml`: the ground truth. One entry per fault:
  - class and difficulty;
  - the alert it must raise;
  - the root cause;
  - the evidence an investigation must find.
- `manifests/`: one file per fault saying how to break the cluster: patches, objects to create, actions (scale, taint, load…).
- `recorded/<id>/<time>.json`: one file per run: the captured alert, timings, whether the baseline came back, and the spine's evidence. `evals/run.py` reads the latest one. Later, CI replays these.
- `.state/`: what is injected right now, written before each change, so `cleanup <id>` works after a crash. Git-ignored.

## Code

- `__main__.py`: the CLI (`list`, `check`, `baseline`, `inject`, `cleanup`, `run`).
- `spec.py`: pydantic schemas for `library.yaml` and the manifests.
- `cluster.py`: kubectl and Prometheus access. Refuses any context but `kind-agent-dev`.
- `runner.py`: the run loop: healthy baseline → inject → capture alert → cleanup → record.
- `spine_hook.py`: the `--spine` option. Runs the agent's fixed spine on the captured alert, as the agent's read-only identity.
- `control.py`: control runs for load-based faults. It applies the same load with and without the HPA cap, to prove the cap causes the slowness.

Rules for adding a fault are in the "Fault library" section of `CLAUDE.md`.
