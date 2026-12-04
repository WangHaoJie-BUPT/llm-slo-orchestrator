package router

import (
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"

	"github.com/bupt20220407/llm-slo-orchestrator/internal/api"
	"github.com/bupt20220407/llm-slo-orchestrator/internal/picker"
)

func TestPrefillReleasedAtFirstContentAndStreamEnd(t *testing.T) {
	policy := testPolicy("slo-prefix-affinity")
	policy.PrefillTokenPenaltyPerK = time.Millisecond
	selectedPicker := picker.LeastOutstanding{}
	handler, err := New(policy, selectedPicker, []TargetConfig{
		{ID: "a", BaseURL: "http://localhost:1", Ready: true, Healthy: true},
		{ID: "b", BaseURL: "http://localhost:2", Ready: true, Healthy: true},
	}, nil)
	if err != nil {
		t.Fatal(err)
	}
	req := api.Request{Model: policy.Model, PromptTokens: 2048}
	decision, first, err := handler.reserve(req, 0, policy, selectedPicker, "")
	if err != nil || decision.SelectedEndpoint != "a" {
		t.Fatalf("first reservation: %+v %v", decision, err)
	}
	decision, second, err := handler.reserve(req, 1, policy, selectedPicker, "")
	if err != nil || decision.SelectedEndpoint != "b" {
		t.Fatalf("second reservation: %+v %v", decision, err)
	}
	first.observe([]byte("data: {\"choices\":[{\"delta\":{\"role\":\"assistant\"}}]}\n\n"))
	first.observe([]byte("data: {\"choices\":[{\"delta\":{\"content\":\"hel"))
	if got := first.target.prefillTokens.Load(); got != 2048 {
		t.Fatalf("prefill before content: %d", got)
	}
	first.observe([]byte("lo\"}}]}\n\n"))
	if first.target.prefillTokens.Load() != 0 || first.target.outstanding.Load() != 1 {
		t.Fatal("first content must release prefill only")
	}
	first.finish()
	second.finish()
	if first.target.outstanding.Load() != 0 || second.target.outstanding.Load() != 0 || second.target.prefillTokens.Load() != 0 {
		t.Fatal("reservations leaked on stream end or early failure")
	}
}

func TestPrefixHintSurvivesRequestsAndExpiresOnHealthTransition(t *testing.T) {
	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "text/event-stream")
		_, _ = io.WriteString(w, "data: {\"choices\":[{\"delta\":{\"content\":\"ok\"}}]}\n\ndata: [DONE]\n\n")
	}))
	defer upstream.Close()
	policy := testPolicy("slo-prefix-affinity")
	policy.PrefixHintTTL = time.Minute
	policy.Weights = api.RoutingWeights{Queue: 35, TTFTRisk: 35, Prefix: 20, Utilization: 10}
	handler, err := New(policy, picker.SLOAware{}, []TargetConfig{
		{ID: "a", BaseURL: upstream.URL, Ready: true, Healthy: true, Waiting: 1},
		{ID: "b", BaseURL: upstream.URL, Ready: true, Healthy: true},
	}, nil)
	if err != nil {
		t.Fatal(err)
	}
	pick := func(tenant string) string {
		req := httptest.NewRequest(http.MethodPost, "/v1/chat/completions", strings.NewReader(`{"model":"`+policy.Model+`","stream":true}`))
		req.Header.Set("X-Tenant-ID", tenant)
		req.Header.Set("X-Prefix-Key", "shared-key")
		response := httptest.NewRecorder()
		handler.ServeHTTP(response, req)
		if response.Code != 200 {
			t.Fatalf("HTTP %d: %s", response.Code, response.Body)
		}
		return response.Header().Get("X-LLM-Endpoint")
	}
	if got := pick("tenant-a"); got != "b" {
		t.Fatalf("cold choice: %q", got)
	}
	if err := handler.SetEndpointMetrics("a", EndpointMetrics{}); err != nil {
		t.Fatal(err)
	}
	if got := pick("tenant-a"); got != "b" {
		t.Fatalf("warm choice: %q", got)
	}
	if got := pick("tenant-b"); got != "a" {
		t.Fatalf("tenant isolation: %q", got)
	}
	if err := handler.SetEndpointHealth("b", false, time.Now()); err != nil {
		t.Fatal(err)
	}
	if err := handler.SetEndpointHealth("b", true, time.Now()); err != nil {
		t.Fatal(err)
	}
	if got := pick("tenant-a"); got != "a" {
		t.Fatalf("choice after recovery: %q", got)
	}
}
