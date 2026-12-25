package cmd

import (
	"encoding/json"
	"errors"
	"net/http"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"github.com/google/uuid"
	openapi_types "github.com/oapi-codegen/runtime/types"

	"github.com/hail-hq/hail/cli/internal/client"
)

const phoneCheckID = "55555555-5555-5555-5555-555555555555"

func samplePhoneCheck(status client.PhoneCheckResponseStatus) client.PhoneCheckResponse {
	sent := client.PhoneCheckResponseLastSendSent
	return client.PhoneCheckResponse{
		Id:        openapi_types.UUID(uuid.MustParse(phoneCheckID)),
		PhoneE164: "+12025550142",
		Method:    client.PhoneCheckResponseMethodSms,
		Status:    status,
		LastSend:  &sent,
		CreatedAt: time.Date(2026, 12, 1, 12, 0, 0, 0, time.UTC),
	}
}

func TestPhoneChecksStart_HappyPath(t *testing.T) {
	srv := newFakeServer(t, http.StatusCreated, samplePhoneCheck(client.PhoneCheckResponseStatusPending))

	stdout, _, err := runRoot(t,
		map[string]string{"HAIL_API_KEY": "sk_test", "HAIL_API_URL": srv.URL},
		"phone-checks", "start", "+12025550142", "--method", "sms",
	)
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	if srv.lastReq.Method != http.MethodPost || srv.lastReq.URL.Path != "/v1/phone-checks" {
		t.Fatalf("unexpected route: %s %s", srv.lastReq.Method, srv.lastReq.URL.Path)
	}
	var body map[string]any
	if err := json.Unmarshal(srv.lastBody, &body); err != nil {
		t.Fatalf("body parse: %v", err)
	}
	if body["phone_e164"] != "+12025550142" || body["method"] != "sms" {
		t.Errorf("body = %v", body)
	}
	if _, present := body["language"]; present {
		t.Errorf("language should be omitted, got %v", body["language"])
	}
	if !strings.Contains(stdout, "hail phone-checks confirm "+phoneCheckID+" <code>") {
		t.Errorf("stdout missing confirm hint: %q", stdout)
	}
}

func TestPhoneChecksGet_ShowsTheCallAndTheWaysToSendACode(t *testing.T) {
	failed := client.PhoneCheckResponseLastCallFailed
	for _, tc := range []struct {
		methods []client.PhoneCheckResponseMethods
		want    string
	}{
		{[]client.PhoneCheckResponseMethods{"sms", "call"}, "Codes:  sms, call"},
		{[]client.PhoneCheckResponseMethods{}, "Codes:  cannot reach this phone"},
	} {
		check := samplePhoneCheck(client.PhoneCheckResponseStatusPending)
		check.Methods, check.LastCall = &tc.methods, &failed
		srv := newFakeServer(t, http.StatusOK, check)
		stdout, _, err := runRoot(t,
			map[string]string{"HAIL_API_KEY": "sk_test", "HAIL_API_URL": srv.URL},
			"phone-checks", "get", phoneCheckID,
		)
		if err != nil {
			t.Fatalf("unexpected error: %v", err)
		}
		if srv.lastReq.Method != http.MethodGet || srv.lastReq.URL.Path != "/v1/phone-checks/"+phoneCheckID {
			t.Fatalf("unexpected route: %s %s", srv.lastReq.Method, srv.lastReq.URL.Path)
		}
		if !strings.Contains(stdout, tc.want) || !strings.Contains(stdout, "Call:   failed") {
			t.Errorf("stdout = %q", stdout)
		}
	}
}

func TestPhoneChecksStart_CallWithLanguage(t *testing.T) {
	srv := newFakeServer(t, http.StatusCreated, samplePhoneCheck(client.PhoneCheckResponseStatusPending))

	_, _, err := runRoot(t,
		map[string]string{"HAIL_API_KEY": "sk_test", "HAIL_API_URL": srv.URL},
		"phone-checks", "start", "+12025550143", "--method", "call", "--language", "de",
	)
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	var body client.PhoneCheckCreate
	if err := json.Unmarshal(srv.lastBody, &body); err != nil {
		t.Fatalf("body parse: %v", err)
	}
	if body.Method != client.PhoneCheckCreateMethodCall || body.Language == nil || *body.Language != "de" {
		t.Errorf("body = %+v", body)
	}
}

func TestPhoneChecksStart_RequiresMethod(t *testing.T) {
	srv := newFakeServer(t, http.StatusCreated, samplePhoneCheck(client.PhoneCheckResponseStatusPending))

	_, _, err := runRoot(t,
		map[string]string{"HAIL_API_KEY": "sk_test", "HAIL_API_URL": srv.URL},
		"phone-checks", "start", "+12025550142",
	)
	if !errors.Is(err, errInvalidInputs) {
		t.Fatalf("want errInvalidInputs, got %v", err)
	}
	if got := atomic.LoadInt32(&srv.hits); got != 0 {
		t.Fatalf("server should not have been called, got %d hits", got)
	}
}

