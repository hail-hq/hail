package cmd

import (
	"encoding/json"
	"io"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"github.com/hail-hq/hail/cli/internal/client"
)

func TestKnowledgeAdd_UploadsThenAdds(t *testing.T) {
	var putBody []byte
	var putAuth string
	var addBody map[string]any
	var linkBody map[string]any
	var srv *httptest.Server
	srv = httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		body, _ := io.ReadAll(r.Body)
		w.Header().Set("Content-Type", "application/json")
		switch {
		case r.Method == http.MethodPost && r.URL.Path == "/v1/uploads":
			_ = json.Unmarshal(body, &linkBody)
			w.WriteHeader(http.StatusCreated)
			_ = json.NewEncoder(w).Encode(map[string]any{
				"id": "55555555-5555-5555-5555-555555555555", "purpose": "knowledge_document",
				"upload_url": srv.URL + "/v1/uploads/55555555-5555-5555-5555-555555555555?token=t",
				"method":     "PUT", "content_type": "application/pdf", "max_bytes": 1000,
				"expires_at": time.Now().Add(time.Minute),
			})
		case r.Method == http.MethodPut:
			putBody, putAuth = body, r.Header.Get("Authorization")
			_ = json.NewEncoder(w).Encode(map[string]any{"id": "55555555-5555-5555-5555-555555555555"})
		case r.Method == http.MethodPost && r.URL.Path == "/v1/knowledge/documents":
			_ = json.Unmarshal(body, &addBody)
			w.WriteHeader(http.StatusCreated)
			_ = json.NewEncoder(w).Encode(map[string]any{
				"id": "66666666-6666-6666-6666-666666666666", "name": "Manual",
				"content_type": "application/pdf", "size_bytes": 10, "status": "pending",
				"error": nil, "piece_count": 0,
				"created_at": time.Now(), "updated_at": time.Now(),
			})
		default:
			w.WriteHeader(http.StatusNotFound)
		}
	}))
	t.Cleanup(srv.Close)
	file := filepath.Join(t.TempDir(), "manual.pdf")
	if err := os.WriteFile(file, []byte("%PDF-1.4 x"), 0o600); err != nil {
		t.Fatal(err)
	}
	stdout, _, err := runRoot(t,
		map[string]string{"HAIL_API_KEY": "sk_test", "HAIL_API_URL": srv.URL},
		"knowledge", "add", file, "--name", "Manual",
	)
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	if linkBody["purpose"] != "knowledge_document" || linkBody["content_type"] != "application/pdf" {
		t.Errorf("link body: %v", linkBody)
	}
	if string(putBody) != "%PDF-1.4 x" || putAuth != "" {
		t.Errorf("put body %q auth %q", putBody, putAuth)
	}
	if addBody["upload_id"] != "55555555-5555-5555-5555-555555555555" || addBody["name"] != "Manual" {
		t.Errorf("add body: %v", addBody)
	}
	if !strings.Contains(stdout, "pending") || !strings.Contains(stdout, "hail knowledge get") {
		t.Errorf("stdout: %q", stdout)
	}
}

func TestKnowledgeAdd_UnknownExtensionNeedsAType(t *testing.T) {
	file := filepath.Join(t.TempDir(), "notes.rtf")
	_ = os.WriteFile(file, []byte("x"), 0o600)
	_, _, err := runRoot(t, map[string]string{"HAIL_API_KEY": "sk_test", "HAIL_API_URL": "http://127.0.0.1:1"},
		"knowledge", "add", file)
	if err == nil || !strings.Contains(err.Error(), "--content-type") {
		t.Fatalf("err: %v", err)
	}
}

func TestKnowledgeSearch_PrintsPieces(t *testing.T) {
	srv := newFakeServer(t, http.StatusOK, map[string]any{"results": []map[string]any{{
		"document_id": "66666666-6666-6666-6666-666666666666", "document_name": "Manual",
		"text": "E-204 means grid voltage out of range.", "page": 4, "row": nil, "score": 0.03,
	}}})
	stdout, _, err := runRoot(t,
		map[string]string{"HAIL_API_KEY": "sk_test", "HAIL_API_URL": srv.URL},
		"knowledge", "search", "errore E 204", "--limit", "3",
	)
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	if srv.lastReq.URL.Path != "/v1/knowledge/search" || !strings.Contains(string(srv.lastBody), `"limit":3`) {
		t.Errorf("request: %s %s", srv.lastReq.URL.Path, srv.lastBody)
	}
	if !strings.Contains(stdout, "Manual, page 4") {
		t.Errorf("stdout: %q", stdout)
	}
}

