package cmd

import (
	"net/http"
	"strings"
	"testing"

	"github.com/hail-hq/hail/cli/internal/client"
)

func TestCallSuppressionsList_RendersRows(t *testing.T) {
	items := []client.SuppressionResponse{
		sampleSuppression("33333333-3333-3333-3333-333333333331", "+15551110003", "the person asked on a call not to be called again", "call_request"),
	}
	srv := newFakeServer(t, http.StatusOK, client.SuppressionListResponse{Items: items})

	stdout, _, err := runRoot(t,
		map[string]string{"HAIL_API_KEY": "sk_test", "HAIL_API_URL": srv.URL},
		"call", "suppressions", "list",
	)
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	if srv.lastReq.Method != http.MethodGet || srv.lastReq.URL.Path != "/v1/calls/suppressions" {
		t.Fatalf("unexpected route: %s %s", srv.lastReq.Method, srv.lastReq.URL.Path)
	}
	for _, want := range []string{"+15551110003", "call_request"} {
		if !strings.Contains(stdout, want) {
			t.Errorf("missing %q in stdout:\n%s", want, stdout)
		}
	}
}

func TestCallSuppressionsDelete_HappyPath(t *testing.T) {
	srv := newFakeServer(t, http.StatusNoContent, nil)

	stdout, _, err := runRoot(t,
		map[string]string{"HAIL_API_KEY": "sk_test", "HAIL_API_URL": srv.URL},
		"call", "suppressions", "delete", "+15551110003",
	)
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	if srv.lastReq.Method != http.MethodDelete || srv.lastReq.URL.Path != "/v1/calls/suppressions/+15551110003" {
		t.Fatalf("unexpected route: %s %s", srv.lastReq.Method, srv.lastReq.URL.Path)
	}
	if !strings.Contains(stdout, "Removed +15551110003") {
		t.Errorf("stdout missing confirmation: %q", stdout)
	}
}
