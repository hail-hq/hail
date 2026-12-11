package cmd

import (
	"encoding/json"
	"net/http"
	"strings"
	"sync/atomic"
	"testing"

	"github.com/hail-hq/hail/cli/internal/client"
)

func samplePlaces() client.NumberPlacesResponse {
	ny := "NY"
	return client.NumberPlacesResponse{Places: []client.NumberPlace{
		{City: "New York", Region: &ny, Label: "New York, NY, USA"},
		{City: "Brooklyn", Region: &ny, Label: "Brooklyn, NY, USA"},
	}}
}

func TestNumberPlaces_PrintsCityRegionAndLabel(t *testing.T) {
	srv := newFakeServer(t, http.StatusOK, samplePlaces())
	env := map[string]string{"HAIL_API_KEY": "sk_test", "HAIL_API_URL": srv.URL}

	stdout, _, err := runRoot(t, env,
		"numbers", "places", " nyc ", "--country", "US",
		"--capability", "voice", "--capability", "voice", "--capability", "sms",
	)
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	if srv.lastReq.URL.Path != "/v1/numbers/places" || srv.lastReq.Method != http.MethodGet {
		t.Fatalf("request = %s %s", srv.lastReq.Method, srv.lastReq.URL.Path)
	}
	q := srv.lastReq.URL.Query()
	// Repeated capabilities are sent once; place search is for local numbers.
	if q.Get("country_code") != "US" || q.Get("query") != "nyc" || q.Has("number_type") ||
		strings.Join(q["capabilities"], ",") != "voice,sms" {
		t.Fatalf("query = %v", q)
	}
	for _, want := range []string{
		"CITY", "REGION", "PLACE",
		"New York  NY      New York, NY, USA",
		"Brooklyn  NY      Brooklyn, NY, USA",
	} {
		if !strings.Contains(stdout, want) {
			t.Errorf("stdout missing %q:\n%s", want, stdout)
		}
	}

	stdout, _, err = runRoot(t, env, "numbers", "places", "nyc", "--country", "US", "--json")
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	var got client.NumberPlacesResponse
	if err := json.Unmarshal([]byte(stdout), &got); err != nil || len(got.Places) != 2 {
		t.Fatalf("--json output = %v, %s", err, stdout)
	}
}

func TestNumberPlaces_DefaultsAndNoRegion(t *testing.T) {
	srv := newFakeServer(t, http.StatusOK, client.NumberPlacesResponse{Places: []client.NumberPlace{
		{City: "Manchester", Label: "Manchester, UK"},
	}})
	env := map[string]string{"HAIL_API_KEY": "sk_test", "HAIL_API_URL": srv.URL}

	stdout, _, err := runRoot(t, env, "numbers", "places", "manchester", "--country", "GB")
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	q := srv.lastReq.URL.Query()
	// No --capability: the API's default (voice and SMS) applies.
	if len(q["capabilities"]) != 0 {
		t.Fatalf("query = %v", q)
	}
	// No region: an empty column, never a placeholder to pass as --region.
	if !strings.Contains(stdout, "Manchester          Manchester, UK") || strings.Contains(stdout, " - ") {
		t.Errorf("stdout:\n%s", stdout)
	}
}

func TestNumberPlaces_EmptyList(t *testing.T) {
	srv := newFakeServer(t, http.StatusOK, client.NumberPlacesResponse{Places: []client.NumberPlace{}})
	stdout, _, err := runRoot(t,
		map[string]string{"HAIL_API_KEY": "sk_test", "HAIL_API_URL": srv.URL},
		"numbers", "places", "nowhere", "--country", "US",
	)
	if err != nil || !strings.Contains(stdout, "(no places with local numbers in stock)") ||
		strings.Contains(stdout, "incomplete") {
		t.Fatalf("err = %v, stdout = %s", err, stdout)
	}
}

func TestNumberPlaces_SaysWhenTheListMayBeIncomplete(t *testing.T) {
	body := samplePlaces()
	body.Incomplete = true
	srv := newFakeServer(t, http.StatusOK, body)
	stdout, _, err := runRoot(t,
		map[string]string{"HAIL_API_KEY": "sk_test", "HAIL_API_URL": srv.URL},
		"numbers", "places", "nyc", "--country", "US",
	)
	if err != nil || !strings.Contains(stdout, "New York") ||
		!strings.Contains(stdout, "the list may be incomplete. Try again in a moment.") {
		t.Fatalf("err = %v, stdout = %s", err, stdout)
	}
}

func TestNumberPlaces_RejectsBadInputBeforeNetwork(t *testing.T) {
	srv := newFakeServer(t, http.StatusOK, samplePlaces())
	env := map[string]string{"HAIL_API_KEY": "sk_test", "HAIL_API_URL": srv.URL}

	for _, tc := range []struct {
		args []string
		want string
	}{
		{[]string{"nyc"}, "--country"},
		{[]string{"  ", "--country", "US"}, "give 2 to 64 characters"},
		{[]string{" n ", "--country", "US"}, "give 2 to 64 characters"},
		{[]string{strings.Repeat("x", 65), "--country", "US"}, "give 2 to 64 characters"},
		{[]string{"nyc", "--country", "US", "--type", "mobile"}, "unknown flag: --type"},
		{[]string{"nyc", "--country", "US", "--capability", "fax"}, "--capability must be 'voice' or 'sms'"},
	} {
		args := append([]string{"numbers", "places"}, tc.args...)
		_, stderr, err := runRoot(t, env, args...)
		if err == nil || !(strings.Contains(stderr, tc.want) || strings.Contains(err.Error(), tc.want)) {
			t.Errorf("%v: err = %v, stderr missing %q", tc.args, err, tc.want)
		}
	}
	if hits := atomic.LoadInt32(&srv.hits); hits != 0 {
		t.Errorf("server should not have been hit, got %d", hits)
	}
}

func TestNumberPlaces_PrintsTheAPIError(t *testing.T) {
	srv := newFakeServer(t, http.StatusUnprocessableEntity, map[string]any{
		"detail": []map[string]any{{"loc": []string{"query", "number_type"}, "msg": "we don't offer local numbers in ZZ yet", "type": "value_error"}},
	})
	_, _, err := runRoot(t,
		map[string]string{"HAIL_API_KEY": "sk_test", "HAIL_API_URL": srv.URL},
		"numbers", "places", "nyc", "--country", "ZZ",
	)
	if err == nil || !strings.Contains(err.Error(), "we don't offer local numbers in ZZ yet") {
		t.Fatalf("err = %v", err)
	}
}
