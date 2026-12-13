package cmd

import (
	"encoding/json"
	"net/http"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"github.com/google/uuid"
	openapi_types "github.com/oapi-codegen/runtime/types"

	"github.com/hail-hq/hail/cli/internal/client"
)

const (
	testDomainID = "11111111-1111-1111-1111-111111111111"
	testInboxID  = "44444444-4444-4444-4444-444444444444"
	testAgentID  = "55555555-5555-5555-5555-555555555555"
)

func sampleEmailInboxResponse(withAgent bool) client.EmailInboxResponse {
	resp := client.EmailInboxResponse{
		Id:            openapi_types.UUID(uuid.MustParse(testInboxID)),
		EmailDomainId: openapi_types.UUID(uuid.MustParse(testDomainID)),
		Name:          "sales",
		Address:       "sales@acme.com",
		AgentScope:    client.EmailInboxResponseAgentScope("members"),
		CreatedAt:     time.Date(2026, 12, 12, 12, 0, 0, 0, time.UTC),
	}
	if withAgent {
		agent := openapi_types.UUID(uuid.MustParse(testAgentID))
		resp.AgentId = &agent
		resp.AgentScope = client.EmailInboxResponseAgentScope("anyone")
	}
	return resp
}

func emailInboxEnv(url string) map[string]string {
	return map[string]string{"HAIL_API_KEY": "sk_test", "HAIL_API_URL": url}
}

func TestEmailInbox_ListPrintsRows(t *testing.T) {
	srv := newFakeServer(t, http.StatusOK, client.EmailInboxListResponse{
		Items: []client.EmailInboxResponse{sampleEmailInboxResponse(true)},
	})

	stdout, _, err := runRoot(t, emailInboxEnv(srv.URL), "email", "inbox", "list", testDomainID)
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	if got := atomic.LoadInt32(&srv.hits); got != 1 {
		t.Fatalf("expected 1 request, got %d", got)
	}
	if srv.lastReq.Method != http.MethodGet || srv.lastReq.URL.Path != "/v1/email-domains/"+testDomainID+"/inboxes" {
		t.Fatalf("request = %s %s", srv.lastReq.Method, srv.lastReq.URL.Path)
	}
	for _, want := range []string{"ADDRESS", "sales@acme.com", testAgentID, "anyone"} {
		if !strings.Contains(stdout, want) {
			t.Errorf("stdout missing %q: %q", want, stdout)
		}
	}
}

func TestEmailInbox_ListEmpty(t *testing.T) {
	srv := newFakeServer(t, http.StatusOK, client.EmailInboxListResponse{Items: []client.EmailInboxResponse{}})

	stdout, _, err := runRoot(t, emailInboxEnv(srv.URL), "email", "inbox", "list", testDomainID)
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	if stdout != "(no email inboxes)\n" {
		t.Fatalf("stdout = %q", stdout)
	}
}

func TestEmailInbox_CreateSendsBody(t *testing.T) {
	srv := newFakeServer(t, http.StatusCreated, sampleEmailInboxResponse(true))

	stdout, _, err := runRoot(t, emailInboxEnv(srv.URL),
		"email", "inbox", "create", testDomainID,
		"--name", "sales", "--agent", testAgentID, "--scope", "anyone",
	)
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	if got := atomic.LoadInt32(&srv.hits); got != 1 {
		t.Fatalf("expected 1 request, got %d", got)
	}
	if srv.lastReq.Method != http.MethodPost || srv.lastReq.URL.Path != "/v1/email-domains/"+testDomainID+"/inboxes" {
		t.Fatalf("request = %s %s", srv.lastReq.Method, srv.lastReq.URL.Path)
	}
	var body map[string]any
	if err := json.Unmarshal(srv.lastBody, &body); err != nil {
		t.Fatalf("body parse: %v; raw=%s", err, srv.lastBody)
	}
	if body["name"] != "sales" || body["agent_id"] != testAgentID || body["agent_scope"] != "anyone" || len(body) != 3 {
		t.Fatalf("body = %v", body)
	}
	if !strings.Contains(stdout, "Address:      sales@acme.com") {
		t.Errorf("stdout missing address: %q", stdout)
	}
}

func TestEmailInbox_CreateNameOnlyOmitsAgentAndScope(t *testing.T) {
	srv := newFakeServer(t, http.StatusCreated, sampleEmailInboxResponse(false))

	stdout, _, err := runRoot(t, emailInboxEnv(srv.URL),
		"email", "inbox", "create", testDomainID, "--name", "sales",
	)
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	var body map[string]any
	if err := json.Unmarshal(srv.lastBody, &body); err != nil {
		t.Fatalf("body parse: %v; raw=%s", err, srv.lastBody)
	}
	// Left out, so the server applies its own default scope.
	if body["name"] != "sales" || len(body) != 1 {
		t.Fatalf("body = %v", body)
	}
	if !strings.Contains(stdout, "the domain's own agent") {
		t.Errorf("stdout missing agent line: %q", stdout)
	}
}

func TestEmailInbox_CreateRefusesBadFlags(t *testing.T) {
	cases := map[string]struct {
		args []string
		want string
	}{
		"no name":   {nil, "--name"},
		"bad agent": {[]string{"--name", "sales", "--agent", "not-a-uuid"}, "--agent must be an agent UUID"},
		"bad scope": {[]string{"--name", "sales", "--scope", "everyone"}, "--scope must be"},
	}
	for name, tc := range cases {
		t.Run(name, func(t *testing.T) {
			srv := newFakeServer(t, http.StatusCreated, sampleEmailInboxResponse(false))
			args := append([]string{"email", "inbox", "create", testDomainID}, tc.args...)
			_, stderr, err := runRoot(t, emailInboxEnv(srv.URL), args...)
			if err == nil || !strings.Contains(err.Error()+stderr, tc.want) {
				t.Fatalf("err = %v; stderr = %q", err, stderr)
			}
			if got := atomic.LoadInt32(&srv.hits); got != 0 {
				t.Fatalf("expected no request, got %d", got)
			}
		})
	}
}