func TestAgentsUpdate_Knowledge(t *testing.T) {
	srv := newFakeServer(t, http.StatusOK, sampleAgent())
	_, _, err := runRoot(t,
		map[string]string{"HAIL_API_KEY": "sk_test", "HAIL_API_URL": srv.URL},
		"agents", "update", "33333333-3333-3333-3333-333333333333", "--knowledge",
	)
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	var body map[string]any
	_ = json.Unmarshal(srv.lastBody, &body)
	if body["knowledge"] != true {
		t.Errorf("body: %s", srv.lastBody)
	}
}

func taggedDocument() map[string]any {
	return map[string]any{
		"id": "66666666-6666-6666-6666-666666666666", "name": "Manual",
		"content_type": "application/pdf", "size_bytes": 10, "status": "ready",
		"error": nil, "piece_count": 3, "created_at": time.Now(), "updated_at": time.Now(),
		"tags": []map[string]any{
			{"type": "brand", "value": "Northgate Solar", "source": "auto"},
			{"type": "serial_id", "value": "NX-3600", "source": "manual"},
			{"type": "serial_id", "value": "NX-5000", "source": "manual"},
		},
	}
}

func TestKnowledgeTag_SendsEachTypeAsAList(t *testing.T) {
	var bodies []map[string]any
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		body, _ := io.ReadAll(r.Body)
		if r.Method != http.MethodPatch || r.URL.Path != "/v1/knowledge/documents/66666666-6666-6666-6666-666666666666/tags" {
			w.WriteHeader(http.StatusNotFound)
			return
		}
		var got map[string]any
		_ = json.Unmarshal(body, &got)
		bodies = append(bodies, got)
		w.Header().Set("Content-Type", "application/json")
		_ = json.NewEncoder(w).Encode(taggedDocument())
	}))
	t.Cleanup(srv.Close)
	stdout, _, err := runRoot(t,
		map[string]string{"HAIL_API_KEY": "sk_test", "HAIL_API_URL": srv.URL},
		"knowledge", "tag", "66666666-6666-6666-6666-666666666666",
		"--serial-id", "NX-3600", "--serial-id", "NX-5000", "--clear-brands",
	)
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	if len(bodies) != 2 {
		t.Fatalf("requests: %v", bodies)
	}
	if bodies[0]["type"] != "brand" || len(bodies[0]["values"].([]any)) != 0 {
		t.Errorf("brand body: %v", bodies[0])
	}
	if bodies[1]["type"] != "serial_id" || len(bodies[1]["values"].([]any)) != 2 {
		t.Errorf("serial body: %v", bodies[1])
	}
	if !strings.Contains(stdout, "Brands:     Northgate Solar (found by Hail)") ||
		!strings.Contains(stdout, "Serial IDs: NX-3600, NX-5000 (set by your team)") {
		t.Errorf("stdout: %q", stdout)
	}
}

func TestKnowledgeTag_NeedsAChange(t *testing.T) {
	_, _, err := runRoot(t, map[string]string{"HAIL_API_KEY": "sk_test", "HAIL_API_URL": "http://127.0.0.1:1"},
		"knowledge", "tag", "66666666-6666-6666-6666-666666666666")
	if err == nil || !strings.Contains(err.Error(), "--brand") {
		t.Fatalf("err: %v", err)
	}
}

func TestKnowledgeFindTags_And_ListBySerialID(t *testing.T) {
	srv := newFakeServer(t, http.StatusAccepted, map[string]any{
		"document_id": "66666666-6666-6666-6666-666666666666", "parts": 4,
	})
	stdout, _, err := runRoot(t,
		map[string]string{"HAIL_API_KEY": "sk_test", "HAIL_API_URL": srv.URL},
		"knowledge", "find-tags", "66666666-6666-6666-6666-666666666666",
	)
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	if srv.lastReq.Method != http.MethodPost || srv.lastReq.URL.Path != "/v1/knowledge/documents/66666666-6666-6666-6666-666666666666/tags/find" {
		t.Errorf("request: %s %s", srv.lastReq.Method, srv.lastReq.URL.Path)
	}
	if !strings.Contains(stdout, "reading 4 part(s)") {
		t.Errorf("stdout: %q", stdout)
	}
	list := newFakeServer(t, http.StatusOK, map[string]any{"items": []any{taggedDocument()}, "next_cursor": nil})
	if _, _, err := runRoot(t,
		map[string]string{"HAIL_API_KEY": "sk_test", "HAIL_API_URL": list.URL},
		"knowledge", "list", "--serial-id", "nx 3600",
	); err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	q := list.lastReq.URL.Query()
	if q.Get("tag_type") != "serial_id" || q.Get("tag_value") != "nx 3600" {
		t.Errorf("query: %v", q)
	}
}