func TestPhoneChecksStart_RejectsUnknownMethod(t *testing.T) {
	srv := newFakeServer(t, http.StatusCreated, samplePhoneCheck(client.PhoneCheckResponseStatusPending))

	_, stderr, err := runRoot(t,
		map[string]string{"HAIL_API_KEY": "sk_test", "HAIL_API_URL": srv.URL},
		"phone-checks", "start", "+12025550142", "--method", "email",
	)
	if !errors.Is(err, errInvalidInputs) {
		t.Fatalf("want errInvalidInputs, got %v", err)
	}
	if !strings.Contains(stderr, "--method must be sms or call") {
		t.Errorf("stderr = %q", stderr)
	}
	if got := atomic.LoadInt32(&srv.hits); got != 0 {
		t.Fatalf("server should not have been called, got %d hits", got)
	}
}

func TestPhoneChecksConfirm_HappyPath(t *testing.T) {
	srv := newFakeServer(t, http.StatusOK, samplePhoneCheck(client.PhoneCheckResponseStatusVerified))

	stdout, _, err := runRoot(t,
		map[string]string{"HAIL_API_KEY": "sk_test", "HAIL_API_URL": srv.URL},
		"phone-checks", "confirm", phoneCheckID, "123456",
	)
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	if srv.lastReq.Method != http.MethodPost || srv.lastReq.URL.Path != "/v1/phone-checks/"+phoneCheckID+"/confirm" {
		t.Fatalf("unexpected route: %s %s", srv.lastReq.Method, srv.lastReq.URL.Path)
	}
	var body client.PhoneCheckConfirm
	if err := json.Unmarshal(srv.lastBody, &body); err != nil || body.Code != "123456" {
		t.Errorf("body = %s", srv.lastBody)
	}
	if !strings.Contains(stdout, "Status: verified") || strings.Contains(stdout, "Next:") {
		t.Errorf("stdout = %q", stdout)
	}
}

func TestPhoneChecksConfirm_WrongCodeShowsAPIText(t *testing.T) {
	srv := newFakeServer(t, http.StatusUnprocessableEntity, client.HTTPValidationError{
		Detail: &[]client.ValidationError{{Msg: "That code is wrong. 2 tries left.", Type: "value_error"}},
	})

	_, _, err := runRoot(t,
		map[string]string{"HAIL_API_KEY": "sk_test", "HAIL_API_URL": srv.URL},
		"phone-checks", "confirm", phoneCheckID, "000000",
	)
	if err == nil || !strings.Contains(err.Error(), "That code is wrong. 2 tries left.") {
		t.Fatalf("err = %v", err)
	}
}

func TestPhoneChecksConfirm_JSONOutput(t *testing.T) {
	srv := newFakeServer(t, http.StatusOK, samplePhoneCheck(client.PhoneCheckResponseStatusVerified))

	stdout, _, err := runRoot(t,
		map[string]string{"HAIL_API_KEY": "sk_test", "HAIL_API_URL": srv.URL},
		"--json", "phone-checks", "confirm", phoneCheckID, "123456",
	)
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	var got client.PhoneCheckResponse
	if err := json.Unmarshal([]byte(stdout), &got); err != nil {
		t.Fatalf("--json output is not a phone check: %v\n%s", err, stdout)
	}
	if got.Status != client.PhoneCheckResponseStatusVerified {
		t.Errorf("status = %s", got.Status)
	}
}

// TestPhoneChecksStart_VerifiedPhoneStillShowsConfirm pins the confirm hint
// for a phone that is already verified: start sends it a new code too.
func TestPhoneChecksStart_VerifiedPhoneStillShowsConfirm(t *testing.T) {
	srv := newFakeServer(t, http.StatusCreated, samplePhoneCheck(client.PhoneCheckResponseStatusVerified))

	stdout, _, err := runRoot(t,
		map[string]string{"HAIL_API_KEY": "sk_test", "HAIL_API_URL": srv.URL},
		"phone-checks", "start", "+12025550142", "--method", "sms",
	)
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	if !strings.Contains(stdout, "hail phone-checks confirm "+phoneCheckID+" <code>") {
		t.Errorf("stdout missing confirm hint: %q", stdout)
	}
}

