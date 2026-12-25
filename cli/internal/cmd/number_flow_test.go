package cmd

import (
	"encoding/json"
	"errors"
	"io"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"sync/atomic"
	"testing"

	"github.com/google/uuid"
	openapi_types "github.com/oapi-codegen/runtime/types"

	"github.com/hail-hq/hail/cli/internal/client"
)

const flowNumberID = "11111111-1111-1111-1111-111111111111"

// sampleFlow is the "AI first, then my phone" starting flow as GET returns it.
func sampleFlow() client.FlowOut {
	agentID := openapi_types.UUID(uuid.MustParse("33333333-3333-3333-3333-333333333333"))
	targets := []string{"44444444-4444-4444-4444-444444444444"}
	needs := false
	return client.FlowOut{
		Version: 3,
		Nodes: []client.FlowNodeOut{
			{Key: "start", Kind: client.FlowNodeOutKindStart},
			{Key: "agent", Kind: client.FlowNodeOutKindAgent, AgentId: &agentID},
			{Key: "ring", Kind: client.FlowNodeOutKindRing, Targets: &targets, NeedsTargets: &needs},
		},
		Edges: []client.FlowEdgeIn{
			{FromKey: "start", ToKey: "agent", Kind: client.FlowEdgeInKindNext},
			{FromKey: "agent", ToKey: "ring", Kind: client.FlowEdgeInKindHandover},
		},
	}
}

// flowServer answers the call-flow route and records the request.
type flowServer struct {
	*httptest.Server
	flowHits   int32
	flowMethod string
	flowBody   []byte
}

func newFlowServer(t *testing.T, status int, response any) *flowServer {
	t.Helper()
	fs := &flowServer{}
	mux := http.NewServeMux()
	mux.HandleFunc("/v1/numbers/"+flowNumberID+"/call-flow", func(w http.ResponseWriter, r *http.Request) {
		atomic.AddInt32(&fs.flowHits, 1)
		fs.flowMethod = r.Method
		fs.flowBody, _ = io.ReadAll(r.Body)
		w.Header().Set("Content-Type", "application/json")
		w.WriteHeader(status)
		_ = json.NewEncoder(w).Encode(response)
	})
	fs.Server = httptest.NewServer(mux)
	t.Cleanup(fs.Close)
	return fs
}

func writeFlowFile(t *testing.T, content string) string {
	t.Helper()
	path := filepath.Join(t.TempDir(), "flow.json")
	if err := os.WriteFile(path, []byte(content), 0o600); err != nil {
		t.Fatal(err)
	}
	return path
}

// --------------------------------------------------------------------------- //
// get
// --------------------------------------------------------------------------- //

func TestNumberFlowGet_HappyPath(t *testing.T) {
	srv := newFlowServer(t, http.StatusOK, sampleFlow())

	stdout, _, err := runRoot(t,
		map[string]string{"HAIL_API_KEY": "sk_test", "HAIL_API_URL": srv.URL},
		"numbers", "flow", "get", flowNumberID,
	)
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	if atomic.LoadInt32(&srv.flowHits) != 1 || srv.flowMethod != http.MethodGet {
		t.Fatalf("flow hits %d, method %s", atomic.LoadInt32(&srv.flowHits), srv.flowMethod)
	}
	for _, want := range []string{"version 3", "agent (agent): agent 33333333", "ring (ring): rings 44444444", "agent -> ring (handover)"} {
		if !strings.Contains(stdout, want) {
			t.Errorf("stdout missing %q: %q", want, stdout)
		}
	}
}

func TestNumberFlowGet_NamesSkippedPeople(t *testing.T) {
	flow := sampleFlow()
	targets := []string{"44444444-4444-4444-4444-444444444444", "member:55555555-5555-5555-5555-555555555555"}
	skipped := targets[1:]
	flow.Nodes[2].Targets = &targets
	flow.Nodes[2].SkippedTargets = &skipped
	srv := newFlowServer(t, http.StatusOK, flow)

	stdout, _, err := runRoot(t,
		map[string]string{"HAIL_API_KEY": "sk_test", "HAIL_API_URL": srv.URL},
		"numbers", "flow", "get", flowNumberID,
	)
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	want := "skips member:55555555-5555-5555-5555-555555555555 until their phone is confirmed"
	if !strings.Contains(stdout, want) {
		t.Errorf("stdout missing %q: %q", want, stdout)
	}
}

