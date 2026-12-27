# scaler-controller

A custom Kubernetes operator, written in Go, that autoscales a GPU-backed model-serving Deployment
based on live Prometheus queue-depth metrics — a simplified, hand-built version of what
[KEDA](https://keda.sh)/[HorizontalPodAutoscaler](https://kubernetes.io/docs/tasks/run-application/horizontal-pod-autoscale/)
do in production. Built as a companion project to
[eks-inference-platform](https://github.com/boyanglineu-prog/eks-inference-platform), to learn and
demonstrate the Kubernetes Operator pattern end to end: a custom CRD, a `controller-runtime`
reconciler, and real metrics-driven scaling decisions, deployed and validated against a real EKS
cluster with a real GPU workload ([vLLM](https://github.com/vllm-project/vllm) serving
`Qwen/Qwen2.5-1.5B-Instruct`).

*(Companion repo, currently local-only — not yet published as its own GitHub repository.)*

---

## What this demonstrates

| Component | Description |
|---|---|
| Custom Resource Definition | `ScalingPolicy` — declares a target Deployment, min/max replicas, and a queue-depth threshold |
| Reconciler | Fetches the target Deployment, queries live queue-depth **and/or** fleet-wide GPU utilization metrics, computes a desired replica count per metric using the same proportional formula real HPA uses, takes the max across metrics (same "most-constrained-metric wins" rule HPA applies with multiple metrics), patches the Deployment, reports status |
| MetricsProvider | An interface, dependency-injected — a fake implementation for unit tests, a real `PrometheusMetricsProvider` for production, so scaling logic is testable without a live cluster |
| Testing | Ginkgo/Gomega integration tests against `envtest` (a real local `etcd`/`kube-apiserver`, no full cluster needed) + plain Go unit tests with `httptest` for the Prometheus client |
| Real validation | Deployed to a real EKS cluster, watched it scale a real vLLM Deployment up and back down in response to real load |

---

## Architecture

```
ScalingPolicy (CRD instance)          — declarative config, inert data
  spec: { targetDeployment, minReplicas, maxReplicas, queueDepthThreshold }
  status: { conditions: [{ type: Available, status, reason, message }] }

Reconcile() loop, every 15s or on any ScalingPolicy change:
  1. fetch the ScalingPolicy
  2. fetch its target Deployment
  3. query MetricsProvider.GetQueueDepth() → real Prometheus query:
       sum(vllm:num_requests_waiting{service="<targetDeployment>"})
  4. desired = ceil(current × observedQueueDepth / queueDepthThreshold)
  5. clamp desired into [minReplicas, maxReplicas]
  6. patch the Deployment if desired != current
  7. write Available: True/False + a status message back onto the ScalingPolicy
```

Same watch → reconcile → patch pattern every Kubernetes controller uses internally (the built-in
Deployment controller, the real HPA controller) — this operator is a separate, independent process
using the same public API, not something baked into Kubernetes itself.

---

## Real results (2026-08-24, against a live EKS cluster)

2x `g4dn.xlarge` GPU nodes, vLLM serving `Qwen/Qwen2.5-1.5B-Instruct` (throttled to
`--max-num-seqs 4` to make queuing observable on a single small model without needing hundreds of
concurrent users), `ScalingPolicy{ minReplicas: 1, maxReplicas: 2, queueDepthThreshold: 5 }`.

| Scenario | Latency (300 max_tokens) |
|---|---|
| Baseline, idle, single request | 4.6s |
| Under a 50-request concurrent burst | first wave ~5.9s → tail 64.4s (~14x degradation) |

The controller detected the elevated queue depth, computed `desired: 2`, and genuinely patched the
Deployment — confirmed by a real second pod scheduling and running. Once the burst finished and
queue depth dropped back to 0, the next reconcile cycle scaled back down to 1 and terminated the
second pod. Full elastic loop, both directions, driven entirely by real metrics.

---

## Known limitations (honest scope, not hidden)

- The real load test result above (4.6s → 64.4s, real scale-up/down) was driven by
  **queue depth only** — `GPUUtilizationThreshold` was added afterward, built and unit-tested
  (`envtest`/`httptest`, no live cluster) but not yet exercised against a real cluster's actual
  DCGM label shape.
- GPU utilization is deliberately fleet-wide, not per-Deployment (DCGM has no concept of which
  Kubernetes workload caused the load) — a coarser signal than queue depth by design, not an
  oversight.
- `MetricsProvider`'s queue-depth query assumes the target Deployment's name matches its Service's
  `service` label (true by project convention here, not enforced by the API).
- No `livenessProbe`-style self-healing beyond what `controller-runtime`'s leader election already
  provides.
- Test coverage (~68-73% of `internal/controller`) doesn't exercise every error branch (e.g. a
  failed Prometheus query mid-reconcile).
- RBAC is scoped to a namespaced `Role`/`RoleBinding` (`deploy/rbac-inference.yaml`),
  not the generated `ClusterRole` — least-privilege for the actual footprint (everything lives in
  one namespace: `inference` on kind, `default` on EKS), but means a `ScalingPolicy` targeting a Deployment in another namespace won't work
  without adding a matching Role/RoleBinding pair for that namespace too.
- NetworkPolicy doesn't (and can't cleanly) restrict `vllm-inference`'s ingress the way it does
  for the controller's own `/metrics` or DCGM's — vLLM serves its inference API and `/metrics` on
  the same port, and NetworkPolicy operates at L3/L4 (IP/port), so it can't tell those two apart.

---

## Project structure

A kubebuilder project. Files marked *generated* are rewritten by `make manifests` /
`make generate`: edit their source (the Go types and `+kubebuilder` markers), never the file.

### Go source

```
api/v1alpha1/                    the ScalingPolicy API: what users write
├── scalingpolicy_types.go       Spec (targetDeployment, min/max replicas, thresholds) and
│                                Status; `+kubebuilder` markers become CRD validation/defaults
├── groupversion_info.go         registers group autoscaling.example.com, version v1alpha1
└── zz_generated.deepcopy.go     generated: DeepCopy methods Kubernetes needs for every type

internal/controller/             the logic
├── scalingpolicy_controller.go  Reconcile(): read queue depth, compute desired replicas,
│                                patch the target Deployment, write status
├── metrics_provider.go          PrometheusMetricsProvider: the PromQL query for queue depth
├── metrics_provider_test.go     unit tests against a fake Prometheus (httptest), no cluster
├── scalingpolicy_controller_test.go  Ginkgo tests of Reconcile() against envtest
└── suite_test.go                starts envtest: a real local etcd + kube-apiserver

cmd/main.go                      entry point: flags (--watch-namespace, --queue-depth-metric,
                                 Prometheus address), builds the Manager, wires the reconciler
```

### Kubernetes manifests

```
config/                          kustomize; `make deploy` builds config/default
├── default/                     the entry point: pulls in the folders below, puts everything
│                                in namespace scaler-controller-system, adds the metrics Service
├── crd/bases/                   generated: the ScalingPolicy CRD YAML (`make install` applies it)
├── manager/                     the controller's Deployment
├── rbac/                        ServiceAccount, leader-election and metrics roles, and
│                                admin/editor/viewer roles for ScalingPolicy. role.yaml is the
│                                generated ClusterRole, kept as documentation but NOT applied
│                                (see deploy/ below)
├── prometheus/                  a ServiceMonitor for the controller's own metrics
├── network-policy/              ingress to the controller only from namespaces labeled
│                                metrics=enabled, port 8443 (its metrics endpoint)
└── samples/                     an example ScalingPolicy (`kubectl apply -k config/samples`)

deploy/
└── rbac-inference.yaml          the Role + RoleBinding that actually grant the controller
                                 access, in namespace `inference`. Applied separately after
                                 `make deploy`: config/default would force it into
                                 scaler-controller-system. Must match --watch-namespace.
```

### Tests, tooling and project files

```
test/
├── e2e/                         end-to-end tests: build the image, deploy to a kind cluster,
│                                check the controller runs (`make test-e2e`; needs its own
│                                cluster, not run against the dev cluster)
└── utils/                       helpers for those tests

hack/boilerplate.go.txt          license header that code generation adds to generated files
bin/                             tools the Makefile downloads (controller-gen, kustomize,
                                 golangci-lint); not source, git-ignored
Makefile                         make test | manifests | generate | docker-build | install | deploy | lint
Dockerfile, .dockerignore        multi-stage build into a distroless, non-root image
PROJECT                          generated: kubebuilder's record of the project layout
go.mod, go.sum                   Go module and pinned dependencies
.golangci.yaml, .custom-gcl.yaml lint config, and the custom linter build with plugins
AGENTS.md                        generated by kubebuilder: generic guidance for AI coding tools
```

---

## Getting started

### Prerequisites
- Go 1.24+
- Docker
- `kubectl` + access to a Kubernetes cluster (or none, for local test-only development)

### Run tests locally (no cluster needed)

```bash
make test
```
Downloads a pinned `etcd`/`kube-apiserver` binary pair (`envtest`), runs Ginkgo integration tests
against a real local API server plus plain Go unit tests — genuine validation without touching AWS.

### Build and push the image

```bash
docker build --platform linux/amd64 -t <registry>/scaler-controller:latest .
docker push <registry>/scaler-controller:latest
```
`--platform linux/amd64` matters if building on Apple Silicon — EKS nodes are x86_64.

### Deploy to a real cluster

```bash
make install                                              # registers the CRD
make deploy IMG=<registry>/scaler-controller:latest        # manager Deployment + namespaced RBAC (metrics, leader election)
kubectl apply -f deploy/rbac-inference.yaml               # Role/RoleBinding in "inference" (see Known limitations)
```

### Create a ScalingPolicy instance

```yaml
apiVersion: autoscaling.example.com/v1alpha1
kind: ScalingPolicy
metadata:
  name: vllm-scaler
  namespace: default
spec:
  targetDeployment: vllm-inference
  minReplicas: 1
  maxReplicas: 2
  queueDepthThreshold: 5
```

```bash
kubectl apply -f vllm-scalingpolicy.yaml
kubectl get scalingpolicy vllm-scaler -o yaml   # check status.conditions
```

### Cleanup

```bash
make undeploy
make uninstall
```

---

## Tech stack

| Category | Tools |
|---|---|
| Language | Go 1.26 |
| Kubernetes tooling | kubebuilder, controller-runtime, client-go, controller-gen |
| Metrics | `github.com/prometheus/client_golang` (real Prometheus API client) |
| Testing | Ginkgo, Gomega, envtest, `net/http/httptest` |
| Container | Docker (multi-stage, distroless nonroot) |

---

## Why a custom operator instead of KEDA/HPA directly

KEDA and HPA already solve this problem in production. This project builds a deliberately
simplified version of the same pattern — CRD, reconciler, metrics-driven scaling — to learn the
Kubernetes Operator pattern hands-on rather than treat it as a black box, and to demonstrate that
understanding concretely: real code, real tests, real deployment, real load test results.

## License

Apache License 2.0
