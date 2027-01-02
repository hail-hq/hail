package cmd

import (
	"encoding/json"
	"net/http"
	"reflect"
	"strings"
	"testing"

	"github.com/hail-hq/hail/cli/internal/client"
)

func sampleCallSettings() client.CallSettingsResponse {
	recordingDays := 30
	return client.CallSettingsResponse{
		FollowCallerLanguage:      false,
		RecordingEnabled:          true,
		RecordingAvailable:        true,
		RecordingRetentionDays:    &recordingDays,
		TranscriptEnabled:         true,
		DefaultMaxDurationSeconds: 300,
	}
}

func TestCallSettings_Show(t *testing.T) {
	srv := newFakeServer(t, http.StatusOK, sampleCallSettings())
	stdout, _, err := runRoot(t,
		map[string]string{"HAIL_API_KEY": "sk_test", "HAIL_API_URL": srv.URL},
		"call", "settings",
	)
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	if srv.lastReq.Method != http.MethodGet || srv.lastReq.URL.Path != "/v1/call-settings" {
		t.Fatalf("unexpected route: %s %s", srv.lastReq.Method, srv.lastReq.URL.Path)
	}
	for _, want := range []string{"Follow caller: no", "Transcripts:   yes, kept while the account is open", "Max length:    5 min (default)", "AI line:       (built-in)"} {
		if !strings.Contains(stdout, want) {
			t.Errorf("want %q in %q", want, stdout)
		}
	}
}

func TestCallSettingsSet_SendsOnlyGivenFlags(t *testing.T) {
	for _, tc := range []struct {
		args []string
		want map[string]any
	}{
		{[]string{"--follow-caller-language"}, map[string]any{"follow_caller_language": true}},
		{[]string{"--follow-caller-language=false"}, map[string]any{"follow_caller_language": false}},
		{[]string{"--max-minutes", "15"}, map[string]any{"max_duration_seconds": float64(900)}},
		{[]string{"--max-minutes", "0"}, map[string]any{"max_duration_seconds": nil}},
		{[]string{"--recording=false", "--recording-days", "7"}, map[string]any{"recording_enabled": false, "recording_retention_days": float64(7)}},
		{[]string{"--recording-days", "keep"}, map[string]any{"recording_retention_days": nil}},
		{[]string{"--ai-line", ""}, map[string]any{"ai_disclosure_line": ""}},
		{[]string{"--transcript=false"}, map[string]any{"transcript_enabled": false}},
		{[]string{"--transcript", "--transcript-days", "7"}, map[string]any{"transcript_enabled": true, "transcript_retention_days": float64(7)}},
		{[]string{"--transcript-days", "30"}, map[string]any{"transcript_retention_days": float64(30)}},
		{[]string{"--transcript-days", "keep"}, map[string]any{"transcript_retention_days": nil}},
	} {
		srv := newFakeServer(t, http.StatusOK, sampleCallSettings())
		_, _, err := runRoot(t,
			map[string]string{"HAIL_API_KEY": "sk_test", "HAIL_API_URL": srv.URL},
			append([]string{"call", "settings", "set"}, tc.args...)...,
		)
		if err != nil {
			t.Fatalf("%v: unexpected error: %v", tc.args, err)
		}
		if srv.lastReq.Method != http.MethodPatch || srv.lastReq.URL.Path != "/v1/call-settings" {
			t.Fatalf("unexpected route: %s %s", srv.lastReq.Method, srv.lastReq.URL.Path)
		}
		var body map[string]any
		_ = json.Unmarshal(srv.lastBody, &body)
		if !reflect.DeepEqual(body, tc.want) {
			t.Errorf("%v: body = %v, want %v", tc.args, body, tc.want)
		}
	}
}

func TestCallSettingsSet_NeedsAFlag(t *testing.T) {
	srv := newFakeServer(t, http.StatusOK, sampleCallSettings())
	_, _, err := runRoot(t,
		map[string]string{"HAIL_API_KEY": "sk_test", "HAIL_API_URL": srv.URL},
		"call", "settings", "set",
	)
	if err == nil || !strings.Contains(err.Error(), "nothing to change") {
		t.Fatalf("want a nothing-to-change error, got %v", err)
	}
	if srv.hits != 0 {
		t.Errorf("no request expected, got %d", srv.hits)
	}
}