func TestNumberFlowGet_JSONOutput(t *testing.T) {
	srv := newFlowServer(t, http.StatusOK, sampleFlow())

	stdout, _, err := runRoot(t,
		map[string]string{"HAIL_API_KEY": "sk_test", "HAIL_API_URL": srv.URL},
		"--json", "numbers", "flow", "get", flowNumberID,
	)
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	var got client.FlowOut
	if err := json.Unmarshal([]byte(stdout), &got); err != nil {
		t.Fatalf("--json output is not a flow: %v\n%s", err, stdout)
	}
	if got.Version != 3 || len(got.Nodes) != 3 || len(got.Edges) != 2 {
		t.Errorf("got %+v", got)
	}
}

func TestNumberFlowGet_NoFlowPassesAPIText(t *testing.T) {
	srv := newFlowServer(t, http.StatusNotFound, map[string]string{"detail": "This number has no call flow. Save one first."})

	_, _, err := runRoot(t,
		map[string]string{"HAIL_API_KEY": "sk_test", "HAIL_API_URL": srv.URL},
		"numbers", "flow", "get", flowNumberID,
	)
	if err == nil || err.Error() != "This number has no call flow. Save one first." {
		t.Fatalf("err = %v", err)
	}
}

// --------------------------------------------------------------------------- //
// set
// --------------------------------------------------------------------------- //

func TestNumberFlowSet_SendsFileAsIs(t *testing.T) {
	srv := newFlowServer(t, http.StatusOK, sampleFlow())
	content := `{"nodes":[{"key":"start","kind":"start"},{"key":"ring","kind":"ring","targets":["44444444-4444-4444-4444-444444444444"]},{"key":"end","kind":"end"}],` +
		`"edges":[{"from_key":"start","to_key":"ring","kind":"next"},{"from_key":"ring","to_key":"end","kind":"no_answer"}]}`
	path := writeFlowFile(t, content)

	stdout, _, err := runRoot(t,
		map[string]string{"HAIL_API_KEY": "sk_test", "HAIL_API_URL": srv.URL},
		"numbers", "flow", "set", flowNumberID, "--file", path,
	)
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	if srv.flowMethod != http.MethodPut {
		t.Fatalf("method = %s, want PUT", srv.flowMethod)
	}
	if string(srv.flowBody) != content {
		t.Errorf("body = %s, want the file as is", srv.flowBody)
	}
	if !strings.Contains(stdout, "✓ Call flow saved (version 3)") {
		t.Errorf("stdout = %q", stdout)
	}
}

// TestNumberFlowSet_RoundTripsGetJSON pins that a `flow get --json` file,
// version and read-only needs_targets included, goes back unchanged: the
// API drops needs_targets and checks the version.
func TestNumberFlowSet_RoundTripsGetJSON(t *testing.T) {
	srv := newFlowServer(t, http.StatusOK, sampleFlow())
	raw, _ := json.Marshal(sampleFlow())

	_, _, err := runRootStdin(t,
		map[string]string{"HAIL_API_KEY": "sk_test", "HAIL_API_URL": srv.URL},
		string(raw),
		"numbers", "flow", "set", flowNumberID, "--file", "-",
	)
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	var sent map[string]any
	if err := json.Unmarshal(srv.flowBody, &sent); err != nil {
		t.Fatalf("body parse: %v; raw=%s", err, srv.flowBody)
	}
	if sent["version"] != float64(3) {
		t.Errorf("version = %v, want 3", sent["version"])
	}
}

func TestNumberFlowSet_RequiresFile(t *testing.T) {
	srv := newFlowServer(t, http.StatusOK, sampleFlow())

	_, _, err := runRoot(t,
		map[string]string{"HAIL_API_KEY": "sk_test", "HAIL_API_URL": srv.URL},
		"numbers", "flow", "set", flowNumberID,
	)
	if !errors.Is(err, errInvalidInputs) {
		t.Fatalf("want errInvalidInputs, got %v", err)
	}
	if atomic.LoadInt32(&srv.flowHits) != 0 {
		t.Errorf("server should not be called, got %d", atomic.LoadInt32(&srv.flowHits))
	}
}

func TestNumberFlowSet_RejectsNonObjectLocally(t *testing.T) {
	srv := newFlowServer(t, http.StatusOK, sampleFlow())
	path := writeFlowFile(t, `[1, 2]`)

	_, _, err := runRoot(t,
		map[string]string{"HAIL_API_KEY": "sk_test", "HAIL_API_URL": srv.URL},
		"numbers", "flow", "set", flowNumberID, "--file", path,
	)
	if err == nil || !strings.Contains(err.Error(), "one JSON object") {
		t.Fatalf("err = %v", err)
	}
	if atomic.LoadInt32(&srv.flowHits) != 0 {
		t.Errorf("server should not be called")
	}
}

