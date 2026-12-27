#!/usr/bin/env bash
# Local kind cluster for development: Kubernetes + kube-prometheus-stack +
# metrics-server, then the patient platform (scripts/deploy-patient.sh) and the
# agent's runtime (scripts/deploy-agent.sh).
#
#   scripts/dev-cluster.sh up      create (or finish creating) the cluster, deploy the patient and the agent
#   scripts/dev-cluster.sh status  what is running
#   scripts/dev-cluster.sh down    delete the cluster and everything in it
#
# Local only: needs Docker running; creates nothing in AWS.
set -euo pipefail

CLUSTER=agent-dev
CONTEXT="kind-$CLUSTER"
HERE="$(cd "$(dirname "$0")/.." && pwd)"
K="kubectl --context $CONTEXT"

MODELS_DIR="$HERE/.models"
MODEL_FILE=qwen2.5-0.5b-instruct-q4_k_m.gguf
MODEL_URL="https://huggingface.co/Qwen/Qwen2.5-0.5B-Instruct-GGUF/resolve/main/$MODEL_FILE"
MIN_DOCKER_MEM_GB=6

need() { command -v "$1" >/dev/null || { echo "missing: $1" >&2; exit 1; }; }

check_docker() {
  docker info >/dev/null 2>&1 || { echo "Docker is not running" >&2; exit 1; }
  local mem_gb=$(( $(docker info --format '{{.MemTotal}}') / 1024 / 1024 / 1024 ))
  if (( mem_gb < MIN_DOCKER_MEM_GB )); then
    echo "warning: Docker has ${mem_gb} GB of memory; the full stack needs about ${MIN_DOCKER_MEM_GB}+ GB." >&2
    echo "         Raise it in Docker Desktop -> Settings -> Resources, or pods may stay Pending or get OOMKilled." >&2
  fi
}

download_model() {
  mkdir -p "$MODELS_DIR"
  if [[ -s "$MODELS_DIR/$MODEL_FILE" ]]; then
    echo "model present: .models/$MODEL_FILE"
    return
  fi
  echo "downloading patient model (~470 MB, once)..."
  curl -fL --retry 3 -o "$MODELS_DIR/$MODEL_FILE.part" "$MODEL_URL"
  mv "$MODELS_DIR/$MODEL_FILE.part" "$MODELS_DIR/$MODEL_FILE"
}

up() {
  need docker; need kind; need kubectl; need helm; need curl
  check_docker
  download_model

  if kind get clusters | grep -qx "$CLUSTER"; then
    echo "cluster $CLUSTER exists"
  else
    local cfg
    cfg="$(mktemp)"
    sed "s#__MODELS_DIR__#$MODELS_DIR#" "$HERE/deploy/dev/kind-config.yaml" > "$cfg"
    kind create cluster --config "$cfg"
    rm -f "$cfg"
  fi

  # Alertmanager mounts the ingest token: the Secret must exist first.
  "$HERE/scripts/deploy-agent.sh" secrets

  echo "installing kube-prometheus-stack (release: monitoring)..."
  helm repo add prometheus-community https://prometheus-community.github.io/helm-charts >/dev/null 2>&1 || true
  helm repo update prometheus-community >/dev/null
  helm upgrade --install monitoring prometheus-community/kube-prometheus-stack \
    --kube-context "$CONTEXT" --namespace monitoring --create-namespace \
    --values "$HERE/deploy/dev/monitoring-values.yaml" --wait --timeout 10m

  # The HPA needs resource metrics. kind's kubelets use self-signed certs,
  # hence --kubelet-insecure-tls (acceptable on a local throwaway cluster only).
  echo "installing metrics-server..."
  helm repo add metrics-server https://kubernetes-sigs.github.io/metrics-server/ >/dev/null 2>&1 || true
  helm repo update metrics-server >/dev/null
  helm upgrade --install metrics-server metrics-server/metrics-server \
    --kube-context "$CONTEXT" --namespace kube-system \
    --set 'args={--kubelet-insecure-tls}' --wait --timeout 5m

  "$HERE/scripts/deploy-patient.sh"
  "$HERE/scripts/deploy-agent.sh"

  status
  cat <<EOF

ready. kubectl is pointed at $CONTEXT.
  Prometheus:    $K -n monitoring port-forward svc/monitoring-kube-prometheus-prometheus 9090
  Alertmanager:  $K -n monitoring port-forward svc/monitoring-kube-prometheus-alertmanager 9093
  Grafana:       $K -n monitoring port-forward svc/monitoring-grafana 3000:80   (user admin; password:
                 $K -n monitoring get secret monitoring-grafana -o jsonpath='{.data.admin-password}' | base64 -d)
  Sentiment API: $K -n inference port-forward svc/sentiment-api 8080:80
  Model server:  $K -n inference port-forward svc/model-server 8000:80
EOF
}

status() {
  $K get nodes
  echo
  $K get pods -n monitoring
  echo
  $K get pods -n inference
  echo
  $K get pods -n scaler-controller-system 2>/dev/null || true
}

down() {
  kind delete cluster --name "$CLUSTER"
}

case "${1:-}" in
  up) up ;;
  status) status ;;
  down) down ;;
  *) echo "usage: $0 up|status|down" >&2; exit 2 ;;
esac
