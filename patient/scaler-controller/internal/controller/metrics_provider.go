package controller

import (
	"context"
	"fmt"
	"regexp"
	"time"

	"github.com/prometheus/client_golang/api"
	promv1 "github.com/prometheus/client_golang/api/prometheus/v1"
	"github.com/prometheus/common/model"
)

// PrometheusMetricsProvider queries a live Prometheus server for a model
// server's queue-depth gauge, filtered by the "service" label Prometheus
// attaches via ServiceMonitor scraping.
//
// The gauge's name depends on the server: vllm:num_requests_waiting for vLLM
// (verified against a real vLLM deployment on EKS, 2026-08-23), or
// llamacpp:requests_deferred for llama.cpp's server (the local kind setup).

// Default queue-depth metric: llama.cpp's server, which replaces vLLM locally.
const DefaultQueueDepthMetric = "llamacpp:requests_deferred"

// Prometheus metric-name syntax. The name is spliced into a PromQL query, so
// anything else is rejected rather than escaped.
var metricNameRE = regexp.MustCompile(`^[a-zA-Z_:][a-zA-Z0-9_:]*$`)

type PrometheusMetricsProvider struct {
	api              promv1.API
	queueDepthMetric string
}

func NewPrometheusMetricsProvider(address, queueDepthMetric string) (*PrometheusMetricsProvider, error) {
	if !metricNameRE.MatchString(queueDepthMetric) {
		return nil, fmt.Errorf("invalid queue-depth metric name %q", queueDepthMetric)
	}
	client, err := api.NewClient(api.Config{Address: address})
	if err != nil {
		return nil, fmt.Errorf("creating prometheus client: %w", err)
	}
	return &PrometheusMetricsProvider{api: promv1.NewAPI(client), queueDepthMetric: queueDepthMetric}, nil
}

func (p *PrometheusMetricsProvider) GetQueueDepth(ctx context.Context, targetDeployment string) (int32, error) {
	// "service" is a label Prometheus auto-attaches during scraping (via the
	// model server's ServiceMonitor target discovery), not something the server
	// itself exposes -- verified against a real cluster on 2026-08-23. Assumes
	// the Service name matches the target Deployment's name (true in this
	// project's convention).
	query := fmt.Sprintf("sum(%s{service=%q})", p.queueDepthMetric, targetDeployment)

	result, _, err := p.api.Query(ctx, query, time.Now())
	if err != nil {
		return 0, fmt.Errorf("querying prometheus: %w", err)
	}

	vector, ok := result.(model.Vector)
	if !ok || len(vector) == 0 {
		return 0, fmt.Errorf("no data returned for query %q", query)
	}

	return int32(vector[0].Value), nil
}

// GetGPUUtilization returns fleet-average GPU utilization (0-100) across every
// GPU DCGM is exporting. Deliberately not scoped to a single Deployment -- DCGM
// reports per physical device, with no concept of which Kubernetes workload is
// responsible for the load, unlike vllm:num_requests_waiting which vLLM reports
// per-instance itself.
func (p *PrometheusMetricsProvider) GetGPUUtilization(ctx context.Context) (float64, error) {
	query := "avg(DCGM_FI_DEV_GPU_UTIL)"

	result, _, err := p.api.Query(ctx, query, time.Now())
	if err != nil {
		return 0, fmt.Errorf("querying prometheus: %w", err)
	}

	vector, ok := result.(model.Vector)
	if !ok || len(vector) == 0 {
		return 0, fmt.Errorf("no data returned for query %q", query)
	}

	return float64(vector[0].Value), nil
}
