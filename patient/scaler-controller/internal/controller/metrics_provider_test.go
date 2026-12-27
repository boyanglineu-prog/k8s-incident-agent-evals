package controller

import (
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"testing"
)

func TestPrometheusMetricsProvider_GetQueueDepth(t *testing.T) {
	var gotQuery string
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if err := r.ParseForm(); err != nil {
			t.Fatalf("parsing request: %v", err)
		}
		gotQuery = r.Form.Get("query")
		w.Header().Set("Content-Type", "application/json")
		response := map[string]interface{}{
			"status": "success",
			"data": map[string]interface{}{
				"resultType": "vector",
				"result": []map[string]interface{}{
					{
						"metric": map[string]string{"service": "model-server"},
						"value":  []interface{}{1700000000, "42"},
					},
				},
			},
		}
		if err := json.NewEncoder(w).Encode(response); err != nil {
			t.Fatalf("failed to encode fake response: %v", err)
		}
	}))
	defer server.Close()

	provider, err := NewPrometheusMetricsProvider(server.URL, DefaultQueueDepthMetric)
	if err != nil {
		t.Fatalf("NewPrometheusMetricsProvider() error = %v", err)
	}

	got, err := provider.GetQueueDepth(context.Background(), "model-server")
	if err != nil {
		t.Fatalf("GetQueueDepth() error = %v", err)
	}

	if got != 42 {
		t.Errorf("GetQueueDepth() = %d, want 42", got)
	}
	if want := `sum(llamacpp:requests_deferred{service="model-server"})`; gotQuery != want {
		t.Errorf("query = %q, want %q", gotQuery, want)
	}
}

func TestNewPrometheusMetricsProvider_RejectsInvalidMetricName(t *testing.T) {
	for _, name := range []string{"", "up{job=\"x\"}", "sum(x)", "a b", "1abc"} {
		if _, err := NewPrometheusMetricsProvider("http://localhost:9090", name); err == nil {
			t.Errorf("NewPrometheusMetricsProvider(%q) error = nil, want error", name)
		}
	}
	if _, err := NewPrometheusMetricsProvider("http://localhost:9090", "vllm:num_requests_waiting"); err != nil {
		t.Errorf("vLLM metric name rejected: %v", err)
	}
}

func TestPrometheusMetricsProvider_GetGPUUtilization(t *testing.T) {
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		response := map[string]interface{}{
			"status": "success",
			"data": map[string]interface{}{
				"resultType": "vector",
				"result": []map[string]interface{}{
					{
						"metric": map[string]string{},
						"value":  []interface{}{1700000000, "73.5"},
					},
				},
			},
		}
		if err := json.NewEncoder(w).Encode(response); err != nil {
			t.Fatalf("failed to encode fake response: %v", err)
		}
	}))
	defer server.Close()

	provider, err := NewPrometheusMetricsProvider(server.URL, DefaultQueueDepthMetric)
	if err != nil {
		t.Fatalf("NewPrometheusMetricsProvider() error = %v", err)
	}

	got, err := provider.GetGPUUtilization(context.Background())
	if err != nil {
		t.Fatalf("GetGPUUtilization() error = %v", err)
	}

	if got != 73.5 {
		t.Errorf("GetGPUUtilization() = %v, want 73.5", got)
	}
}
