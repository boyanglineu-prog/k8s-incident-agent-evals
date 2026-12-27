#!/usr/bin/env bash
# Build and deploy the patient platform onto the kind cluster. The local
# counterpart of EKS_Project/deploy.sh --gpu:
#
#   EKS                                  kind (this script)
#   distilbert app, image from ECR       sentiment-api, image built here + kind load
#   vLLM on a GPU node + DCGM            model-server: llama.cpp on CPU, Helm chart (no DCGM)
#   scaler-controller, image from ECR    scaler-controller, image built here + kind load
#
# Everything goes to namespace "inference", except the controller, which keeps
# its own namespace (scaler-controller-system).
#
# Run by scripts/dev-cluster.sh up; safe to re-run on its own after code changes.
set -euo pipefail

CLUSTER=agent-dev
CONTEXT="kind-$CLUSTER"
HERE="$(cd "$(dirname "$0")/.." && pwd)"
P="$HERE/patient"
NS=inference

# The controller's Makefile (make install/deploy) uses kubectl's *current*
# context. Refuse to run against anything but the kind cluster, so this can
# never deploy to EKS by accident.
current="$(kubectl config current-context 2>/dev/null || true)"
if [[ "$current" != "$CONTEXT" ]]; then
  echo "kubectl context is '$current', expected '$CONTEXT'. Run: kubectl config use-context $CONTEXT" >&2
  exit 1
fi
K="kubectl --context $CONTEXT"

echo "=== 1. Build images ==="
docker build -t sentiment-api:dev "$P/sentiment-api"
(cd "$P/scaler-controller" && make docker-build IMG=scaler-controller:dev)

echo "=== 2. Load images into kind (no registry) ==="
kind load docker-image sentiment-api:dev scaler-controller:dev --name "$CLUSTER"

echo "=== 3. Namespace ==="
$K create namespace "$NS" --dry-run=client -o yaml | $K apply -f -

echo "=== 4. scaler-controller: CRD + manager ==="
# First: the model-server chart contains a ScalingPolicy, which needs this CRD.
(cd "$P/scaler-controller" && make install && make deploy IMG=scaler-controller:dev)
$K apply -f "$P/scaler-controller/deploy/rbac-inference.yaml"
$K -n scaler-controller-system rollout status deployment/scaler-controller-controller-manager --timeout=3m

# --force-conflicts: the chart is the source of truth. Fields last written by
# kubectl (by an injected fault, or before Helm adopted an object) would
# otherwise make the server-side apply fail.
echo "=== 5. sentiment-api (Helm) ==="
helm upgrade --install sentiment-api "$P/sentiment-api/helm/sentiment-api" \
  --kube-context "$CONTEXT" --namespace "$NS" --force-conflicts --wait --timeout 10m

echo "=== 6. model-server: llama.cpp + ScalingPolicy (Helm) ==="
helm upgrade --install model-server "$P/model-server/helm/model-server" \
  --kube-context "$CONTEXT" --namespace "$NS" --force-conflicts --wait --timeout 5m

echo "=== 7. synthetic probe + patient alert rules ==="
# The probe image is pulled by the node itself (kind load fails on
# multi-platform images).
$K apply -k "$P/probe"
$K -n probe rollout status deployment/patient-probe --timeout=3m

echo "patient deployed."