func TestKnowledgeTag_ChecksValuesBeforeAnyRequest(t *testing.T) {
	calls := 0
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		calls++
		w.Header().Set("Content-Type", "application/json")
		_ = json.NewEncoder(w).Encode(taggedDocument())
	}))
	t.Cleanup(srv.Close)
	_, _, err := runRoot(t,
		map[string]string{"HAIL_API_KEY": "sk_test", "HAIL_API_URL": srv.URL},
		"knowledge", "tag", "66666666-6666-6666-6666-666666666666",
		"--brand", "Northgate Solar", "--serial-id=--/--",
	)
	if err == nil || !strings.Contains(err.Error(), "needs at least one letter or digit") || calls != 0 {
		t.Fatalf("err: %v, calls: %d", err, calls)
	}
}

func TestKnowledgeTag_SaysWhatWasSavedWhenTheSecondTypeFails(t *testing.T) {
	calls := 0
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		calls++
		w.Header().Set("Content-Type", "application/json")
		if calls == 2 {
			w.WriteHeader(http.StatusServiceUnavailable)
			_, _ = w.Write([]byte(`{"detail":"try again"}`))
			return
		}
		_ = json.NewEncoder(w).Encode(taggedDocument())
	}))
	t.Cleanup(srv.Close)
	_, _, err := runRoot(t,
		map[string]string{"HAIL_API_KEY": "sk_test", "HAIL_API_URL": srv.URL},
		"knowledge", "tag", "66666666-6666-6666-6666-666666666666",
		"--brand", "Northgate Solar", "--serial-id", "NX-3600",
	)
	if err == nil || !strings.Contains(err.Error(), "brands saved; serial IDs not saved") {
		t.Fatalf("err: %v", err)
	}
}

func TestCheckTagValue_MatchesTheAPIRules(t *testing.T) {
	cases := []struct {
		kind  string
		value string
		ok    bool
	}{
		{"serial_id", "NX-3600", true},
		{"serial_id", "〇〇", true},
		{"serial_id", "--/--", false},
		{"serial_id", strings.Repeat("N", 65), false},
		{"serial_id", "NX" + strings.Repeat(" ", 300) + "3600", false},
		{"brand", strings.Repeat("a", 255), true},
		{"brand", "  ", false},
	}
	for _, c := range cases {
		kind := client.KnowledgeDocumentTagUpdateTypeBrand
		if c.kind == "serial_id" {
			kind = client.KnowledgeDocumentTagUpdateTypeSerialId
		}
		if err := checkTagValue(kind, c.value); (err == nil) != c.ok {
			t.Errorf("%s %q: err %v", c.kind, c.value, err)
		}
	}
}

func TestKnowledgeTag_JSONPartialSaveAndClearedLines(t *testing.T) {
	calls := 0
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		calls++
		w.Header().Set("Content-Type", "application/json")
		if calls == 2 {
			w.WriteHeader(http.StatusServiceUnavailable)
			_, _ = w.Write([]byte(`{"detail":"try again"}`))
			return
		}
		_ = json.NewEncoder(w).Encode(taggedDocument())
	}))
	t.Cleanup(srv.Close)
	stdout, _, err := runRoot(t,
		map[string]string{"HAIL_API_KEY": "sk_test", "HAIL_API_URL": srv.URL},
		"--json", "knowledge", "tag", "66666666-6666-6666-6666-666666666666",
		"--brand", "Northgate Solar", "--serial-id", "NX-3600",
	)
	if err == nil {
		t.Fatal("want an error")
	}
	var out map[string]any
	if jerr := json.Unmarshal([]byte(stdout), &out); jerr != nil {
		t.Fatalf("stdout is not one JSON object: %q", stdout)
	}
	if out["saved"].([]any)[0] != "brand" || out["not_saved"].([]any)[0] != "serial_id" || out["document"] == nil {
		t.Errorf("out: %v", out)
	}

	calls = 0
	stdout, _, err = runRoot(t,
		map[string]string{"HAIL_API_KEY": "sk_test", "HAIL_API_URL": srv.URL},
		"knowledge", "tag", "66666666-6666-6666-6666-666666666666", "--clear-brands",
	)
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	if !strings.Contains(stdout, "Brands:     none (set by your team)") {
		t.Errorf("stdout: %q", stdout)
	}
}
