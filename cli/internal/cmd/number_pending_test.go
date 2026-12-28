package cmd

import (
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"

	"github.com/hail-hq/hail/cli/internal/client"
)

const pendingAgent = "0f8fad5b-d9cb-469f-a165-70867728950e"

const pendingRow = `{"id":"` + quoteCheap + `","e164":"+447700900001","country_code":"GB","number_type":"mobile","subject_type":"person","agreed_cents":250,"state":"stopped","stopped_reason":"credits","set_aside_cents":0,"connect_agent_id":"` + pendingAgent + `","created_at":"2026-12-23T00:00:00Z"}`

func newPendingServer(t *testing.T) (*httptest.Server, *[]string, *[]byte) {
	t.Helper()
	var routes []string
	var sent []byte
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		routes = append(routes, r.Method+" "+r.URL.Path)
		w.Header().Set("Content-Type", "application/json")
		switch r.Method {
		case http.MethodPost:
			sent, _ = io.ReadAll(r.Body)
			w.WriteHeader(http.StatusCreated)
			_, _ = w.Write([]byte(pendingRow))
		case http.MethodGet:
			_, _ = w.Write([]byte(`{"items":[` + pendingRow + `]}`))
		case http.MethodDelete:
			w.WriteHeader(http.StatusNoContent)
		}
	}))
	t.Cleanup(srv.Close)
	return srv, &routes, &sent
}

func TestNumberPending_CreateListCancel(t *testing.T) {
	srv, routes, sent := newPendingServer(t)
	env := map[string]string{"HAIL_API_KEY": "sk_test", "HAIL_API_URL": srv.URL}

	stdout, _, err := runRoot(t, env, "numbers", "pending", "create",
		"--quote-id", quoteCheap, "--subject-type", "person", "--expected-total-cents", "250", "--agent-id", pendingAgent)
	if err != nil {
		t.Fatalf("create: %v", err)
	}
	var body map[string]any
	if err := json.Unmarshal(*sent, &body); err != nil {
		t.Fatal(err)
	}
	if body["quote_id"] != quoteCheap || body["subject_type"] != "person" || body["expected_total_cents"] != float64(250) || body["connect_agent_id"] != pendingAgent {
		t.Errorf("body = %v", body)
	}
	if !strings.Contains(stdout, "+447700900001") || !strings.Contains(stdout, "$2.50") || !strings.Contains(stdout, pendingAgent) {
		t.Errorf("create stdout = %q", stdout)
	}

	stdout, _, err = runRoot(t, env, "numbers", "pending", "list")
	if err != nil {
		t.Fatalf("list: %v", err)
	}
	if !strings.Contains(stdout, "stopped (credits)") {
		t.Errorf("list stdout = %q", stdout)
	}

	if _, _, err = runRoot(t, env, "numbers", "pending", "cancel", quoteCheap); err != nil {
		t.Fatalf("cancel: %v", err)
	}
	want := []string{
		"POST /v1/numbers/pending-purchases",
		"GET /v1/numbers/pending-purchases",
		"DELETE /v1/numbers/pending-purchases/" + quoteCheap,
	}
	if strings.Join(*routes, "|") != strings.Join(want, "|") {
		t.Errorf("routes = %v", *routes)
	}
}

func TestNumberPending_ListShowsDocuments(t *testing.T) {
	row := `{"id":"` + quoteCheap + `","e164":"+447700900001","country_code":"GB","number_type":"mobile","subject_type":"person","agreed_cents":250,"state":"waiting"%s,"created_at":"2026-12-23T00:00:00Z"}`
	check := `,"verification_id":"` + pendingAgent + `","verification_state":"approved","buys_after":"2026-12-24T00:00:00Z"`
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		_, _ = fmt.Fprintf(w, `{"items":[`+row+`,`+row+`]}`, check, "")
	}))
	t.Cleanup(srv.Close)
	env := map[string]string{"HAIL_API_KEY": "sk_test", "HAIL_API_URL": srv.URL}
	stdout, _, err := runRoot(t, env, "numbers", "pending", "list")
	if err != nil {
		t.Fatalf("list: %v", err)
	}
	lines := strings.Split(strings.TrimSpace(stdout), "\n")
	if len(lines) != 3 || !strings.HasSuffix(lines[0], "DOCUMENTS") ||
		!strings.Contains(lines[1], "approved, from 2026-12-24") || !strings.HasSuffix(lines[2], "needed") {
		t.Errorf("list stdout = %q", stdout)
	}
}

func TestPendingDocuments(t *testing.T) {
	approved := "approved"
	later := time.Date(2026, 12, 24, 9, 30, 0, 0, time.UTC)
	for _, c := range []struct {
		state client.PendingPurchaseState
		check *string
		after *time.Time
		want  string
	}{
		{client.PendingPurchaseStateWaiting, nil, nil, "needed"},
		{client.PendingPurchaseStateWaiting, &approved, nil, "approved"},
		{client.PendingPurchaseStateWaiting, &approved, &later, "approved, from " + later.Format(utcTSLayout)},
		{client.PendingPurchaseStateBought, nil, nil, "-"},
	} {
		if got := pendingDocuments(&client.PendingPurchase{State: c.state, VerificationState: c.check, BuysAfter: c.after}); got != c.want {
			t.Errorf("%s: got %q, want %q", c.state, got, c.want)
		}
	}
}

func TestNumberPending_RejectsBadInputBeforeNetwork(t *testing.T) {
	srv, routes, _ := newPendingServer(t)
	env := map[string]string{"HAIL_API_KEY": "sk_test", "HAIL_API_URL": srv.URL}
	for _, args := range [][]string{
		{"create", "--subject-type", "person"},
		{"create", "--quote-id", quoteCheap},
		{"create", "--quote-id", "xyz", "--subject-type", "person"},
		{"create", "--quote-id", quoteCheap, "--subject-type", "me"},
		{"create", "--quote-id", quoteCheap, "--subject-type", "person", "--agent-id", "xyz"},
		{"create", "--quote-id", quoteCheap, "--subject-type", "person", "--agent-id", ""},
		{"cancel", "xyz"},
	} {
		if _, _, err := runRoot(t, env, append([]string{"numbers", "pending"}, args...)...); err == nil {
			t.Errorf("%v: expected an error", args)
		}
	}
	if len(*routes) != 0 {
		t.Errorf("requests sent: %v", *routes)
	}
}