func TestPhoneChecksList_HappyPath(t *testing.T) {
	next := "c2"
	srv := newFakeServer(t, http.StatusOK, client.PhoneCheckListResponse{
		Items:      []client.PhoneCheckResponse{samplePhoneCheck(client.PhoneCheckResponseStatusVerified)},
		NextCursor: &next,
	})

	stdout, _, err := runRoot(t,
		map[string]string{"HAIL_API_KEY": "sk_test", "HAIL_API_URL": srv.URL},
		"phone-checks", "list", "--limit", "10", "--cursor", "c1",
	)
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	if srv.lastReq.Method != http.MethodGet || srv.lastReq.URL.Path != "/v1/phone-checks" {
		t.Fatalf("unexpected route: %s %s", srv.lastReq.Method, srv.lastReq.URL.Path)
	}
	q := srv.lastReq.URL.Query()
	if q.Get("limit") != "10" || q.Get("cursor") != "c1" {
		t.Errorf("query = %v", q)
	}
	for _, want := range []string{"PHONE", "+12025550142", "verified", "more: --cursor c2"} {
		if !strings.Contains(stdout, want) {
			t.Errorf("stdout missing %q: %q", want, stdout)
		}
	}
}

func TestPhoneChecksList_Empty(t *testing.T) {
	srv := newFakeServer(t, http.StatusOK, client.PhoneCheckListResponse{})

	stdout, _, err := runRoot(t,
		map[string]string{"HAIL_API_KEY": "sk_test", "HAIL_API_URL": srv.URL},
		"phone-checks", "list",
	)
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	if !strings.Contains(stdout, "(no phone checks)") {
		t.Errorf("stdout = %q", stdout)
	}
}

func TestPhoneChecksList_JSONOutput(t *testing.T) {
	srv := newFakeServer(t, http.StatusOK, client.PhoneCheckListResponse{
		Items: []client.PhoneCheckResponse{samplePhoneCheck(client.PhoneCheckResponseStatusPending)},
	})

	stdout, _, err := runRoot(t,
		map[string]string{"HAIL_API_KEY": "sk_test", "HAIL_API_URL": srv.URL},
		"--json", "phone-checks", "list",
	)
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	var got client.PhoneCheckListResponse
	if err := json.Unmarshal([]byte(stdout), &got); err != nil || len(got.Items) != 1 {
		t.Fatalf("--json output = %s (%v)", stdout, err)
	}
}

func TestPhoneChecksStop_HappyPath(t *testing.T) {
	srv := newFakeServer(t, http.StatusOK, samplePhoneCheck(client.PhoneCheckResponseStatusStopped))

	stdout, _, err := runRoot(t,
		map[string]string{"HAIL_API_KEY": "sk_test", "HAIL_API_URL": srv.URL},
		"phone-checks", "stop", phoneCheckID,
	)
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	if srv.lastReq.Method != http.MethodDelete || srv.lastReq.URL.Path != "/v1/phone-checks/"+phoneCheckID {
		t.Fatalf("unexpected route: %s %s", srv.lastReq.Method, srv.lastReq.URL.Path)
	}
	if !strings.Contains(stdout, "✓ Phone stopped") || !strings.Contains(stdout, "Status: stopped") || strings.Contains(stdout, "Next:") {
		t.Errorf("stdout = %q", stdout)
	}
}

// TestPhoneChecks_UnconfirmedSendNoteOnlyOnStart pins that the "code may
// still arrive" note follows start only: the API keeps last_send after a
// confirm or a stop.
func TestPhoneChecks_UnconfirmedSendNoteOnlyOnStart(t *testing.T) {
	const note = "The code may still arrive."
	for _, tc := range []struct {
		name   string
		code   int
		status client.PhoneCheckResponseStatus
		args   []string
		want   bool
	}{
		{"start", http.StatusCreated, client.PhoneCheckResponseStatusPending, []string{"start", "+12025550142", "--method", "sms"}, true},
		{"confirm", http.StatusOK, client.PhoneCheckResponseStatusVerified, []string{"confirm", phoneCheckID, "123456"}, false},
		{"stop", http.StatusOK, client.PhoneCheckResponseStatusStopped, []string{"stop", phoneCheckID}, false},
	} {
		t.Run(tc.name, func(t *testing.T) {
			check := samplePhoneCheck(tc.status)
			unconfirmed := client.PhoneCheckResponseLastSendUnconfirmed
			check.LastSend = &unconfirmed
			srv := newFakeServer(t, tc.code, check)

			stdout, _, err := runRoot(t,
				map[string]string{"HAIL_API_KEY": "sk_test", "HAIL_API_URL": srv.URL},
				append([]string{"phone-checks"}, tc.args...)...,
			)
			if err != nil {
				t.Fatalf("unexpected error: %v", err)
			}
			if got := strings.Contains(stdout, note); got != tc.want {
				t.Errorf("note shown = %v, want %v: %q", got, tc.want, stdout)
			}
		})
	}
}