func TestEmailInbox_UpdateClearAgentSendsNull(t *testing.T) {
	srv := newFakeServer(t, http.StatusOK, sampleEmailInboxResponse(false))

	_, _, err := runRoot(t, emailInboxEnv(srv.URL),
		"email", "inbox", "update", testInboxID, "--clear-agent",
	)
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	if got := atomic.LoadInt32(&srv.hits); got != 1 {
		t.Fatalf("expected 1 request, got %d", got)
	}
	if srv.lastReq.Method != http.MethodPatch || srv.lastReq.URL.Path != "/v1/email-inboxes/"+testInboxID {
		t.Fatalf("request = %s %s", srv.lastReq.Method, srv.lastReq.URL.Path)
	}
	var body map[string]any
	if err := json.Unmarshal(srv.lastBody, &body); err != nil {
		t.Fatalf("body parse: %v; raw=%s", err, srv.lastBody)
	}
	if value, ok := body["agent_id"]; !ok || value != nil || len(body) != 1 {
		t.Fatalf("body = %v", body)
	}
}

func TestEmailInbox_UpdateSendsOnlyChangedFields(t *testing.T) {
	srv := newFakeServer(t, http.StatusOK, sampleEmailInboxResponse(true))

	_, _, err := runRoot(t, emailInboxEnv(srv.URL),
		"email", "inbox", "update", testInboxID,
		"--name", "support", "--agent", testAgentID, "--scope", "anyone",
	)
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	var body map[string]any
	if err := json.Unmarshal(srv.lastBody, &body); err != nil {
		t.Fatalf("body parse: %v; raw=%s", err, srv.lastBody)
	}
	if body["name"] != "support" || body["agent_id"] != testAgentID || body["agent_scope"] != "anyone" || len(body) != 3 {
		t.Fatalf("body = %v", body)
	}
}

func TestEmailInbox_UpdateRefusesBadFlags(t *testing.T) {
	cases := map[string]struct {
		args []string
		want string
	}{
		"agent and clear": {[]string{"--agent", testAgentID, "--clear-agent"}, "not both"},
		"no change":       {nil, "pass --name"},
		"empty name":      {[]string{"--name", ""}, "--name cannot be empty"},
		"bad agent":       {[]string{"--agent", "not-a-uuid"}, "--agent must be an agent UUID"},
	}
	for name, tc := range cases {
		t.Run(name, func(t *testing.T) {
			srv := newFakeServer(t, http.StatusOK, sampleEmailInboxResponse(false))
			args := append([]string{"email", "inbox", "update", testInboxID}, tc.args...)
			_, _, err := runRoot(t, emailInboxEnv(srv.URL), args...)
			if err == nil || !strings.Contains(err.Error(), tc.want) {
				t.Fatalf("err = %v", err)
			}
			if got := atomic.LoadInt32(&srv.hits); got != 0 {
				t.Fatalf("expected no request, got %d", got)
			}
		})
	}
}

func TestEmailInbox_Delete(t *testing.T) {
	srv := newFakeServer(t, http.StatusNoContent, nil)

	stdout, _, err := runRoot(t, emailInboxEnv(srv.URL), "email", "inbox", "delete", testInboxID)
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	if srv.lastReq.Method != http.MethodDelete || srv.lastReq.URL.Path != "/v1/email-inboxes/"+testInboxID {
		t.Fatalf("request = %s %s", srv.lastReq.Method, srv.lastReq.URL.Path)
	}
	if !strings.Contains(stdout, "Email inbox "+testInboxID+" deleted") {
		t.Errorf("stdout missing confirmation: %q", stdout)
	}
}

func TestEmailInbox_DeleteInvalidUUID(t *testing.T) {
	srv := newFakeServer(t, http.StatusNoContent, nil)

	_, _, err := runRoot(t, emailInboxEnv(srv.URL), "email", "inbox", "delete", "not-a-uuid")
	if err == nil {
		t.Fatal("expected error on invalid uuid")
	}
	if got := atomic.LoadInt32(&srv.hits); got != 0 {
		t.Fatalf("server should not have been hit, got %d", got)
	}
}

func TestEmailInbox_CreatePassesServerRefusalThrough(t *testing.T) {
	srv := newFakeServer(t, http.StatusConflict, map[string]string{"detail": "That email inbox name is taken on this domain."})

	_, _, err := runRoot(t, emailInboxEnv(srv.URL),
		"email", "inbox", "create", testDomainID, "--name", "sales",
	)
	if err == nil || !strings.Contains(err.Error(), "taken") {
		t.Fatalf("err = %v", err)
	}
}

func TestEmailGet_PrintsEmailInboxAddress(t *testing.T) {
	email := sampleEmailResponse()
	email.EmailInbox = &client.EmailInboxRef{
		Id:      openapi_types.UUID(uuid.MustParse(testInboxID)),
		Name:    "sales",
		Address: "sales@acme.com",
	}
	srv := newFakeServer(t, http.StatusOK, email)

	stdout, _, err := runRoot(t, emailInboxEnv(srv.URL), "email", "get", "11111111-1111-1111-1111-111111111111")
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	if !strings.Contains(stdout, "Email inbox:") || !strings.Contains(stdout, "sales@acme.com") {
		t.Errorf("stdout missing email inbox line: %q", stdout)
	}
}
