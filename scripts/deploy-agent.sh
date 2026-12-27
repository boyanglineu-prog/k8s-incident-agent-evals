#!/usr/bin/env bash
# Build and deploy the agent's runtime (Postgres, ingest, worker) onto the kind
# cluster, and point Alertmanager at ingest.
#
#   scripts/deploy-agent.sh           everything below; safe to re-run after code changes
#   scripts/deploy-agent.sh secrets   only make sure the Secrets exist (dev-cluster.sh
#                                     runs this before installing kube-prometheus-stack)
#
# Secrets are generated once, kept in the cluster, never written to disk:
#   incident-agent/agent-db       Postgres password
#   incident-agent/ingest-token   bearer token ingest requires
#   monitoring/ingest-token       the same token, mounted into Alertmanager
set -euo pipefail

CLUSTER=agent-dev
CONTEXT="kind-$CLUSTER"
HERE="$(cd "$(dirname "$0")/.." && pwd)"
K="kubectl --context $CONTEXT"
NS=incident-agent

ensure_secrets() {
  for ns in "$NS" monitoring; do
    $K create namespace "$ns" --dry-run=client -o yaml | $K apply -f - >/dev/null
  done
  if ! $K -n "$NS" get secret agent-db >/dev/null 2>&1; then
    $K -n "$NS" create secret generic agent-db --from-literal=password="$(openssl rand -hex 24)" >/dev/null
    echo "created secret $NS/agent-db"
  fi
  if ! $K -n "$NS" get secret ingest-token >/dev/null 2>&1; then
    $K -n "$NS" create secret generic ingest-token --from-literal=token="$(openssl rand -hex 32)" >/dev/null
    echo "created secret $NS/ingest-token"
  fi
  # Copy the token to monitoring (piped, never echoed).
  $K -n "$NS" get secret ingest-token -o jsonpath='{.data.token}' | base64 -d \
    | $K -n monitoring create secret generic ingest-token --from-file=token=/dev/stdin \
        --dry-run=client -o yaml | $K apply -f - >/dev/null
}

if [[ "${1:-}" == "secrets" ]]; then
  ensure_secrets
  exit 0
fi

echo "=== 1. Secrets ==="
ensure_secrets

echo "=== 2. Build the image and load it into kind ==="
docker build -t incident-agent:dev "$HERE"
kind load docker-image incident-agent:dev --name "$CLUSTER"

echo "=== 3. Apply RBAC, Postgres, ingest, worker ==="
$K apply -k "$HERE/deploy"
# Same :dev tag after a rebuild: restart so pods pick up the new image.
$K -n "$NS" rollout restart deployment/ingest deployment/worker
$K -n "$NS" rollout status statefulset/postgres --timeout=180s
$K -n "$NS" rollout status deployment/ingest --timeout=180s
$K -n "$NS" rollout status deployment/worker --timeout=180s

echo "=== 4. Alertmanager → ingest (monitoring release, same chart version) ==="
version="$(helm --kube-context "$CONTEXT" -n monitoring list -f '^monitoring$' -o yaml \
  | sed -n 's/^ *chart: kube-prometheus-stack-//p')"
helm upgrade monitoring prometheus-community/kube-prometheus-stack --version "$version" \
  --kube-context "$CONTEXT" --namespace monitoring \
  --values "$HERE/deploy/dev/monitoring-values.yaml" --force-conflicts --wait --timeout 10m

echo
echo "done. Watch it:"
echo "  $K -n $NS logs -f deploy/worker"
echo "  $K -n $NS logs -f deploy/ingest"