func TestNumberFlowSet_ConflictSaysReadAgain(t *testing.T) {
	srv := newFlowServer(t, http.StatusConflict, map[string]string{"detail": "The call flow changed since you opened it. Reload it and try again."})
	path := writeFlowFile(t, `{"nodes":[],"edges":[],"version":2}`)

	_, _, err := runRoot(t,
		map[string]string{"HAIL_API_KEY": "sk_test", "HAIL_API_URL": srv.URL},
		"numbers", "flow", "set", flowNumberID, "--file", path,
	)
	if err == nil || !strings.Contains(err.Error(), "The call flow changed since you opened it.") ||
		!strings.Contains(err.Error(), "hail numbers flow get "+flowNumberID+" --json > flow-latest.json") {
		t.Fatalf("err = %v", err)
	}
}

func TestNumberFlowSet_RuleErrorsNameTheStep(t *testing.T) {
	srv := newFlowServer(t, http.StatusUnprocessableEntity, map[string]any{"detail": []map[string]any{
		{"loc": []any{"body", "nodes", "ring"}, "msg": "Pick at least one person to ring.", "type": "value_error"},
		{"loc": []any{"body", "nodes", "ring", "ring_seconds"}, "msg": "A ring step needs a ring time. Set one.", "type": "value_error"},
		{"loc": []any{"body"}, "msg": "The flow needs a start step.", "type": "value_error"},
		{"loc": []any{"body", "nodes", 1, "ring_second"}, "msg": "Extra inputs are not permitted", "type": "extra_forbidden"},
	}})
	path := writeFlowFile(t, `{"nodes":[],"edges":[]}`)

	_, _, err := runRoot(t,
		map[string]string{"HAIL_API_KEY": "sk_test", "HAIL_API_URL": srv.URL},
		"numbers", "flow", "set", flowNumberID, "--file", path,
	)
	if err == nil {
		t.Fatal("expected error on 422")
	}
	for _, want := range []string{
		"step ring: Pick at least one person to ring.",
		"step ring, field ring_seconds: A ring step needs a ring time. Set one.",
		"  The flow needs a start step.",
		"nodes.1.ring_second: Extra inputs are not permitted",
	} {
		if !strings.Contains(err.Error(), want) {
			t.Errorf("err missing %q: %v", want, err)
		}
	}
}

// --------------------------------------------------------------------------- //
// delete
// --------------------------------------------------------------------------- //

func TestNumberFlowDelete_HappyPath(t *testing.T) {
	srv := newFlowServer(t, http.StatusNoContent, nil)

	stdout, _, err := runRoot(t,
		map[string]string{"HAIL_API_KEY": "sk_test", "HAIL_API_URL": srv.URL},
		"numbers", "flow", "delete", flowNumberID,
	)
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	if srv.flowMethod != http.MethodDelete || atomic.LoadInt32(&srv.flowHits) != 1 {
		t.Fatalf("method %s, hits %d", srv.flowMethod, atomic.LoadInt32(&srv.flowHits))
	}
	if !strings.Contains(stdout, "✓ Call flow deleted") || !strings.Contains(stdout, "takes no calls until it gets an agent or a new flow") {
		t.Errorf("stdout = %q", stdout)
	}
}

func TestNumberFlowDelete_NotFoundPassesAPIText(t *testing.T) {
	srv := newFlowServer(t, http.StatusNotFound, map[string]string{"detail": "Number not found."})

	_, _, err := runRoot(t,
		map[string]string{"HAIL_API_KEY": "sk_test", "HAIL_API_URL": srv.URL},
		"numbers", "flow", "delete", flowNumberID,
	)
	if err == nil || err.Error() != "Number not found." {
		t.Fatalf("err = %v", err)
	}
}

// TestUnusedFlowFile_SkipsExistingFiles pins that a repeated conflict never
// names a file that holds an earlier edit.
func TestUnusedFlowFile_SkipsExistingFiles(t *testing.T) {
	t.Chdir(t.TempDir())
	for _, want := range []string{"flow-latest.json", "flow-latest-2.json", "flow-latest-3.json"} {
		got := unusedFlowFile()
		if got != want {
			t.Fatalf("got %q, want %q", got, want)
		}
		if err := os.WriteFile(got, []byte("{}"), 0o600); err != nil {
			t.Fatal(err)
		}
	}
}
